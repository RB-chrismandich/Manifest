"""Reading this device's cards from Todoist, and commenting on them.

:class:`BoardView` reads the board's live tasks once per pass and turns them
into :class:`~manifest_agent.board.remote.Card` objects. It decides which
cards are this device's: the ones whose footer names this device, or that it
last wrote (``LedgerState.written``), unless another device holds a claim.
:class:`~manifest_agent.board.sync.BoardSync` builds the writes on top.
"""

from __future__ import annotations

from manifest_agent.board import directives, remote
from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.model import Directive
from manifest_agent.board.remote import Card, Seen
from manifest_agent.board.structure import Layout
from manifest_agent.board.todoist import TodoistClient


class ScopeError(RuntimeError):
    """A card resolved to a project outside the board; refusing to touch it."""


class BoardView:
    def __init__(
        self, client: TodoistClient, config: BoardConfig, layout: Layout
    ) -> None:
        self.client = client
        self.config = config
        self.layout = layout
        # Live board tasks. Pull always rereads Todoist; push reuses that read
        # only right after pull, and archive_done only right after pull/push.
        self._snapshot: dict[str, dict] | None = None
        self._authors: frozenset[str] | None = None  # read on first command
        self._protocol: frozenset[str] | None = None  # see known_authors
        self._comments: dict[str, list[dict]] = {}  # task id -> its comments

    # -- reading the board -----------------------------------------------------

    def _active_tasks(self) -> dict[str, dict]:
        """Active tasks in the board's projects, read once per pass."""
        if self._snapshot is None:
            self._snapshot = {}
            self._comments = {}
            for project_id in sorted(self.layout.project_ids()):
                for task in self.client.list_objects(
                    "tasks", {"project_id": project_id}
                ):
                    self._snapshot[str(task["id"])] = task
        return self._snapshot

    def _recheck(self, task_id: str) -> dict | None:
        """The task as Todoist has it right before a write, or None if it left.

        The snapshot plans a pass; a card can be checked off, deleted, or moved
        out of the board while the pass runs, so every write rereads it first.
        A card that left is dropped from the snapshot and the next pull
        retires it.
        """
        try:
            live = remote.live_task(self.client, self.layout, task_id)
        except remote.RemoteScopeError:
            if self._snapshot is not None:
                self._snapshot.pop(task_id, None)
            return None
        if self._snapshot is None:
            return live
        task = self._snapshot.setdefault(task_id, {})
        task.update(live)
        return task

    def _card(self, task_id: str) -> Card | None:
        task = self._active_tasks().get(task_id)
        return remote.to_card(task, self.config, self.layout) if task else None

    def _cards(self) -> list[Card]:
        cards = (
            remote.to_card(task, self.config, self.layout)
            for task in self._active_tasks().values()
        )
        return [card for card in cards if card is not None]

    def comments(self, task_id: str) -> list[dict]:
        """A card's comments, read once per pass."""
        if task_id not in self._comments:
            self._comments[task_id] = self.client.list_objects(
                "comments", {"task_id": task_id}
            )
        return self._comments[task_id]

    def held_elsewhere(self, card: Card) -> bool:
        """Another device holds a claim on the card."""
        comments = self.comments(card.task_id)
        held = remote.winner(comments, self.config.bot_marker, known_authors(self))
        return held is not None and held.get("device") != self.config.device

    def _mine(self, state: LedgerState, card: Card) -> bool:
        """The card is this device's to sync (before claims are checked)."""
        link = state.written.get(card.item_id)
        if link is not None:
            return not link.retired and link.task_id == card.task_id
        return card.device == self.config.device

    def my_cards(self, state: LedgerState) -> list[Card]:
        """This device's live cards that no other device has claimed."""
        return [
            card
            for card in self._cards()
            if self._mine(state, card) and not self.held_elsewhere(card)
        ]

    def new_comments(
        self, state: LedgerState, card: Card, rebuilt: bool, now: float
    ) -> list[Directive]:
        """Directives for the card's comments this device has not handled.

        On a card the ledger has no record of (``rebuilt``), comments already
        there are marked handled instead, so a reset ledger replays nothing.
        """
        found = []
        for comment in self.comments(card.task_id):
            directive_id = f"comment:{comment['id']}"
            content = str(comment.get("content", ""))
            if state.known(directive_id) or directives.is_bot_comment(
                content, self.config.bot_marker
            ):
                continue
            if rebuilt:
                state.acked[directive_id] = {
                    "by": "rebuild",
                    "at": now,
                    "task": card.task_id,
                }
                continue
            authorized = True
            if directives.command_of(content) is not None:
                if self._authors is None:
                    self._authors = allowed_authors(self.client, self.config)
                authorized = str(comment.get("posted_uid") or "") in self._authors
            found.append(
                directives.from_comment(
                    card.item_id, comment, now, authorized=authorized
                )
            )
        return found

    def _set_seen(self, card: Card, seen: Seen) -> None:
        task = self._recheck(card.task_id)
        if task is None:
            return
        description = remote.with_seen(str(task.get("description") or ""), seen)
        self.client.update_task(card.task_id, {"description": description})
        task["description"] = description

    # -- comments from agents -------------------------------------------------

    def comment(self, task_id: str, text: str, author: str) -> str:
        """Post a bot-marked comment (agent update, receipt, or peer review)."""
        if self._recheck(task_id) is None:
            raise ScopeError(
                f"card {task_id} is no longer active on the agent board; "
                "not touching it"
            )
        body = f"{self.config.bot_marker} {author}: {text.strip()}"
        created = self.client.create_object(
            "comments", {"task_id": task_id, "content": body}
        )
        return str(created["id"])


def known_authors(view: BoardView) -> frozenset[str]:
    """Who may post claims and handoff notes; read once per view."""
    if view._protocol is None:
        view._protocol = remote.protocol_authors(view.client, view.config)
    return view._protocol


def user_task_open(view: BoardView, card: Card) -> bool:
    """A handoff whose own task is still open: the handoff closes that first.

    A recurring task stays open after its occurrence is checked off, so once
    the handoff has settled it it no longer counts: a ``handoff done`` note
    and an occurrence that has moved on from the one the note names. Until
    then a retry still has work, so the card stays.
    """
    kind, _, ref = card.source.partition(" ")
    if kind != "gtd" or not ref:
        return False
    task = view.client.get_task(ref)
    if not task or task.get("checked") or task.get("is_deleted"):
        return False
    if not is_recurring(task):
        return True
    authors = known_authors(view)
    if handoff_record(view.client, view.config, ref, authors)[0] != "done":
        return True
    due = str((task.get("due") or {}).get("date") or "")
    return handoff_done_due(view.client, view.config, ref, authors) == due


def is_recurring(task: dict) -> bool:
    return bool((task.get("due") or {}).get("is_recurring"))


HANDOFF_ADDED = " · added labels: "
OCCURRENCE_DUE = " for the occurrence due "


def _handoff_notes(
    client: TodoistClient, config: BoardConfig, task_id: str, authors: frozenset[str]
) -> list[str]:
    """The task's handoff notes from ``authors``, oldest first.

    Only notes from ``authors`` count: anyone sharing the project could type
    the marker.
    """
    prefix = f"{config.bot_marker} handoff"
    found = client.list_objects("comments", {"task_id": task_id})
    comments = sorted(
        enumerate(remote.from_authors(found, authors)),
        key=lambda pair: (str(pair[1].get("posted_at") or ""), pair[0]),
    )
    contents = (str(comment.get("content") or "") for _index, comment in comments)
    return [content for content in contents if content.startswith(prefix)]


def handoff_record(
    client: TodoistClient, config: BoardConfig, task_id: str, authors: frozenset[str]
) -> tuple[str, list[str]]:
    """The latest handoff note on the task: ("open"|"returned"|"done"|"", labels)."""
    prefix = f"{config.bot_marker} handoff"
    state, labels = "", []
    for content in _handoff_notes(client, config, task_id, authors):
        if content.startswith(f"{prefix} returned"):
            state = "returned"
        elif content.startswith(f"{prefix} done"):
            state = "done"
        elif content.startswith(f"{prefix}:"):
            added = content.partition(HANDOFF_ADDED)[2].strip()
            state = "open"
            labels = [] if added in {"", "none"} else added.split(", ")
    return state, labels


def handoff_done_due(
    client: TodoistClient, config: BoardConfig, task_id: str, authors: frozenset[str]
) -> str | None:
    """The due date named by the latest ``handoff done`` note, if any."""
    prefix = f"{config.bot_marker} handoff done: "
    due = None
    for content in _handoff_notes(client, config, task_id, authors):
        if content.startswith(prefix) and " due " in content:
            due = content.partition(" due ")[2].partition(",")[0]
    return due


def handoff_open_due(
    client: TodoistClient, config: BoardConfig, task_id: str, authors: frozenset[str]
) -> str | None:
    """The occurrence the latest open handoff note accepted, if it names one."""
    prefix = f"{config.bot_marker} handoff: "
    due = None
    for content in _handoff_notes(client, config, task_id, authors):
        if content.startswith(prefix):
            text = content.partition(HANDOFF_ADDED)[0]
            due = text.partition(OCCURRENCE_DUE)[2] or None
    return due


def allowed_authors(client: TodoistClient, config: BoardConfig) -> frozenset[str]:
    """Todoist user ids whose comments may control agents."""
    if config.control.authorized_users:
        return frozenset(config.control.authorized_users)
    return frozenset({str(client.current_user()["id"])})
