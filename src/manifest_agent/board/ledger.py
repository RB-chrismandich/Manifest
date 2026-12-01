"""Device-local board ledger: reported items, card links, and the inbox.

The ledger is one JSON file under ``$XDG_STATE_HOME/manifest/board/``. Every
read-modify-write happens inside :meth:`Ledger.transaction`, which holds an
exclusive ``flock`` and replaces the file atomically with mode 0600, so a hook
reporting progress and a timer running ``board sync`` cannot lose each other's
writes.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from manifest_agent.board.model import Directive, WorkItem
from manifest_agent.paths import xdg_paths

_SCHEMA_VERSION = 1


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

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": _SCHEMA_VERSION,
            "items": {key: item.to_dict() for key, item in self.items.items()},
            "cards": {key: card.to_dict() for key, card in self.cards.items()},
            "inbox": [directive.to_dict() for directive in self.inbox],
            "handoffs": {key: link.to_dict() for key, link in self.handoffs.items()},
            "scanned": dict(self.scanned),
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
                key: CardLink(**value) for key, value in data.get("cards", {}).items()
            },
            inbox=[Directive.from_dict(value) for value in data.get("inbox", [])],
            handoffs={
                key: HandoffLink(**value)
                for key, value in data.get("handoffs", {}).items()
            },
            scanned={
                str(key): float(value) for key, value in data.get("scanned", {}).items()
            },
        )

    def add_directive(self, directive: Directive) -> bool:
        """Queue a directive once; returns False when it is already queued."""
        if any(d.directive_id == directive.directive_id for d in self.inbox):
            return False
        self.inbox.append(directive)
        return True

    def ack(self, directive_ids: set[str]) -> int:
        before = len(self.inbox)
        self.inbox = [d for d in self.inbox if d.directive_id not in directive_ids]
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
    def transaction(self) -> Iterator[LedgerState]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_suffix(".lock")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            state = self.read()
            self._held = True
            yield state
            self._write(state)
        finally:
            self._held = False
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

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
