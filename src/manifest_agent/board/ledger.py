"""What each device keeps locally; everything else lives on the Todoist cards.

The board's record is Todoist: a card's column, labels, title, summary and
footer (device, harness, step, session, folder, source, and the column sync
last saw) say where the work stands, and its comments are the log of what
people and agents said. Any device can rebuild the board from them. A device
keeps only what Todoist cannot hold safely:

queue      reports not yet written to a card. A hook must answer at once and
           work offline, so reports wait here until ``board sync``.
inbox      comments and moves pulled for this device's sessions, with who was
           shown each one (``deliveries``) and who acknowledged it
           (``acked``). Todoist has no compare-and-swap, so reserving a
           message for exactly one session needs a local lock.
written    the last-write checkpoint: the card each item was last written
           to. It lets sync finish a write whose reply was lost, tell a card
           that was removed from one never made, and never bring back a card
           that was checked off.

The Todoist token is kept apart, in its own file or the environment (see
``todoist.py``).

The ledger is one JSON file under ``$XDG_STATE_HOME/manifest/board/``. Every
read-modify-write happens inside :meth:`Ledger.transaction`, which holds an
exclusive lock and replaces the file atomically with mode 0600, so a hook
reporting progress and a timer running ``board sync`` cannot lose each other's
writes. Readers (``inbox``) take no lock: the atomic replace means they always
see a whole file.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from manifest_agent.board.locking import exclusive
from manifest_agent.board.model import Directive
from manifest_agent.paths import xdg_paths

_SCHEMA_VERSION = 2
_RETIRED_LIMIT = 500
HANDOFF_PREFIX = "gtd-"  # item ids of GTD handoff cards
_UNTRACKED_ACK_SECONDS = 24 * 3600


def default_ledger_path(env: Mapping[str, str] | None = None) -> Path:
    return xdg_paths(env).state / "board" / "ledger.json"


@dataclass
class Written:
    """The card an item was last written to (the last-write checkpoint)."""

    task_id: str
    harness: str = ""
    session: str | None = None
    retired: bool = False  # checked off, deleted or moved out: never rewritten
    at: float = 0.0
    # retired by checking it off from Done (tidied, not removed): a session
    # that resumes after that may start a new card
    archived: bool = False
    # column Manifest is moving the card to; a card found there was not
    # dragged by a person, even if the footer's seen line was not updated yet
    expect: str = ""
    # due date of a recurring occurrence Manifest has started to close: its
    # labels may already be off, so this is how a failed close is found again
    closing: str = ""
    # another device holds the card: a handoff link is kept only so this
    # device can tell how the handoff ended; it never syncs the card
    remote: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Written:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class LedgerState:
    # item id -> report fields not yet on a card, merged oldest first
    queue: dict[str, dict[str, Any]] = field(default_factory=dict)
    inbox: list[Directive] = field(default_factory=list)
    # directive id -> {"session", "count", "at"}: who it was shown to, how often
    deliveries: dict[str, dict[str, Any]] = field(default_factory=dict)
    # directive id -> {"by", "at", "task"}: kept while the card is on the board
    acked: dict[str, dict[str, Any]] = field(default_factory=dict)
    written: dict[str, Written] = field(default_factory=dict)  # item id ->
    # spool entry names already applied to this state; see reports.locked
    spool_applied: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": _SCHEMA_VERSION,
            "queue": {key: dict(value) for key, value in self.queue.items()},
            "inbox": [directive.to_dict() for directive in self.inbox],
            "deliveries": dict(self.deliveries),
            "acked": dict(self.acked),
            "written": {key: link.to_dict() for key, link in self.written.items()},
            "spool_applied": list(self.spool_applied),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LedgerState:
        version = data.get("version", _SCHEMA_VERSION)
        if version == 1:
            return _from_v1(data)
        if version != _SCHEMA_VERSION:
            raise ValueError(f"unsupported board ledger version {version}")
        return cls(
            queue={
                str(key): dict(value) for key, value in data.get("queue", {}).items()
            },
            inbox=[Directive.from_dict(value) for value in data.get("inbox", [])],
            deliveries=dict(data.get("deliveries", {})),
            acked=dict(data.get("acked", {})),
            written={
                key: Written.from_dict(value)
                for key, value in data.get("written", {}).items()
            },
            spool_applied=list(data.get("spool_applied", [])),
        )

    def live(self, item_id: str) -> Written | None:
        """The item's card as last written, unless it was retired."""
        link = self.written.get(item_id)
        live = link is not None and not link.retired and not link.remote
        return link if live else None

    def retire(self, item_id: str, at: float, archived: bool = False) -> None:
        """Remember that the item's card left the board; keep the newest few."""
        link = self.written.get(item_id)
        if link is not None:
            link.retired, link.at, link.archived = True, at, archived
        retired = sorted(
            (
                key
                for key, value in self.written.items()
                if value.retired and not value.closing
            ),
            key=lambda key: self.written[key].at,
        )
        for key in retired[: max(0, len(retired) - _RETIRED_LIMIT)]:
            del self.written[key]

    def add_directive(self, directive: Directive) -> bool:
        """Queue a directive once; False when it is queued or already handled."""
        if self.known(directive.directive_id):
            return False
        self.inbox.append(directive)
        return True

    def known(self, directive_id: str) -> bool:
        """Queued or already acknowledged: a pull must not queue it again."""
        return directive_id in self.acked or any(
            d.directive_id == directive_id for d in self.inbox
        )

    def ack(self, directive_ids: set[str], by: str = "cli", at: float = 0.0) -> int:
        """Drop handled directives from the inbox and log who acknowledged them.

        Acknowledging an id twice, or one already gone, is a no-op.
        """
        before = len(self.inbox)
        gone = {
            d.directive_id: d.meta.get("task")
            for d in self.inbox
            if d.directive_id in directive_ids
        }
        self.inbox = [d for d in self.inbox if d.directive_id not in gone]
        for directive_id, task_id in gone.items():
            self.acked[directive_id] = {"by": by, "at": at, "task": task_id}
            self.deliveries.pop(directive_id, None)
        return before - len(self.inbox)

    def forget_acks(self, live_tasks: set[str], now: float | None = None) -> None:
        """Drop acks for cards that left the board; their comments cannot return.

        An ack that names no card is kept for a day.
        """
        stamp = now if now is not None else time.time()
        self.acked = {
            key: value
            for key, value in self.acked.items()
            if (value.get("task") in live_tasks)
            or (
                not value.get("task")
                and stamp - float(value.get("at") or 0) < _UNTRACKED_ACK_SECONDS
            )
        }


class Ledger:
    """Locked, atomically replaced JSON ledger at ``path``."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_ledger_path()
        self._held = False

    def read(self) -> LedgerState:
        if not self.path.is_file():
            return LedgerState()
        return LedgerState.from_dict(json.loads(self.path.read_text("utf-8")))

    @contextmanager
    def transaction(self, timeout: float | None = None) -> Iterator[LedgerState]:
        """Locked read-modify-write; raises ``LockBusy`` after ``timeout``."""
        with exclusive(self.path.with_suffix(".lock"), timeout):
            try:
                state = self.read()
                self._held = True
                yield state
                self._write(state)
            finally:
                self._held = False

    def save(self, state: LedgerState) -> None:
        """Persist mid-transaction, after a remote write (a checkpoint).

        Only valid inside :meth:`transaction`, which holds the lock; if the
        transaction later fails, everything saved here is kept.
        """
        if not self._held:
            raise RuntimeError("Ledger.save is only valid inside transaction()")
        self._write(state)

    def _write(self, state: LedgerState) -> None:
        payload = json.dumps(state.to_dict(), indent=2, sort_keys=True)
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".ledger.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise


def _from_v1(data: Mapping[str, Any]) -> LedgerState:
    """Carry a version 1 ledger over: items, the inbox, acks and card ids.

    Version 1 kept a full copy of every item and card. Version 2 keeps only
    what Todoist cannot hold, so each item still on the board is queued once
    more (the next sync rewrites its card with the same content) and each
    card becomes a last-write entry. Handoff and scan records are dropped:
    both are now read from Todoist.
    """
    state = LedgerState(
        inbox=[Directive.from_dict(value) for value in data.get("inbox", [])],
        deliveries=dict(data.get("deliveries", {})),
        acked={key: dict(value) for key, value in data.get("acked", {}).items()},
    )
    items = data.get("items", {})
    for key, card in data.get("cards", {}).items():
        item = items.get(key) or {}
        for comment_id in card.get("seen_comment_ids") or []:  # already pulled
            state.acked.setdefault(
                f"comment:{comment_id}",
                {"by": "v1", "at": 0.0, "task": str(card.get("task_id"))},
            )
        state.written[key] = Written(
            task_id=str(card.get("task_id")),
            harness=str(item.get("harness") or ""),
            session=item.get("session"),
            retired=bool(card.get("completed")),
        )
    for key, item in items.items():
        if key not in state.written or not state.written[key].retired:
            state.queue[key] = dict(item)
    return state
