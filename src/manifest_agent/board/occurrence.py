"""Recurring and finished handoffs: which occurrence a handoff is for, and
how it ends (closed, retried after a failure, or given back)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.model import Step
from manifest_agent.board.sync import SyncReport
from manifest_agent.board.view import (
    OCCURRENCE_DUE,
    handoff_done_due,
    handoff_open_due,
    is_recurring,
    known_authors,
)

if TYPE_CHECKING:
    from manifest_agent.board.handoff import GtdHandoff

ITEM_PREFIX = "gtd-"


def handed_over(handoff: GtdHandoff, task: dict) -> bool:
    """A card's ``source`` is a footer anyone on the board can edit, so its task
    is only written to while it is handed over now: outside the board, and
    either its latest handoff note is open, or a recurring occurrence is still
    being closed, or it carries the agent label with no handoff note yet
    (intake's note is still to come). A task handed back, or whose occurrence
    was settled, is no target, whatever older notes it carries."""
    board = handoff.layout.project_ids() | {handoff.layout.root_id}
    if str(task.get("project_id")) in board:
        return False
    ref = str(task["id"])
    record, _added = handoff._record(ref)
    if record == "open":
        return True
    if record == "done" and is_recurring(task):
        authors = known_authors(handoff.engine)
        due = str((task.get("due") or {}).get("date") or "")
        return handoff_done_due(handoff.client, handoff.config, ref, authors) == due
    return record == "" and handoff.config.agent_label in (task.get("labels") or [])


def done_card_gone(handoff: GtdHandoff, state: LedgerState, task: dict) -> bool:
    """The task's card left the board by being checked off in Done.

    The ledger names the card; the card itself, read now, must say it was
    checked off while in a Done column. Anything else is a card removed
    before Done, and the task is handed back.
    """
    link = state.written.get(f"{ITEM_PREFIX}{task['id']}")
    if link is None:
        return False
    card = handoff.client.get_task(link.task_id)
    if not card or card.get("is_deleted") or not card.get("checked"):
        return False
    board = handoff.layout.project_ids() | {handoff.layout.root_id}
    section = str(card.get("section_id") or "")
    return (
        str(card.get("project_id")) in board
        and handoff.layout.step_of(section) is Step.DONE
    )


def retry_closing(
    handoff: GtdHandoff, state: LedgerState, seen: set[str], report: SyncReport
) -> None:
    """Finish recurring closes that failed after their labels came off.

    Such a task carries no ``agent`` label and its card may be checked off, so
    neither the board nor the label finds it; the ledger's ``closing`` mark
    does. It is retried while its card was checked off in Done and the
    occurrence is still the one due; anything else drops the mark.
    """
    for item_id, link in list(state.written.items()):
        ref = item_id.removeprefix(ITEM_PREFIX)
        if not link.closing or ref == item_id or ref in seen:
            continue
        task = handoff.client.get_task(ref)
        due = str(((task or {}).get("due") or {}).get("date") or "")
        if (
            task is not None
            and not task.get("is_deleted")
            and not task.get("checked")
            and due == link.closing
            and handed_over(handoff, task)
            and done_card_gone(handoff, state, task)
        ):
            finish(handoff, state, task, item_id, report)
        else:
            link.closing = ""
            handoff.checkpoint()


def finish(
    handoff: GtdHandoff,
    state: LedgerState,
    task: dict,
    item_id: str,
    report: SyncReport,
) -> None:
    """Close the user's task (a recurring one: its one occurrence)."""
    if moved_on(handoff, task):
        give_back(handoff, task, item_id, report)
        return
    if is_recurring(task):
        if not close_occurrence(handoff, state, task, item_id):
            return
    else:
        handoff.client.set_task_completed(str(task["id"]), True)
    report.gtd_closed.append(item_id)
    handoff.checkpoint()


def close_occurrence(
    handoff: GtdHandoff, state: LedgerState, task: dict, item_id: str
) -> bool:
    """Check off a recurring task's one occurrence; True when this call did.

    Closing a recurring task schedules its next occurrence and leaves it
    open. So a ``handoff done`` note naming the occurrence's due date goes on
    first, the labels come off, and the occurrence is closed only while it is
    still the one due: later syncs see the handoff settled. The labels come
    off before the close, so any label found after it is a new handoff; the
    ledger marks the close first, so a close that fails after the labels are
    off is still found and retried.
    """
    ref, config = str(task["id"]), handoff.config
    due = str((task.get("due") or {}).get("date") or "")
    record, added = handoff._record(ref)
    if record != "done":
        body = f"{config.bot_marker} handoff done: {item_id} finished the "
        body += (
            f"occurrence due {due}, so it is checked off and the task is yours again."
        )
        handoff.client.create_object("comments", {"task_id": ref, "content": body})
    authors = known_authors(handoff.engine)
    closing = handoff_done_due(handoff.client, config, ref, authors) == due
    link = state.written.get(item_id)
    if closing:
        if link is not None and link.closing != due:
            link.closing = due
            handoff.checkpoint()
        handoff._hand_back(task, added, note=False)
        handoff.client.set_task_completed(ref, True)
    if link is not None and link.closing:
        link.closing = ""
        handoff.checkpoint()
    return closing


def on_board(item_id: str, task: dict) -> str:
    """The open note's text; a recurring task's names the occurrence handed over."""
    if not is_recurring(task):
        return f"{item_id} is on the agent board"
    due = str((task.get("due") or {}).get("date") or "")
    return f"{item_id} is on the agent board{OCCURRENCE_DUE}{due}"


def moved_on(handoff: GtdHandoff, task: dict) -> bool:
    """You checked off the occurrence you handed over: the task moved on to the
    next one while its handoff was still open."""
    if not is_recurring(task):
        return False
    ref = str(task["id"])
    if handoff._record(ref)[0] != "open":
        return False
    authors = known_authors(handoff.engine)
    accepted = handoff_open_due(handoff.client, handoff.config, ref, authors)
    due = str((task.get("due") or {}).get("date") or "")
    return accepted is not None and accepted != due


def give_back(
    handoff: GtdHandoff, task: dict, item_id: str, report: SyncReport
) -> None:
    """End a handoff whose occurrence you closed yourself; the next is yours."""
    _record, added = handoff._record(str(task["id"]))
    why = "you checked off the occurrence it was for"
    handoff._hand_back(task, added, note=True, why=why)
    report.gtd_returned.append(item_id)
    handoff.checkpoint()
