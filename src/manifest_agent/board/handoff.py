"""GTD handoff: tasks in the user's own projects that they give to an agent.

Putting the board's agent label on any task outside the board hands it over:

* intake    a card for it is queued on the matching board, a ``[manifest]
            handoff`` comment on the task records which labels Manifest
            adds, and the waiting label is added so the task shows in the
            user's Waiting for.
* reconcile when the card reaches Done the task is checked off (a recurring
            task: its one occurrence, with a ``handoff done`` note, and the
            labels come off, so it is not closed again); when the card
            is checked off while in Done, the same; when the card
            leaves the board before Done (cancelled or checked off), the task
            is handed back: the labels Manifest added, and the agent label,
            come off, and a ``[manifest] handoff returned`` comment closes the
            record. When the user checks off or deletes the task first, the
            card is checked off with a note, and the agent that holds it gets
            an archive at its next sync.

Everything this needs is on Todoist: the card's ``source: gtd <id>`` footer
links the two tasks, and the comments on the user's task say whether
Manifest handed it over. One device, ``handoff.device``, does all of it.

This is the one place sync reaches outside the board tree, so it is narrow:
it only lists tasks that carry the agent label, and it only writes to those
tasks (their labels, one comment, and checking them off) and to the board
cards that name them. Board cards carry the same label but live inside the
board, so they are never mistaken for a handoff.
"""

from __future__ import annotations

from collections.abc import Callable

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.model import Step
from manifest_agent.board.remote import Card
from manifest_agent.board.structure import Layout, ensure_labels
from manifest_agent.board.sync import BoardSync, SyncReport, no_checkpoint
from manifest_agent.board.todoist import TodoistClient
from manifest_agent.board.view import (
    HANDOFF_ADDED as _ADDED,
)
from manifest_agent.board.view import (
    handoff_done_due,
    handoff_record,
    is_recurring,
    known_authors,
    user_task_open,
)

ITEM_PREFIX = "gtd-"
# Two devices that both take new handoffs can each queue a card for the same
# task, and per-card claims would then let two agents do it. So exactly one
# device, named in board.yml (which every device shares), takes them.
NO_INTAKE_DEVICE = (
    "GTD handoff is off: set handoff.device in board.yml to the one "
    "device that takes new handoffs"
)
_TITLE_LIMIT = 120


class GtdHandoff:
    def __init__(
        self,
        client: TodoistClient,
        config: BoardConfig,
        layout: Layout,
        checkpoint: Callable[[], None] = no_checkpoint,
        engine: BoardSync | None = None,
    ) -> None:
        self.client = client
        self.config = config
        self.layout = layout
        self.checkpoint = checkpoint  # persist the ledger; see BoardSync
        # A sync passes its engine so the board is read once; alone, this
        # reads the board afresh on every intake and reconcile.
        self._shared = engine is not None
        self.engine = engine or BoardSync(client, config, layout)

    def _record(self, task_id: str) -> tuple[str, list[str]]:
        authors = known_authors(self.engine)
        return handoff_record(self.client, self.config, task_id, authors)

    @property
    def enabled(self) -> bool:
        return self.config.handoff.enabled

    def _active(self, report: SyncReport) -> bool:
        """Handoffs run here: enabled, and this is the named device."""
        if not self._shared:
            self.engine._snapshot = None
        wanted = self.config.handoff.device
        if self.enabled and not wanted:
            report.notices.append(NO_INTAKE_DEVICE)
        return self.enabled and wanted == self.config.device

    # -- reading ---------------------------------------------------------------

    def _gtd_cards(self, state: LedgerState) -> dict[str, Card]:
        """Live board cards for handoffs, by the user's task id.

        A footer is text anyone on the board can edit, so a card counts only
        when its item id is the one intake gives that task and it is the one
        card for it: the card the ledger links when there is a link, and
        otherwise the only card naming the task. A Done card whose handoff is
        settled (a recurring task's occurrence closed) no longer holds its
        task: labelling the task again is a new handoff.
        """
        named: dict[str, list[Card]] = {}
        for card in self.engine._cards():
            kind, _, ref = card.source.partition(" ")
            if kind == "gtd" and ref and card.item_id == f"{ITEM_PREFIX}{ref}":
                named.setdefault(ref, []).append(card)
        found = {}
        for ref, cards in named.items():
            link = state.written.get(f"{ITEM_PREFIX}{ref}")
            if link is not None:
                cards = [card for card in cards if card.task_id == link.task_id]
            if len(cards) != 1:
                continue
            card = cards[0]
            if card.step == Step.DONE.value and not user_task_open(self.engine, card):
                continue
            found[ref] = card
        return found

    def _unlinked(self, state: LedgerState) -> list[dict]:
        """Labelled tasks outside the board with no live or queued card."""
        cards = self._gtd_cards(state)
        queued = {
            str(fields.get("source_ref"))
            for fields in state.queue.values()
            if fields.get("source") == "gtd"
        }
        board = self.layout.project_ids() | {self.layout.root_id}
        return [
            task
            for task in self.client.list_objects(
                "tasks", {"label": self.config.agent_label}
            )
            if str(task.get("project_id")) not in board
            and not task.get("checked")
            and self.config.agent_label in (task.get("labels") or [])
            and str(task["id"]) not in cards
            and str(task["id"]) not in queued
        ]

    # -- intake ----------------------------------------------------------------

    def intake(
        self, state: LedgerState, report: SyncReport | None = None
    ) -> SyncReport:
        """Queue a card for every newly labelled task and mark the task waiting."""
        report = report or SyncReport()
        if not self._active(report):
            return report
        waiting = self.config.handoff.waiting_label
        candidates = []
        for task in self._unlinked(state):
            if waiting and waiting in (task.get("labels") or []):
                continue  # held by someone else, or a handoff to hand back
            if self._record(str(task["id"]))[0] == "open":
                continue  # its card closed; reconcile hands it back
            candidates.append(task)
        if not candidates:
            return report
        if waiting:
            ensure_labels(self.client, self.layout, [waiting])
        projects = {str(row["id"]): row for row in self.client.list_objects("projects")}
        for task in candidates:
            item_id = f"{ITEM_PREFIX}{task['id']}"
            link = state.written.get(item_id)
            if link and not link.retired and not _tidy_settled(self, link.task_id):
                continue
            if link is not None:
                del state.written[item_id]  # a new handoff, not the closed card
            # Queue the card before touching the task, so no failure can leave
            # a labelled task with no card; reconcile finishes the labels.
            state.queue[item_id] = _fields(self.config, task, projects)
            self.checkpoint()
            added = [waiting] if waiting else []
            self._note(str(task["id"]), f"{item_id} is on the agent board", added)
            self._label(task, added)
            report.handed_off.append(item_id)
        return report

    def _note(self, task_id: str, text: str, added: list[str]) -> None:
        body = f"{self.config.bot_marker} handoff: {text}{_ADDED}"
        body += ", ".join(added) or "none"
        self.client.create_object("comments", {"task_id": task_id, "content": body})

    def _label(self, task: dict, added: list[str]) -> None:
        """Add the labels this handoff owns and drop the scan's suggestion."""
        labels = [str(label) for label in task.get("labels") or []]
        wanted = [label for label in labels if label != self.config.scan.suggest_label]
        wanted += [label for label in added if label not in wanted]
        if wanted != labels:
            self.client.update_task(str(task["id"]), {"labels": wanted})
            task["labels"] = wanted

    # -- reconcile -------------------------------------------------------------

    def reconcile(
        self,
        state: LedgerState,
        report: SyncReport | None = None,
        now: float | None = None,
    ) -> SyncReport:
        """Close, hand back, or retire each handoff from its card's state."""
        report = report or SyncReport()
        del now  # kept for callers; every decision is read from Todoist
        if not self._active(report):
            return report
        for ref, card in self._gtd_cards(state).items():
            self._settle(state, card, ref, report)
        seen = set(self._gtd_cards(state))
        for task in self._unlinked(state):
            seen.add(str(task["id"]))
            record, added = self._record(str(task["id"]))
            if record in {"open", "done"} and _done_card_gone(self, state, task):
                _finish(self, state, task, f"{ITEM_PREFIX}{task['id']}", report)
                continue
            labels = set(task.get("labels") or [])
            if record == "open" or (record == "returned" and labels & set(added)):
                self._hand_back(task, added, record == "open")
                report.gtd_returned.append(f"{ITEM_PREFIX}{task['id']}")
                self.checkpoint()
        _retry_closing(self, state, seen, report)
        return report

    def _settle(
        self, state: LedgerState, card: Card, ref: str, report: SyncReport
    ) -> None:
        task = self.client.get_task(ref)
        gone = task is None or bool(task.get("is_deleted"))
        if not gone and not _handed_over(self, task):
            report.notices.append(
                f"{card.item_id}: its source is not a handoff; ignored"
            )
            return
        if gone or task.get("checked"):
            if card.step != Step.DONE.value:
                self.engine.comment(
                    card.task_id,
                    "You checked off or deleted the task in your own project, "
                    "so this card is closed too.",
                    "handoff",
                )
                self.client.set_task_completed(card.task_id, True)
                self.engine._active_tasks().pop(card.task_id, None)
                report.notices.append(f"{card.item_id}: your task closed; card closed")
                self.checkpoint()
            return
        if card.step == Step.DONE.value:
            live = self.engine._recheck(card.task_id)
            section = str((live or {}).get("section_id") or "")
            if self.layout.step_of(section) is Step.DONE:  # not moved out since
                _finish(self, state, task, card.item_id, report)
            return
        waiting = self.config.handoff.waiting_label
        labels = [str(label) for label in task.get("labels") or []]
        missing = bool(waiting) and waiting not in labels
        if missing and self._record(ref)[0] != "open":
            self._note(ref, f"{card.item_id} is on the agent board", [waiting])
        if missing or self.config.scan.suggest_label in labels:
            self._label(task, [waiting] if waiting else [])

    def _hand_back(self, task: dict, added: list[str], note: bool) -> None:
        task_id = str(task["id"])
        if note:  # recorded first, so a retry knows which labels were ours
            body = f"{self.config.bot_marker} handoff returned: the card closed "
            body += "before Done, so this task is yours again."
            self.client.create_object("comments", {"task_id": task_id, "content": body})
        drop = {*added, self.config.agent_label}
        labels = [str(label) for label in task.get("labels") or []]
        self.client.update_task(
            task_id, {"labels": [label for label in labels if label not in drop]}
        )


def _handed_over(handoff: GtdHandoff, task: dict) -> bool:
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


def _done_card_gone(handoff: GtdHandoff, state: LedgerState, task: dict) -> bool:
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


def _tidy_settled(handoff: GtdHandoff, card_id: str) -> bool:
    """Check off the settled Done card of an earlier handoff of this task.

    False when the card is still on the board outside Done: it is not
    settled, so the task is not handed off again.
    """
    live = handoff.engine._recheck(card_id)
    if live is None:
        return True  # already gone from the board
    if handoff.layout.step_of(str(live.get("section_id") or "")) is not Step.DONE:
        return False
    handoff.client.set_task_completed(card_id, True)
    handoff.engine._active_tasks().pop(card_id, None)
    return True


def _retry_closing(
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
            and _handed_over(handoff, task)
            and _done_card_gone(handoff, state, task)
        ):
            _finish(handoff, state, task, item_id, report)
        else:
            link.closing = ""
            handoff.checkpoint()


def _finish(
    handoff: GtdHandoff,
    state: LedgerState,
    task: dict,
    item_id: str,
    report: SyncReport,
) -> None:
    """Close the user's task (a recurring one: its one occurrence)."""
    if is_recurring(task):
        if not _close_occurrence(handoff, state, task, item_id):
            return
    else:
        handoff.client.set_task_completed(str(task["id"]), True)
    report.gtd_closed.append(item_id)
    handoff.checkpoint()


def _close_occurrence(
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


def _fields(config: BoardConfig, task: dict, projects: dict[str, dict]) -> dict:
    title = str(task.get("content") or "").strip()[:_TITLE_LIMIT]
    return {
        "title": title or "Untitled task",
        "workstream": _workstream(config, str(task.get("project_id")), projects),
        "device": config.device,
        "harness": "unassigned",
        "step": Step.QUEUED.value,
        "summary": str(task.get("description") or "").strip(),
        "source": "gtd",
        "source_ref": str(task["id"]),
    }


def _workstream(config: BoardConfig, project_id: str, projects: dict[str, dict]) -> str:
    """Mapped name of the project or its nearest ancestor, else the default."""
    mapping = config.handoff.projects
    by_name = {s.name.casefold(): s.key for s in config.workstreams}
    seen: set[str] = set()
    while project_id in projects and project_id not in seen:
        seen.add(project_id)
        row = projects[project_id]
        name = str(row.get("name") or "")
        if name in mapping:
            return mapping[name]
        if name.casefold() in by_name:
            return by_name[name.casefold()]
        project_id = str(row.get("parent_id"))
    return config.default_workstream
