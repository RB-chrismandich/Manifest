"""Mirror ledger items onto Todoist cards and read human feedback back.

Push rules
    * A new item becomes a card in its workstream project, in the column for
      its step, labelled ``agent``, ``device-<name>``, ``harness-<name>``.
    * A card is only moved when the agent reports a *new* step. If the human
      dragged the card since, that move stands until the agent reports again,
      so sync never fights a person's drag.
    * Several steps can share a column (planning and working both sit in
      Working); a new step in the same column is recorded without a move.
    * Content, description, and labels are rewritten only when they changed.
    * A card that has sat in Done for ``done_archive_hours`` is checked off by
      :meth:`BoardSync.archive_done`, so boards stay short. That close is the
      bot's own and never comes back as an archive directive.

Pull rules
    * A card in a different column than last seen -> a move directive.
    * A checked-off or deleted card -> an archive directive (once).
    * Every new comment without the bot marker -> a parsed directive.

Every mutation is scoped: a card whose project is not one of the board's
workstream projects is never touched.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field

from manifest_agent.board import directives
from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import CardLink, LedgerState
from manifest_agent.board.model import Directive, Step, WorkItem
from manifest_agent.board.structure import Layout, ensure_labels
from manifest_agent.board.todoist import TodoistClient

ITEM_FOOTER_KEY = "manifest-item"


class ScopeError(RuntimeError):
    """A card resolved to a project outside the board; refusing to touch it."""


@dataclass
class SyncReport:
    created: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    labels_created: list[str] = field(default_factory=list)
    archived: list[str] = field(default_factory=list)
    handed_off: list[str] = field(default_factory=list)
    gtd_closed: list[str] = field(default_factory=list)
    gtd_returned: list[str] = field(default_factory=list)
    directives: list[Directive] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "created": self.created,
            "moved": self.moved,
            "updated": self.updated,
            "archived": self.archived,
            "handed_off": self.handed_off,
            "gtd_closed": self.gtd_closed,
            "gtd_returned": self.gtd_returned,
            "labels_created": self.labels_created,
            "directives": [d.to_dict() for d in self.directives],
        }


class BoardSync:
    def __init__(
        self, client: TodoistClient, config: BoardConfig, layout: Layout
    ) -> None:
        self.client = client
        self.config = config
        self.layout = layout

    # -- push ---------------------------------------------------------------

    def push(
        self,
        state: LedgerState,
        report: SyncReport | None = None,
        now: float | None = None,
    ) -> SyncReport:
        report = report or SyncReport()
        stamp = now if now is not None else time.time()
        needed = {
            label
            for item in state.items.values()
            for label in card_payload(self.config, item)["labels"]
        }
        report.labels_created = ensure_labels(self.client, self.layout, sorted(needed))
        for item in state.items.values():
            card = state.cards.get(item.item_id)
            if card is None:
                state.cards[item.item_id] = self._create(item, stamp)
                report.created.append(item.item_id)
                continue
            if card.completed:
                continue
            self._guard(card)
            if item.step.value != card.pushed_step and self._move(item, card, stamp):
                report.moved.append(item.item_id)
            if card_digest(self.config, item) != card.pushed_digest:
                self.client.update_task(card.task_id, card_payload(self.config, item))
                card.pushed_digest = card_digest(self.config, item)
                report.updated.append(item.item_id)
        return report

    def _create(self, item: WorkItem, now: float) -> CardLink:
        project_id = self.layout.projects[self.config.workstream(item.workstream).key]
        section = self._section(item)
        payload = {
            **card_payload(self.config, item),
            "project_id": project_id,
            "section_id": section,
        }
        task = self.client.create_object("tasks", payload)
        head = self.layout.step_of(section) or item.step
        return CardLink(
            task_id=str(task["id"]),
            project_id=project_id,
            section_step=head.value,
            pushed_step=item.step.value,
            pushed_digest=card_digest(self.config, item),
            done_since=now if head is Step.DONE else None,
        )

    def _move(self, item: WorkItem, card: CardLink, now: float) -> bool:
        """Follow a new reported step; True when the card changed column."""
        key = self.config.workstream(item.workstream).key
        target = self._section(item)
        current = self.layout.sections.get((key, Step(card.section_step)))
        card.pushed_step = item.step.value
        if current == target and card.project_id == self.layout.projects[key]:
            return False
        self.client.move_task(card.task_id, target)
        card.project_id = self.layout.projects[key]
        head = self.layout.step_of(target) or item.step
        card.section_step = head.value
        card.done_since = now if head is Step.DONE else None
        return True

    def _section(self, item: WorkItem) -> str:
        key = self.config.workstream(item.workstream).key
        return self.layout.section_id(key, item.step)

    def _guard(self, card: CardLink) -> None:
        if card.project_id not in self.layout.project_ids():
            raise ScopeError(
                f"card {card.task_id} is in project {card.project_id}, "
                "outside the agent board; not touching it"
            )

    # -- pull ---------------------------------------------------------------

    def pull(
        self,
        state: LedgerState,
        report: SyncReport | None = None,
        now: float | None = None,
    ) -> SyncReport:
        report = report or SyncReport()
        stamp = now if now is not None else time.time()
        active = self._active_tasks()
        for item_id, card in state.cards.items():
            if card.completed:
                continue
            self._guard(card)
            task = active.get(card.task_id)
            found = (
                self._pull_gone(item_id, card, stamp)
                if task is None
                else self._pull_live(item_id, card, task, stamp)
            )
            for directive in found:
                if state.add_directive(directive):
                    report.directives.append(directive)
        return report

    def _active_tasks(self) -> dict[str, dict]:
        tasks: dict[str, dict] = {}
        for project_id in self.layout.project_ids():
            for task in self.client.list_objects("tasks", {"project_id": project_id}):
                tasks[str(task["id"])] = task
        return tasks

    def _pull_gone(self, item_id: str, card: CardLink, now: float) -> list[Directive]:
        task = self.client.get_task(card.task_id)
        if task is not None and not task.get("checked") and not task.get("is_deleted"):
            return []  # moved out of the board's projects; leave it alone
        card.completed = True
        deleted = task is None or bool(task.get("is_deleted"))
        return [directives.from_completion(item_id, deleted=deleted, now=now)]

    def _pull_live(
        self, item_id: str, card: CardLink, task: dict, now: float
    ) -> list[Directive]:
        found: list[Directive] = []
        current = self.layout.step_of(str(task.get("section_id") or "")) or None
        previous = Step(card.section_step)
        if current is not None and current is not previous:
            found.append(directives.from_move(item_id, previous, current, now=now))
            card.section_step = current.value
            card.done_since = now if current is Step.DONE else None
        seen = set(card.seen_comment_ids)
        for comment in self.client.list_objects("comments", {"task_id": card.task_id}):
            comment_id = str(comment["id"])
            if comment_id in seen:
                continue
            card.seen_comment_ids.append(comment_id)
            content = str(comment.get("content", ""))
            if directives.is_bot_comment(content, self.config.bot_marker):
                continue
            found.append(directives.from_comment(item_id, comment, now=now))
        return found

    # -- tidy ----------------------------------------------------------------

    def archive_done(
        self,
        state: LedgerState,
        report: SyncReport | None = None,
        now: float | None = None,
    ) -> SyncReport:
        """Check off cards that have sat in Done longer than the configured hours."""
        report = report or SyncReport()
        hours = self.config.done_archive_hours
        if hours <= 0:
            return report
        stamp = now if now is not None else time.time()
        for item_id, card in state.cards.items():
            if card.completed or card.done_since is None:
                continue
            if stamp - card.done_since < hours * 3600:
                continue
            self._guard(card)
            self.client.set_task_completed(card.task_id, True)
            card.completed = True
            report.archived.append(item_id)
        return report

    # -- comments from agents -------------------------------------------------

    def comment(self, card: CardLink, text: str, author: str) -> str:
        """Post a bot-marked comment (agent update or peer review)."""
        self._guard(card)
        body = f"{self.config.bot_marker} {author}: {text.strip()}"
        created = self.client.create_object(
            "comments", {"task_id": card.task_id, "content": body}
        )
        comment_id = str(created["id"])
        card.seen_comment_ids.append(comment_id)
        return comment_id


def card_payload(config: BoardConfig, item: WorkItem) -> dict:
    footer = [
        f"device: {item.device} · harness: {item.harness} · step: {item.step.value}",
    ]
    if item.source != "report" or item.source_ref:
        footer.append(f"source: {item.source} {item.source_ref or ''}".rstrip())
    if item.url:
        footer.append(f"link: {item.url}")
    footer.append(f"{ITEM_FOOTER_KEY}: {item.item_id}")
    description = (item.summary.strip() + "\n\n---\n" + "\n".join(footer)).lstrip()
    return {
        "content": item.title,
        "description": description,
        "labels": config.labels_for(item.device, item.harness, item.step),
    }


def card_digest(config: BoardConfig, item: WorkItem) -> str:
    blob = json.dumps(card_payload(config, item), sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]
