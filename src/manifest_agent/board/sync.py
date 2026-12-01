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
    * A card moved out of the board -> an archive directive (once); the card
      is retired and never written to again.
    * Every new comment without the bot marker -> a parsed directive. A
      command from anyone outside ``control.authorized_users`` (default: the
      token's own account) is delivered as plain text, marked unauthorized.

Every mutation is scoped against Todoist itself, not the ledger: before a
card is written, its live task must be active in one of the board's
workstream projects. ``manifest board sync`` pulls before it pushes, so cards
deleted, checked off, or moved out are retired before any write is tried.

``checkpoint`` is called after every remote write so the caller can persist
the ledger at once; a later failure then cannot lose the record of a write
that already happened. A card whose create succeeded remotely but was never
recorded is adopted by its ``manifest-item`` footer instead of duplicated.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from manifest_agent.board import directives, remote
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
    notices: list[str] = field(default_factory=list)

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
            "notices": self.notices,
        }


def no_checkpoint() -> None:
    return None


class BoardSync:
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
        self.checkpoint = checkpoint
        # Live board tasks. Pull always rereads Todoist; push reuses that read
        # only right after pull, and archive_done only right after pull/push.
        self._snapshot: dict[str, dict] | None = None
        self._reuse: frozenset[str] = frozenset()
        self._authors: frozenset[str] | None = None  # read on first command

    # -- push ---------------------------------------------------------------

    def push(
        self,
        state: LedgerState,
        report: SyncReport | None = None,
        now: float | None = None,
    ) -> SyncReport:
        report = report or SyncReport()
        stamp = now if now is not None else time.time()
        if "push" not in self._reuse:
            self._snapshot = None
        needed = {
            label
            for item in state.items.values()
            for label in card_payload(self.config, item)["labels"]
        }
        report.labels_created = ensure_labels(self.client, self.layout, sorted(needed))
        for item in state.items.values():
            card = state.cards.get(item.item_id)
            if card is None:
                adopted = _adopt(self._active_tasks(), item)
                card = (
                    adopted_link(self.layout, adopted, stamp)
                    if adopted
                    else self._create(item, stamp)
                )
                state.cards[item.item_id] = card
                report.created.append(item.item_id)
                self.checkpoint()
                if adopted is None:
                    continue
                # An adopted card holds whatever was sent before the reply was
                # lost; fall through so the current report is pushed onto it.
            if card.completed or card.owner or self._live_task(card) is None:
                continue  # retired, held by another device, or off the board
            if item.step.value != card.pushed_step and self._move(item, card, stamp):
                report.moved.append(item.item_id)
                self.checkpoint()
            if card_digest(self.config, item) != card.pushed_digest:
                self.client.update_task(card.task_id, card_payload(self.config, item))
                card.pushed_digest = card_digest(self.config, item)
                report.updated.append(item.item_id)
                self.checkpoint()
        self._reuse = frozenset({"archive"})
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
        self._active_tasks()[str(task["id"])] = {**task, **payload}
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
        live = self._active_tasks().get(card.task_id, {})
        live.update(project_id=card.project_id, section_id=target)
        head = self.layout.step_of(target) or item.step
        card.section_step = head.value
        card.done_since = now if head is Step.DONE else None
        return True

    def _section(self, item: WorkItem) -> str:
        key = self.config.workstream(item.workstream).key
        return self.layout.section_id(key, item.step)

    def _live_task(self, card: CardLink) -> dict | None:
        """The card's task as Todoist has it now, if it is active on the board."""
        task = self._active_tasks().get(card.task_id)
        if task is None or str(task.get("project_id")) not in self.layout.project_ids():
            return None
        card.project_id = str(task["project_id"])
        return task

    # -- pull ---------------------------------------------------------------

    def pull(
        self,
        state: LedgerState,
        report: SyncReport | None = None,
        now: float | None = None,
    ) -> SyncReport:
        report = report or SyncReport()
        stamp = now if now is not None else time.time()
        self._snapshot = None  # always read Todoist fresh before pulling
        for item_id, card in state.cards.items():
            if card.completed:
                continue
            task = self._live_task(card)
            found = (
                self._pull_gone(item_id, card, stamp)
                if task is None
                else self._pull_live(item_id, card, task, stamp)
            )
            for directive in found:
                if state.add_directive(directive):
                    report.directives.append(directive)
        self._reuse = frozenset({"push", "archive"})
        return report

    def _active_tasks(self) -> dict[str, dict]:
        """Active tasks in the board's projects, read once per pull."""
        if self._snapshot is None:
            self._snapshot = {}
            for project_id in self.layout.project_ids():
                for task in self.client.list_objects(
                    "tasks", {"project_id": project_id}
                ):
                    self._snapshot[str(task["id"])] = task
        return self._snapshot

    def _pull_gone(self, item_id: str, card: CardLink, now: float) -> list[Directive]:
        """Retire a card that left the board; it is never written to again."""
        task = self.client.get_task(card.task_id)
        card.completed = True
        if task is None or task.get("is_deleted"):
            origin = "delete"
        elif task.get("checked"):
            origin = "complete"
        else:  # moved into a project outside the board: the user took it over
            origin = "moved"
            card.project_id = str(task.get("project_id"))
        return [directives.from_removal(item_id, origin, now=now)]

    def _pull_live(
        self, item_id: str, card: CardLink, task: dict, now: float
    ) -> list[Directive]:
        found: list[Directive] = []
        comments = self.client.list_objects("comments", {"task_id": card.task_id})
        _follow_claims(card, comments, self.config)
        current = self.layout.step_of(str(task.get("section_id") or "")) or None
        previous = Step(card.section_step)
        if current is not None and current is not previous:
            if not card.owner:
                found.append(directives.from_move(item_id, previous, current, now))
            card.section_step = current.value
            card.done_since = now if current is Step.DONE else None
        seen = set(card.seen_comment_ids)
        for comment in comments:
            comment_id = str(comment["id"])
            if comment_id in seen:
                continue
            card.seen_comment_ids.append(comment_id)
            content = str(comment.get("content", ""))
            if card.owner or directives.is_bot_comment(content, self.config.bot_marker):
                continue  # bot notes, or a card another device now holds
            authorized = True
            if directives.command_of(content) is not None:
                if self._authors is None:
                    self._authors = allowed_authors(self.client, self.config)
                authorized = str(comment.get("posted_uid") or "") in self._authors
            found.append(
                directives.from_comment(item_id, comment, now, authorized=authorized)
            )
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
        if "archive" not in self._reuse:
            self._snapshot = None
        self._reuse = frozenset()
        for item_id, card in state.cards.items():
            if card.completed or card.owner or card.done_since is None:
                continue
            if stamp - card.done_since < hours * 3600:
                continue
            if self._live_task(card) is None:
                continue  # not on the board right now; the next pull retires it
            self.client.set_task_completed(card.task_id, True)
            card.completed = True
            report.archived.append(item_id)
            self.checkpoint()
        return report

    # -- comments from agents -------------------------------------------------

    def comment(self, card: CardLink, text: str, author: str) -> str:
        """Post a bot-marked comment (agent update or peer review)."""
        task = None if card.completed else self.client.get_task(card.task_id)
        live = (
            task is not None
            and not task.get("checked")
            and not task.get("is_deleted")
            and str(task.get("project_id")) in self.layout.project_ids()
        )
        if not live:
            raise ScopeError(
                f"card {card.task_id} is no longer active on the agent board; "
                "not touching it"
            )
        body = f"{self.config.bot_marker} {author}: {text.strip()}"
        created = self.client.create_object(
            "comments", {"task_id": card.task_id, "content": body}
        )
        comment_id = str(created["id"])
        card.seen_comment_ids.append(comment_id)
        return comment_id


def _follow_claims(card: CardLink, comments: list[dict], config: BoardConfig) -> None:
    """Hand a card to the device that won a claim on it, or take it back.

    When a claim from another device holds the card, this device stops
    writing it. When that claim is released, the push markers are cleared so
    the next push restores this device's view of the card.
    """
    held = remote.winner(comments, config.bot_marker)
    owner = held["device"] if held and held["device"] != config.device else ""
    if card.owner and not owner:
        card.pushed_step = card.pushed_digest = ""
    card.owner = owner


def allowed_authors(client: TodoistClient, config: BoardConfig) -> frozenset[str]:
    """Todoist user ids whose comments may control agents."""
    if config.control.authorized_users:
        return frozenset(config.control.authorized_users)
    return frozenset({str(client.current_user()["id"])})


def _adopt(tasks: dict[str, dict], item: WorkItem) -> dict | None:
    """A live card already made for this item (its create was not recorded)."""
    footer = f"{ITEM_FOOTER_KEY}: {item.item_id}"
    device = f"device: {item.device} ·"
    for task in tasks.values():
        lines = str(task.get("description") or "").splitlines()
        if footer in lines and any(line.startswith(device) for line in lines):
            return task
    return None


def adopted_link(layout: Layout, task: dict, now: float) -> CardLink:
    """Link an adopted card as Todoist has it, with nothing marked as pushed.

    The empty push markers make the same push send the current step and
    content, since what reached Todoist may predate the latest report.
    """
    head = layout.step_of(str(task.get("section_id") or "")) or Step.QUEUED
    return CardLink(
        task_id=str(task["id"]),
        project_id=str(task["project_id"]),
        section_step=head.value,
        pushed_step="",
        pushed_digest="",
        done_since=now if head is Step.DONE else None,
    )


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
