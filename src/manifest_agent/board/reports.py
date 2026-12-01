"""The local half of the agent contract: report state, acknowledge directives.

Every writer goes through :func:`locked`, which applies anything spooled
while the ledger was busy before the caller's own change. :func:`record`
is what hooks and the CLI call: it waits briefly for the lock and spools the
change when the lock stays busy, so a report is never dropped and a hook
never waits on the network.

Identity
    item     ``item_id``; stable for one piece of work. Hook-made items use
             :func:`session_item_id`, so every event of one session lands on
             one card.
    session  the harness's own session id, when it gives one.
    device   ``device`` from board.yml, else the short hostname.
    harness  a slug such as ``claude-code``; a label, never proof that a hook
             is installed.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import Ledger, LedgerState
from manifest_agent.board.locking import LockBusy
from manifest_agent.board.model import Step, WorkItem, slug
from manifest_agent.board.routing import mark_delivered
from manifest_agent.board.spool import Spool

HOOK_LOCK_SECONDS = 2.0


def spool_for(ledger: Ledger) -> Spool:
    return Spool(ledger.path.parent / "spool")


def session_item_id(harness: str, device: str, session: str) -> str:
    """One stable item id per harness session on a device."""
    digest = hashlib.sha256(f"{slug(device)}\0{session}".encode()).hexdigest()
    return f"session-{slug(harness)}-{digest[:10]}"


def apply_report(
    state: LedgerState, config: BoardConfig, item_id: str, fields: dict[str, Any]
) -> dict[str, Any]:
    """Queue one report for the next push (fields set to None are left alone).

    Reports for the same item merge, newest last. The card itself fills in
    what a report leaves out, so only an item with no card yet needs a title.
    """
    updates = {key: value for key, value in fields.items() if value is not None}
    if "step" in updates:
        updates["step"] = Step(updates["step"]).value
    unknown = set(updates) - set(WorkItem.__dataclass_fields__)
    if unknown:
        raise ValueError(f"{item_id}: unknown report fields {sorted(unknown)}")
    merged = {**state.queue.get(item_id, {}), **updates}
    if not merged.get("title") and state.written.get(item_id) is None:
        raise ValueError(f"{item_id}: --title is required for a new item")
    if merged.get("workstream"):
        config.workstream(merged["workstream"])
    state.queue[item_id] = merged
    return merged


def apply_ack(state: LedgerState, payload: dict[str, Any]) -> int:
    return state.ack(
        set(payload.get("ids") or []),
        by=str(payload.get("by") or "cli"),
        at=float(payload.get("at") or time.time()),
    )


def _apply(state: LedgerState, config: BoardConfig, entry: dict[str, Any]) -> None:
    payload = entry.get("payload") or {}
    if entry.get("kind") == "report":
        try:
            apply_report(state, config, str(payload["item_id"]), payload["fields"])
        except (KeyError, ValueError, TypeError):
            return  # a malformed entry cannot be fixed by retrying it
    elif entry.get("kind") == "ack":
        apply_ack(state, payload)
    elif entry.get("kind") == "delivered":
        ids = set(payload.get("ids") or [])
        shown = [d for d in state.inbox if d.directive_id in ids]
        mark_delivered(state, shown, payload.get("session"), float(payload["at"]))


def preview(ledger: Ledger, config: BoardConfig) -> LedgerState:
    """The ledger as the next writer will see it, read without the lock."""
    state = ledger.read()
    done = set(state.spool_applied)
    for path, entry in spool_for(ledger).pending():
        if path.name not in done:
            _apply(state, config, entry)
    return state


@contextmanager
def locked(
    ledger: Ledger, config: BoardConfig, timeout: float | None = None
) -> Iterator[LedgerState]:
    """A ledger transaction that first applies the spool, oldest first.

    Each applied entry's name is stored in the ledger with the change it
    made, so the entry is consumed exactly when that ledger is written: by
    the final write, or by any checkpoint before a failure. Files are deleted
    after the lock is released; until then, and after a crash, a writer that
    finds a file whose name the ledger already holds skips it instead of
    replaying it over newer state.
    """
    spool = spool_for(ledger)
    with ledger.transaction(timeout) as state:
        entries = spool.pending()
        present = {path.name for path, _entry in entries}
        consumed = [name for name in state.spool_applied if name in present]
        state.spool_applied = consumed  # names whose files are gone are done
        for path, entry in entries:
            if path.name in consumed:
                continue
            _apply(state, config, entry)
            state.spool_applied.append(path.name)
        yield state
    Spool.discard([path for path, _entry in entries])


def acknowledge(
    ledger: Ledger,
    config: BoardConfig,
    ids: list[str],
    by: str,
    timeout: float = HOOK_LOCK_SECONDS,
) -> tuple[str, int]:
    """Acknowledge ``ids`` now, or spool them if the ledger stays busy.

    Returns ``("applied", n)`` with the number of pending directives actually
    removed (unknown, already handled and repeated ids count for nothing), or
    ``("spooled", 0)``: nothing is confirmed until the next writer applies it.
    """
    payload = {"ids": list(dict.fromkeys(ids)), "by": by, "at": time.time()}
    try:
        with locked(ledger, config, timeout) as state:
            removed = apply_ack(state, payload)
    except LockBusy:
        spool_for(ledger).put("ack", payload)
        return "spooled", 0
    return "applied", removed


def record(
    ledger: Ledger,
    config: BoardConfig,
    kind: str,
    payload: dict[str, Any],
    timeout: float = HOOK_LOCK_SECONDS,
) -> str:
    """Apply a report or ack now, or spool it if the ledger stays busy.

    Returns ``"applied"`` or ``"spooled"``. A report that fails validation
    raises ``ValueError`` either way, so a bad call is never spooled.
    """
    if kind == "report":  # validate against what the ledger will hold
        state = preview(ledger, config)
        apply_report(state, config, payload["item_id"], payload["fields"])
    try:
        with locked(ledger, config, timeout) as state:
            _apply(state, config, {"kind": kind, "payload": payload})
    except LockBusy:
        spool_for(ledger).put(kind, payload)
        return "spooled"
    return "applied"
