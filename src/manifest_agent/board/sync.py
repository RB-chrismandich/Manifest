"""Write queued reports onto Todoist cards and read human feedback back.

The cards are the record (see :mod:`remote` for the footer). This device's
cards are the ones whose footer names this device, or that it last wrote
(``LedgerState.written``), unless another device holds a claim on them.

Push rules
    * A queued report for an item with no card becomes a card in its
      workstream project, in the column for its step, labelled ``agent``,
      ``device-<name>``, ``harness-<name>``.
    * Otherwise the report is merged over what the card shows. The card is
      only moved when the agent reports a *new* step (one that differs from
      the footer's ``step``). If the human dragged the card since, that move
      stands until the agent reports again, so sync never fights a drag.
    * Several steps can share a column (planning and working both sit in
      Working); a new step in the same column is recorded without a move.
    * Content, description, and labels are rewritten only when they differ
      from the live task.
    * A card that has sat in Done for ``done_archive_hours`` is checked off by
      :meth:`BoardSync.archive_done`, so boards stay short. That close is the
      bot's own and never comes back as an archive directive.

Pull rules
    * A card in a different column than its footer's ``seen`` line -> a move
      directive, whose id counts the card's moves; the seen line is then
      rewritten.
    * A card this device wrote that is checked off, deleted, or moved out of
      the board -> an archive directive (once); the item is retired and never
      written again.
    * Every comment without the bot marker that this device has not queued
      or acknowledged -> a parsed directive. A command from anyone outside
      ``control.authorized_users`` (default: the token's own account) is
      delivered as plain text, marked unauthorized.
    * A card this device finds with no local record (a new or reset ledger)
      is taken up from its footer; comments already on it are not replayed.

Every mutation is scoped against Todoist itself: before a card is written,
its live task must be active in one of the board's workstream projects.
``manifest board sync`` pulls before it pushes, so cards deleted, checked
off, or moved out are retired before any write is tried.

``checkpoint`` is called after every remote write so the caller can persist
the ledger at once; a later failure then cannot lose the record of a write
that already happened. A card whose create succeeded remotely but was never
recorded is adopted by its footer (item and device) instead of duplicated.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from manifest_agent.board import directives, remote
from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import HANDOFF_PREFIX, LedgerState, Written
from manifest_agent.board.model import Directive, Step, WorkItem
from manifest_agent.board.remote import Card, Seen
from manifest_agent.board.structure import Layout, ensure_labels
from manifest_agent.board.todoist import TodoistClient
from manifest_agent.board.view import (
    BoardView,
    ScopeError,
    allowed_authors,
    user_task_open,
)

__all__ = [
    "BoardSync",
    "ScopeError",
    "SyncReport",
    "allowed_authors",
    "card_payload",
    "merge",
    "no_checkpoint",
]

ITEM_FOOTER_KEY = "manifest-item"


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


class BoardSync(BoardView):
    def __init__(
        self,
        client: TodoistClient,
        config: BoardConfig,
        layout: Layout,
        checkpoint: Callable[[], None] = no_checkpoint,
    ) -> None:
        super().__init__(client, config, layout)
        self.checkpoint = checkpoint
        self._reuse: frozenset[str] = frozenset()  # see BoardView._snapshot

    # -- push ---------------------------------------------------------------

    def push(
        self,
        state: LedgerState,
        report: SyncReport | None = None,
        now: float | None = None,
    ) -> SyncReport:
        """Write each queued report onto its card; drop it from the queue."""
        report = report or SyncReport()
        stamp = now if now is not None else time.time()
        if "push" not in self._reuse:
            self._snapshot = None
        plans = []
        for item_id, fields in list(state.queue.items()):
            plan = self._plan(state, item_id, fields, report)
            if plan is not None:
                plans.append(plan)
        needed = {
            label
            for _id, item, _card in plans
            for label in self.config.labels_for(item.device, item.harness, item.step)
        }
        report.labels_created = ensure_labels(self.client, self.layout, sorted(needed))
        for item_id, item, card in plans:
            if card is None:
                self._create(state, item, stamp)
                report.created.append(item_id)
            else:
                if item_id not in state.written:  # made before a lost reply
                    report.created.append(item_id)
                if not self._update(state, item, card, stamp, report):
                    continue  # the card changed mid-pass; keep the report
            state.queue.pop(item_id, None)
            self.checkpoint()
        self._reuse = frozenset({"archive"})
        return report

    def _plan(
        self,
        state: LedgerState,
        item_id: str,
        fields: dict[str, Any],
        report: SyncReport,
    ) -> tuple[str, WorkItem, Card | None] | None:
        """What to write for one queued report, or None to leave it for now."""
        if _closed(state, item_id, fields):
            return None  # the card was closed; never revive it
        link = state.written.get(item_id)
        if link is not None:
            card = self._card(link.task_id)
            if card is None:
                return None  # off the board right now; the next pull retires it
        else:
            card = self._adopt(item_id, str(fields.get("device") or self.config.device))
        if card is not None and self.held_elsewhere(card):
            state.queue.pop(item_id, None)
            report.notices.append(f"{item_id}: claimed by another device; not written")
            return None
        try:
            item = merge(self.config, item_id, card, fields)
        except (ValueError, TypeError) as error:
            state.queue.pop(item_id, None)  # retrying cannot fix it
            report.notices.append(f"{item_id}: report dropped ({error})")
            return None
        return item_id, item, card

    def _adopt(self, item_id: str, device: str) -> Card | None:
        """A live card already made for this item (its create was not recorded)."""
        for card in self._cards():
            if card.item_id == item_id and card.device == device:
                return card
        return None

    def _create(self, state: LedgerState, item: WorkItem, now: float) -> None:
        project_id = self.layout.projects[self.config.workstream(item.workstream).key]
        section = self._section(item)
        seen = Seen(self.layout.step_of(section) or item.step, 0, now)
        payload = {
            **card_payload(self.config, item, seen),
            "project_id": project_id,
            "section_id": section,
        }
        task = self.client.create_object("tasks", payload)
        self._active_tasks()[str(task["id"])] = {**task, **payload}
        state.written[item.item_id] = Written(
            str(task["id"]), item.harness, item.session, at=now
        )

    def _update(
        self,
        state: LedgerState,
        item: WorkItem,
        card: Card,
        now: float,
        report: SyncReport,
    ) -> bool:
        """Write the report onto its card; False if the card changed mid-pass."""
        task = self._active_tasks()[card.task_id]
        head = self.layout.step_of(str(task.get("section_id") or ""))
        seen = card.seen or Seen(head or item.step, 0, now)
        link = state.written.get(item.item_id) or Written(card.task_id)
        link.task_id, link.harness, link.session = (
            card.task_id,
            item.harness,
            item.session,
        )
        state.written[item.item_id] = link
        target = _target(self.layout, self.config, item, card, task)
        planned = str(task.get("section_id") or "")
        fresh = False  # reread from Todoist in this call
        if target and planned != target:
            task, fresh = self._recheck(card.task_id), True
            if task is None:
                return False  # left the board; the next pull retires it
            if str(task.get("section_id") or "") != planned:
                return False  # moved by hand; the next pull reads the move
            head = self.layout.step_of(target) or item.step
            link.expect = head.value  # a pull that finds it there knows why
            self.checkpoint()
            self.client.move_task(card.task_id, target)
            key = self.config.workstream(item.workstream).key
            task.update(project_id=self.layout.projects[key], section_id=target)
            seen = Seen(head, seen.count, now)
            report.moved.append(item.item_id)
            self.checkpoint()
        payload = card_payload(self.config, item, seen)
        if _differs(task, payload):
            task = task if fresh else self._recheck(card.task_id)
            if task is None:
                return False
            self.client.update_task(card.task_id, payload)
            task.update(payload)
            report.updated.append(item.item_id)
        link.expect, link.at = "", now
        return True

    def _section(self, item: WorkItem) -> str:
        key = self.config.workstream(item.workstream).key
        return self.layout.section_id(key, item.step)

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
        tasks = self._active_tasks()
        for item_id, link in list(state.written.items()):
            if not link.retired and link.task_id not in tasks:
                _pull_left(self, state, report, item_id, stamp)
        live: set[str] = set()
        for card in self._cards():
            if not self._mine(state, card):
                continue
            if _held(self, state, card):
                continue
            live.add(card.task_id)
            self._pull_card(state, card, stamp, report)
        state.forget_acks(live, stamp)
        self._reuse = frozenset({"push", "archive"})
        return report

    def _pull_card(
        self, state: LedgerState, card: Card, now: float, report: SyncReport
    ) -> None:
        link = state.written.get(card.item_id)
        rebuilt = link is None
        if link is None:
            link = state.written[card.item_id] = Written(card.task_id, at=now)
        pending = state.queue.get(card.item_id, {})  # newer than the footer
        harness = str(pending.get("harness") or card.harness)
        session = pending.get("session", card.session) or None
        link.harness, link.session = harness, session
        address = (card.task_id, harness, session)
        head = Step(card.step) if card.step else None
        seen = card.seen
        if head is not None and (seen is None or seen.step is not head):
            if seen is None or link.expect == head.value:  # Manifest's own move
                self._set_seen(card, Seen(head, seen.count if seen else 0, now))
            else:
                found = directives.from_move(
                    card.item_id, seen.step, head, now, seen.count + 1, card.task_id
                )
                _add(state, report, _addressed(found, *address))
                self.checkpoint()  # queued before the footer says it was seen
                self._set_seen(card, Seen(head, seen.count + 1, now))
            self.checkpoint()
        link.expect = ""
        for found in self.new_comments(state, card, rebuilt, now):
            _add(state, report, _addressed(found, *address))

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
        for card in self.my_cards(state):
            seen = card.seen
            in_done = card.step == Step.DONE.value
            if not in_done or seen is None or seen.step is not Step.DONE:
                continue
            if stamp - seen.at < hours * 3600 or user_task_open(self, card):
                continue
            live = self._recheck(card.task_id)
            if live is None or (
                self.layout.step_of(str(live.get("section_id") or "")) is not Step.DONE
            ):
                continue  # left the board or Done since the pass began
            self.client.set_task_completed(card.task_id, True)
            self._active_tasks().pop(card.task_id, None)
            state.written.setdefault(card.item_id, Written(card.task_id))
            state.retire(card.item_id, stamp, archived=True)
            report.archived.append(card.item_id)
            self.checkpoint()
        return report


def _add(state: LedgerState, report: SyncReport, found: Directive) -> None:
    if state.add_directive(found):
        report.directives.append(found)


def _closed(state: LedgerState, item_id: str, fields: dict[str, Any]) -> bool:
    """True when the item's card was closed for good (its report is dropped).

    A card checked off from Done is the exception: a report that puts its
    session back to work forgets the old card, so the next push makes a new one.
    """
    link = state.written.get(item_id)
    if link is None or not link.retired:
        return False
    if link.archived and str(fields.get("step") or "done") != Step.DONE.value:
        del state.written[item_id]
        return False
    state.queue.pop(item_id, None)
    return True


def _pull_left(
    sync: BoardSync, state: LedgerState, report: SyncReport, item_id: str, now: float
) -> None:
    """An item's card left the board: retire it, with news for its agent."""
    link = state.written[item_id]
    if link.remote:  # another device's card: its news is not ours
        state.retire(item_id, now)
        return
    _add(state, report, _pull_gone(sync, state, item_id, link, now))


def _held(sync: BoardSync, state: LedgerState, card: Card) -> bool:
    """Another device holds the card, so this one lets it go.

    A handoff card's link is kept, marked remote, so the intake device can
    still tell how the handoff ended; any other link is dropped.
    """
    link = state.written.get(card.item_id)
    if not sync.held_elsewhere(card):
        if link is not None:
            link.remote = False  # released back to this device
        return False
    if link is not None and card.item_id.startswith(HANDOFF_PREFIX):
        link.remote = True
    elif link is not None:
        del state.written[card.item_id]  # now another device's card
    return True


def _pull_gone(
    sync: BoardSync, state: LedgerState, item_id: str, link: Written, now: float
) -> Directive:
    """Retire an item whose card left the board; it is never written again,
    unless it was checked off from Done and its session resumes."""
    task = sync.client.get_task(link.task_id)
    if task is None or task.get("is_deleted"):
        origin = "delete"
    elif task.get("checked"):
        origin = "complete"
    else:  # moved into a project outside the board: the user took it over
        origin = "moved"
    tidied = (
        origin == "complete"
        and sync.layout.step_of(str(task.get("section_id") or "")) is Step.DONE
    )
    state.retire(item_id, now, archived=tidied)
    found = directives.from_removal(item_id, origin, now, link.task_id)
    return _addressed(found, link.task_id, link.harness, link.session)


def _target(
    layout: Layout, config: BoardConfig, item: WorkItem, card: Card, task: dict
) -> str:
    """The column the report moves the card to, or "" to leave it where it is.

    A new step moves it; so does a new workstream, which keeps the column a
    person may have dragged it to. Otherwise a human drag stands.
    """
    key = config.workstream(item.workstream).key
    if item.step.value != card.pushed:
        return layout.section_id(key, item.step)
    if layout.projects[key] == str(task.get("project_id")):
        return ""
    head = layout.step_of(str(task.get("section_id") or ""))
    return layout.section_id(key, head or item.step)


def _addressed(
    directive: Directive, task_id: str, harness: str, session: str | None
) -> Directive:
    """The directive with the card and session it is for, from the footer."""
    meta = {**directive.meta, "task": task_id, "harness": harness, "session": session}
    return dataclasses.replace(directive, meta=meta)


def _differs(task: dict, payload: dict) -> bool:
    for key, value in payload.items():
        if key == "labels":
            if set(task.get("labels") or []) != set(value):
                return True
        elif task.get(key) != value:
            return True
    return False


def merge(
    config: BoardConfig, item_id: str, card: Card | None, fields: dict[str, Any]
) -> WorkItem:
    """A queued report merged over what the card shows (None fields ignored)."""
    base = (
        card.item(config.default_workstream).to_dict()
        if card is not None
        else {
            "item_id": item_id,
            "workstream": config.default_workstream,
            "device": config.device,
            "harness": "unknown",
            "step": Step.QUEUED.value,
        }
    )
    updates = {key: value for key, value in fields.items() if value is not None}
    merged = {**base, **updates, "item_id": item_id}
    if not merged.get("title"):
        raise ValueError(f"{item_id}: --title is required for a new item")
    config.workstream(merged["workstream"])
    return WorkItem.from_dict(merged)


def card_payload(config: BoardConfig, item: WorkItem, seen: Seen | None) -> dict:
    return {
        "content": item.title,
        "description": remote.describe(item, seen),
        "labels": config.labels_for(item.device, item.harness, item.step),
    }
