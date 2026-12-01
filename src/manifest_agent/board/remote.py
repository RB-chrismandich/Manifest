"""The card is the record: its footer, and what any device can do with it.

A card's description is the summary, a ``---`` line, and a footer::

    device: Mac Studio · harness: claude-code · step: working
    session: 3f2c...            (when a hook made it)
    source: gtd 123             (a handoff from your own project)
    link: https://...
    seen: working 2 1733011200  (column sync last saw, moves counted, when)
    manifest-item: session-claude-code-1a2b3c4d5e

``step`` is what the agent last reported. ``seen`` is the column sync last
saw the card in, how many moves it has recorded, and when the card got
there; a card in a different column than ``seen`` was dragged by a person.
Any device can rebuild the board from these lines.

These are also what any device can do without its ledger: read cards, post
a comment, move a card, and claim open work. Every write first re-reads the
task and refuses unless it is active in one of the board's workstream
projects (the same live scope rule as sync).

Claims
    Open work is a card in Up next whose harness is ``unassigned`` (a GTD
    handoff). A device claims it by posting a marked comment, then re-reading
    the card's comments: the earliest claim after the latest release wins,
    so every device computes the same winner from the same comment list and
    only the winner starts. Todoist offers no compare-and-swap, so this
    ordering is the lock.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from urllib.parse import quote, unquote

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.model import Step, WorkItem
from manifest_agent.board.structure import Layout
from manifest_agent.board.todoist import TodoistClient

ITEM_KEY = "manifest-item: "
SEEN_KEY = "seen: "
SEPARATOR = "\n\n---\n"
UNASSIGNED = "unassigned"


class RemoteScopeError(RuntimeError):
    """The task is not an active card on the agent board."""


@dataclass(frozen=True)
class Seen:
    """The column sync last saw a card in, its move count, and since when."""

    step: Step
    count: int = 0
    at: float = 0.0

    def line(self) -> str:
        return f"{SEEN_KEY}{self.step.value} {self.count} {int(self.at)}"

    @classmethod
    def parse(cls, value: str) -> Seen | None:
        parts = value.split()
        try:
            return cls(Step(parts[0]), int(parts[1]), float(parts[2]))
        except (IndexError, ValueError):
            return None


@dataclass(frozen=True)
class Card:
    task_id: str
    item_id: str
    title: str
    workstream: str
    column: str
    step: str  # column head step (where the card is)
    device: str
    harness: str
    summary: str
    source: str = ""  # e.g. "gtd 123" for a handoff
    pushed: str = ""  # step the agent last reported (footer ``step:``)
    session: str = ""
    url: str = ""
    seen: Seen | None = None

    def to_dict(self) -> dict:
        data = dict(self.__dict__)
        data["seen"] = self.seen.line()[len(SEEN_KEY) :] if self.seen else None
        return data

    def item(self, default_workstream: str) -> WorkItem:
        """The work item as the card shows it."""
        kind, _, ref = self.source.partition(" ")
        step = self.pushed or self.step or Step.QUEUED.value
        return WorkItem(
            item_id=self.item_id,
            title=self.title or self.item_id,
            workstream=self.workstream or default_workstream,
            device=self.device,
            harness=self.harness or "unknown",
            step=Step(step),
            summary=self.summary,
            source=kind or "report",
            source_ref=ref or None,
            url=self.url or None,
            session=self.session or None,
        )


def _footer(description: str) -> dict[str, str]:
    """Fields from a card's footer (only lines after the ``---`` separator)."""
    fields: dict[str, str] = {}
    if SEPARATOR.lstrip("\n") not in description:
        return fields
    tail = description.rpartition(SEPARATOR.lstrip("\n"))[2]
    for line in tail.splitlines():
        if line.startswith(ITEM_KEY):
            fields["item"] = line[len(ITEM_KEY) :].strip()
        elif line.startswith("device: "):
            for part in line.split(" · "):
                key, _, value = part.partition(": ")
                fields[key.strip()] = value.strip()
        else:
            key, sep, value = line.partition(": ")
            if sep and key in {"source", "session", "link", "seen"}:
                fields[key] = value.strip()
    return fields


def _summary(description: str) -> str:
    marker = SEPARATOR.lstrip("\n")
    return description.rpartition(marker)[0].strip() if marker in description else ""


def describe(item: WorkItem, seen: Seen | None) -> str:
    """The card description for ``item``: summary, separator, footer."""
    footer = [
        f"device: {item.device} · harness: {item.harness} · step: {item.step.value}",
    ]
    if item.session:
        footer.append(f"session: {item.session}")
    if item.source != "report" or item.source_ref:
        footer.append(f"source: {item.source} {item.source_ref or ''}".rstrip())
    if item.url:
        footer.append(f"link: {item.url}")
    if seen is not None:
        footer.append(seen.line())
    footer.append(f"{ITEM_KEY}{item.item_id}")
    return (item.summary.strip() + SEPARATOR + "\n".join(footer)).lstrip()


def with_seen(description: str, seen: Seen) -> str:
    """``description`` with its footer's seen line set to ``seen``."""
    head, marker, tail = description.rpartition(SEPARATOR.lstrip("\n"))
    lines = [line for line in tail.splitlines() if not line.startswith(SEEN_KEY)]
    at = next(
        (i for i, line in enumerate(lines) if line.startswith(ITEM_KEY)), len(lines)
    )
    lines.insert(at, seen.line())
    return head + marker + "\n".join(lines)


def to_card(task: dict, config: BoardConfig, layout: Layout) -> Card | None:
    description = str(task.get("description") or "")
    fields = _footer(description)
    if "item" not in fields:
        return None  # not a Manifest card (a person added it by hand)
    keys = {v: k for k, v in layout.projects.items()}
    step = layout.step_of(str(task.get("section_id") or ""))
    pushed = fields.get("step", "")
    return Card(
        task_id=str(task["id"]),
        item_id=fields["item"],
        title=str(task.get("content") or ""),
        workstream=keys.get(str(task.get("project_id")), ""),
        column=config.columns[step] if step else "",
        step=step.value if step else "",
        device=fields.get("device", ""),
        harness=fields.get("harness", ""),
        summary=_summary(description),
        source=fields.get("source", ""),
        pushed=pushed if pushed in {s.value for s in Step} else "",
        session=fields.get("session", ""),
        url=fields.get("link", ""),
        seen=Seen.parse(fields.get("seen", "")),
    )


def board_tasks(client: TodoistClient, layout: Layout) -> list[dict]:
    tasks = []
    for project_id in sorted(layout.project_ids()):
        tasks.extend(client.list_objects("tasks", {"project_id": project_id}))
    return tasks


def list_cards(
    client: TodoistClient, config: BoardConfig, layout: Layout
) -> list[Card]:
    cards = [to_card(task, config, layout) for task in board_tasks(client, layout)]
    return [card for card in cards if card is not None]


def live_task(client: TodoistClient, layout: Layout, task_id: str) -> dict:
    """The task, if it is active on the board right now; else raise."""
    task = client.get_task(task_id)
    if (
        task is None
        or task.get("checked")
        or task.get("is_deleted")
        or str(task.get("project_id")) not in layout.project_ids()
    ):
        raise RemoteScopeError(f"{task_id} is not an active card on the agent board")
    return task


def find_card(
    client: TodoistClient, config: BoardConfig, layout: Layout, ref: str
) -> Card:
    """A card by Todoist task id or Manifest item id."""
    for card in list_cards(client, config, layout):
        if ref in {card.task_id, card.item_id}:
            return card
    raise RemoteScopeError(f"no active board card for {ref!r}")


def post_comment(client: TodoistClient, layout: Layout, task_id: str, text: str) -> str:
    live_task(client, layout, task_id)
    created = client.create_object("comments", {"task_id": task_id, "content": text})
    return str(created["id"])


def move_card(
    client: TodoistClient,
    config: BoardConfig,
    layout: Layout,
    task_id: str,
    column: str,
) -> str:
    """Move a card to ``column`` within its own workstream project."""
    task = live_task(client, layout, task_id)
    keys = {v: k for k, v in layout.projects.items()}
    step = config.head_step(column)
    if step is None:
        known = ", ".join(config.column_names())
        raise ValueError(f"unknown column {column!r} (known: {known})")
    target = layout.section_id(keys[str(task["project_id"])], step)
    client.move_task(task_id, target)
    return target


# -- claims ------------------------------------------------------------------


def _field(value: str) -> str:
    """One claim field, percent-encoded so spaces and ``=`` survive parsing."""
    return quote(value, safe="")


def claim_text(marker: str, device: str, harness: str, session: str, nonce: str) -> str:
    return (
        f"{marker} claim device={_field(device)} harness={_field(harness)} "
        f"session={_field(session or '-')} nonce={nonce}"
    )


def release_text(marker: str, device: str) -> str:
    return f"{marker} release device={_field(device)} nonce={secrets.token_hex(4)}"


def _parse(content: str, marker: str) -> tuple[str, dict[str, str]] | None:
    if not content.startswith(marker + " "):
        return None
    words = content[len(marker) + 1 :].split()
    if not words or words[0] not in {"claim", "release"}:
        return None
    pairs = (word.split("=", 1) for word in words[1:] if "=" in word)
    return words[0], {key: unquote(value) for key, value in pairs}


def protocol_authors(client: TodoistClient, config: BoardConfig) -> frozenset[str]:
    """Accounts whose marked comments count as Manifest's own (claims, handoffs).

    The marker is plain text anyone can type, so a claim, release, or handoff
    note counts only from the token's own account or an authorized user.
    """
    own = str(client.current_user()["id"])
    return frozenset({own, *config.control.authorized_users})


def from_authors(comments: list[dict], authors: frozenset[str]) -> list[dict]:
    """The comments posted by one of these accounts, in their original order."""
    return [c for c in comments if str(c.get("posted_uid") or "") in authors]


def winner(
    comments: list[dict], marker: str, authors: frozenset[str]
) -> dict[str, str] | None:
    """The claim that holds the card: earliest after the latest release."""
    ordered = sorted(
        enumerate(from_authors(comments, authors)),
        key=lambda pair: (str(pair[1].get("posted_at") or ""), pair[0]),
    )
    holder = None
    for _index, comment in ordered:
        parsed = _parse(str(comment.get("content") or ""), marker)
        if parsed is None:
            continue
        verb, fields = parsed
        if verb == "release" and holder and fields.get("device") == holder["device"]:
            holder = None
        elif verb == "claim" and holder is None and fields.get("device"):
            holder = fields
    return holder


def open_work(client: TodoistClient, config: BoardConfig, layout: Layout) -> list[Card]:
    """Unassigned cards in Up next that no one holds a claim on."""
    found = []
    authors: frozenset[str] | None = None
    for card in list_cards(client, config, layout):
        if card.step != Step.QUEUED.value or card.harness != UNASSIGNED:
            continue
        authors = authors or protocol_authors(client, config)
        comments = client.list_objects("comments", {"task_id": card.task_id})
        if winner(comments, config.bot_marker, authors) is None:
            found.append(card)
    return found


def claim(
    client: TodoistClient,
    config: BoardConfig,
    layout: Layout,
    card: Card,
    harness: str,
    session: str = "",
) -> tuple[bool, dict[str, str]]:
    """Post a claim; returns (won, the claim that holds the card).

    Won means the holding claim is this one (same nonce), so two sessions
    on one device cannot both win. Only open work (unassigned, in Up next)
    can be claimed, so a claim never takes over a card already being worked.
    """
    if card.step != Step.QUEUED.value or card.harness != UNASSIGNED:
        raise RemoteScopeError(f"{card.item_id} is not open work in Up next")
    nonce = secrets.token_hex(6)
    text = claim_text(config.bot_marker, config.device, harness, session, nonce)
    post_comment(client, layout, card.task_id, text)
    comments = client.list_objects("comments", {"task_id": card.task_id})
    held = winner(comments, config.bot_marker, protocol_authors(client, config)) or {}
    return held.get("nonce") == nonce, held
