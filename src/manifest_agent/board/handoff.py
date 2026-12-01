"""GTD handoff: tasks in the user's own projects that they give to an agent.

Putting the board's agent label on any task outside the board hands it over:

* intake    a card for it is queued on the matching board, and the waiting
            label is added to the task so it shows in the user's Waiting for.
* reconcile when the card reaches Done the task is checked off; when the card
            is cancelled or checked off first, the task is handed back (the
            labels Manifest added, and the agent label, come off); when the
            user checks off or deletes the task, the agent gets an archive.

This is the one place sync reaches outside the board tree, so it is narrow:
it only lists tasks that carry the agent label, and it only ever writes to the
tasks recorded in ``LedgerState.handoffs`` (their labels, and checking them
off). Board cards carry the same label but live inside the board, so they are
never mistaken for a handoff.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import HandoffLink, LedgerState
from manifest_agent.board.model import Action, Directive, Step, WorkItem
from manifest_agent.board.structure import Layout, ensure_labels
from manifest_agent.board.sync import SyncReport, no_checkpoint
from manifest_agent.board.todoist import TodoistClient

ITEM_PREFIX = "gtd-"
# Two devices that both take new handoffs can each queue a card for the same
# task, and per-card claims would then let two agents do it. So exactly one
# device, named in board.yml (which every device shares), takes them.
NO_INTAKE_DEVICE = (
    "GTD handoff intake is off: set handoff.device in board.yml to the one "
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
    ) -> None:
        self.client = client
        self.config = config
        self.layout = layout
        self.checkpoint = checkpoint  # persist the ledger; see BoardSync

    @property
    def enabled(self) -> bool:
        return self.config.handoff.enabled

    def intake(
        self, state: LedgerState, report: SyncReport | None = None
    ) -> SyncReport:
        """Queue a card for every newly labelled task and mark the task waiting."""
        report = report or SyncReport()
        wanted = self.config.handoff.device
        if self.enabled and not wanted:
            report.notices.append(NO_INTAKE_DEVICE)
        if not self.enabled or wanted != self.config.device:
            return report
        self._retry_labels(state)
        candidates = [
            task
            for task in self.client.list_objects(
                "tasks", {"label": self.config.agent_label}
            )
            if self._is_new(state, task)
        ]
        if not candidates:
            return report
        waiting = self.config.handoff.waiting_label
        if waiting:
            ensure_labels(self.client, self.layout, [waiting])
        projects = {str(row["id"]): row for row in self.client.list_objects("projects")}
        for task in candidates:
            item = self._item(task, projects)
            # Record the handoff before touching the task, so no failure can
            # leave a labelled task with no card; the label write is retried.
            state.items[item.item_id] = item
            link = HandoffLink(
                task_id=str(task["id"]),
                labels_added=[waiting] if waiting else [],
                labels_pending=True,
            )
            state.handoffs[item.item_id] = link
            self.checkpoint()
            self._label(link, task)
            report.handed_off.append(item.item_id)
        return report

    def _retry_labels(self, state: LedgerState) -> None:
        """Finish label writes that an earlier sync recorded but did not make."""
        for link in state.handoffs.values():
            if link.status != "open" or not link.labels_pending:
                continue
            task = self.client.get_task(link.task_id)
            if task is None or task.get("checked") or task.get("is_deleted"):
                continue  # reconcile retires it
            ensure_labels(self.client, self.layout, link.labels_added)
            self._label(link, task)

    def _label(self, link: HandoffLink, task: dict) -> None:
        """Add the labels this handoff owns and drop the scan's suggestion."""
        labels = [str(label) for label in task.get("labels") or []]
        wanted = [label for label in labels if label != self.config.scan.suggest_label]
        wanted += [label for label in link.labels_added if label not in wanted]
        if wanted != labels:
            self.client.update_task(link.task_id, {"labels": wanted})
        link.labels_pending = False
        self.checkpoint()

    def reconcile(
        self,
        state: LedgerState,
        report: SyncReport | None = None,
        now: float | None = None,
    ) -> SyncReport:
        """Close, hand back, or retire each open handoff from its card's state."""
        report = report or SyncReport()
        stamp = now if now is not None else time.time()
        for item_id, link in state.handoffs.items():
            if link.status != "open":
                continue
            task = self.client.get_task(link.task_id)
            if task is None or task.get("checked") or task.get("is_deleted"):
                link.status = "gone"
                state.add_directive(_gone(item_id, stamp))
                continue
            item, card = state.items.get(item_id), state.cards.get(item_id)
            finished = (item is not None and item.step is Step.DONE) or (
                card is not None and card.section_step == Step.DONE.value
            )
            if finished:
                self.client.set_task_completed(link.task_id, True)
                link.status = "closed"
                report.gtd_closed.append(item_id)
                self.checkpoint()
            elif card is not None and card.completed:
                self._hand_back(link, task)
                report.gtd_returned.append(item_id)
                self.checkpoint()
        return report

    def _is_new(self, state: LedgerState, task: dict) -> bool:
        board = self.layout.project_ids() | {self.layout.root_id}
        labels = task.get("labels") or []
        return (
            str(task.get("project_id")) not in board
            and f"{ITEM_PREFIX}{task['id']}" not in state.handoffs
            and not task.get("checked")
            and self.config.agent_label in labels
            and self.config.handoff.waiting_label not in labels
        )

    def _item(self, task: dict, projects: dict[str, dict]) -> WorkItem:
        title = str(task.get("content") or "").strip()[:_TITLE_LIMIT]
        return WorkItem(
            item_id=f"{ITEM_PREFIX}{task['id']}",
            title=title or "Untitled task",
            workstream=self._workstream(str(task.get("project_id")), projects),
            device=self.config.device,
            harness="unassigned",
            step=Step.QUEUED,
            summary=str(task.get("description") or "").strip(),
            source="gtd",
            source_ref=str(task["id"]),
        )

    def _workstream(self, project_id: str, projects: dict[str, dict]) -> str:
        """Mapped name of the project or its nearest ancestor, else the default."""
        mapping = self.config.handoff.projects
        by_name = {s.name.casefold(): s.key for s in self.config.workstreams}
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
        return self.config.default_workstream

    def _hand_back(self, link: HandoffLink, task: dict) -> None:
        drop = {*link.labels_added, self.config.agent_label}
        labels = [str(label) for label in task.get("labels") or []]
        self.client.update_task(
            link.task_id, {"labels": [label for label in labels if label not in drop]}
        )
        link.status = "returned"


def _gone(item_id: str, now: float) -> Directive:
    return Directive(
        directive_id=f"gtd-gone:{item_id}",
        item_id=item_id,
        action=Action.ARCHIVE,
        origin="gtd",
        received_at=now,
        meta={"reason": "you checked off or deleted the task in your own project"},
    )
