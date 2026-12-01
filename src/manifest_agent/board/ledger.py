"""Device-local board ledger: reported items, card links, and the inbox.

The ledger is one JSON file under ``$XDG_STATE_HOME/manifest/board/``. Every
read-modify-write happens inside :meth:`Ledger.transaction`, which holds an
exclusive lock and replaces the file atomically with mode 0600, so a hook
reporting progress and a timer running ``board sync`` cannot lose each other's
writes. Readers (``inbox``, ``status``) take no lock: the atomic replace means
they always see a whole file.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from manifest_agent.board.locking import exclusive
from manifest_agent.board.model import Directive, WorkItem
from manifest_agent.paths import xdg_paths

_SCHEMA_VERSION = 1
_ACK_LOG_LIMIT = 500


def default_ledger_path(env: Mapping[str, str] | None = None) -> Path:
    return xdg_paths(env).state / "board" / "ledger.json"


@dataclass
class CardLink:
    """How one work item maps onto its Todoist card, as of the last sync."""

    task_id: str
    project_id: str
    section_step: str  # column the card was last seen in (human moves win)
    pushed_step: str  # step Manifest last pushed; a new report differs from it
    pushed_digest: str = ""  # content/labels digest last pushed
    completed: bool = False
    done_since: float | None = None  # when the card entered Done (auto-archive)
    seen_comment_ids: list[str] = field(default_factory=list)
    owner: str = ""  # device that won a claim on this card ("" = this device)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CardLink:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class HandoffLink:
    """A task in the user's own projects that was handed to an agent."""

    task_id: str
    labels_added: list[str] = field(default_factory=list)
    status: str = "open"  # open | closed (agent finished) | returned | gone
    labels_pending: bool = False  # recorded, but the label write has not landed

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class LedgerState:
    items: dict[str, WorkItem] = field(default_factory=dict)
    cards: dict[str, CardLink] = field(default_factory=dict)
    inbox: list[Directive] = field(default_factory=list)
    handoffs: dict[str, HandoffLink] = field(default_factory=dict)  # item id ->
    scanned: dict[str, float] = field(default_factory=dict)  # task id -> when
    # directive id -> {"session", "count", "at"}: who it was shown to, how often
    deliveries: dict[str, dict[str, Any]] = field(default_factory=dict)
    acked: dict[str, dict[str, Any]] = field(default_factory=dict)  # id -> by/at
    # directive ids whose receipt comment is posted on the card
    receipts: list[str] = field(default_factory=list)
    # spool entry names already applied to this state; see reports.locked
    spool_applied: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": _SCHEMA_VERSION,
            "items": {key: item.to_dict() for key, item in self.items.items()},
            "cards": {key: card.to_dict() for key, card in self.cards.items()},
            "inbox": [directive.to_dict() for directive in self.inbox],
            "handoffs": {key: link.to_dict() for key, link in self.handoffs.items()},
            "scanned": dict(self.scanned),
            "deliveries": dict(self.deliveries),
            "acked": dict(self.acked),
            "receipts": list(self.receipts),
            "spool_applied": list(self.spool_applied),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LedgerState:
        if data.get("version", _SCHEMA_VERSION) != _SCHEMA_VERSION:
            raise ValueError(f"unsupported board ledger version {data['version']}")
        return cls(
            items={
                key: WorkItem.from_dict(value)
                for key, value in data.get("items", {}).items()
            },
            cards={
                key: CardLink.from_dict(value)
                for key, value in data.get("cards", {}).items()
            },
            inbox=[Directive.from_dict(value) for value in data.get("inbox", [])],
            handoffs={
                key: HandoffLink(**value)
                for key, value in data.get("handoffs", {}).items()
            },
            scanned={
                str(key): float(value) for key, value in data.get("scanned", {}).items()
            },
            deliveries=dict(data.get("deliveries", {})),
            acked=dict(data.get("acked", {})),
            receipts=list(data.get("receipts", [])),
            spool_applied=list(data.get("spool_applied", [])),
        )

    def add_directive(self, directive: Directive) -> bool:
        """Queue a directive once; returns False when it is already queued."""
        if any(d.directive_id == directive.directive_id for d in self.inbox):
            return False
        self.inbox.append(directive)
        return True

    def ack(self, directive_ids: set[str], by: str = "cli", at: float = 0.0) -> int:
        """Drop handled directives from the inbox and log who acknowledged them.

        Acknowledging an id twice, or one already gone, is a no-op.
        """
        before = len(self.inbox)
        gone = {d.directive_id for d in self.inbox if d.directive_id in directive_ids}
        self.inbox = [d for d in self.inbox if d.directive_id not in gone]
        for directive_id in gone:
            self.acked[directive_id] = {"by": by, "at": at}
            self.deliveries.pop(directive_id, None)
        _trim(self.acked, _ACK_LOG_LIMIT)
        return before - len(self.inbox)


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


def _trim(log: dict[str, dict[str, Any]], limit: int) -> None:
    """Keep the newest ``limit`` entries of an id -> {"at": ...} log."""
    if len(log) <= limit:
        return
    for key in sorted(log, key=lambda k: log[k].get("at", 0))[: len(log) - limit]:
        del log[key]
