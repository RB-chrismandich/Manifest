"""Board operations that work on Todoist alone, with no device ledger.

These are what any device, or the hosted bridge, can do: read cards, post a
comment, move a card, and claim open work. Every write first re-reads the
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

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.model import Step
from manifest_agent.board.structure import Layout
from manifest_agent.board.todoist import TodoistClient

ITEM_KEY = "manifest-item: "
UNASSIGNED = "unassigned"


class RemoteScopeError(RuntimeError):
    """The task is not an active card on the agent board."""


@dataclass(frozen=True)
class Card:
    task_id: str
    item_id: str
    title: str
    workstream: str
    column: str
    step: str
    device: str
    harness: str
    summary: str
    source: str = ""  # e.g. "gtd 123" for a handoff

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def _footer(description: str) -> dict[str, str]:
    """Fields from a card's footer: item, device, harness, step, source."""
    fields: dict[str, str] = {}
    for line in description.splitlines():
        if line.startswith(ITEM_KEY):
            fields["item"] = line[len(ITEM_KEY) :].strip()
        elif line.startswith("device: "):
            for part in line.split(" · "):
                key, _, value = part.partition(": ")
                fields[key.strip()] = value.strip()
        elif line.startswith("source: "):
            fields["source"] = line[len("source: ") :].strip()
    return fields


def _summary(description: str) -> str:
    return (
        description.split("\n\n---\n", 1)[0].strip() if "\n---\n" in description else ""
    )


def to_card(task: dict, config: BoardConfig, layout: Layout) -> Card | None:
    fields = _footer(str(task.get("description") or ""))
    if "item" not in fields:
        return None  # not a Manifest card (a person added it by hand)
    keys = {v: k for k, v in layout.projects.items()}
    step = layout.step_of(str(task.get("section_id") or ""))
    return Card(
        task_id=str(task["id"]),
        item_id=fields["item"],
        title=str(task.get("content") or ""),
        workstream=keys.get(str(task.get("project_id")), ""),
        column=config.columns[step] if step else "",
        step=step.value if step else "",
        device=fields.get("device", ""),
        harness=fields.get("harness", ""),
        summary=_summary(str(task.get("description") or "")),
        source=fields.get("source", ""),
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


def claim_text(marker: str, device: str, harness: str, session: str, nonce: str) -> str:
    return (
        f"{marker} claim device={device} harness={harness} "
        f"session={session or '-'} nonce={nonce}"
    )


def release_text(marker: str, device: str) -> str:
    return f"{marker} release device={device} nonce={secrets.token_hex(4)}"


def _parse(content: str, marker: str) -> tuple[str, dict[str, str]] | None:
    if not content.startswith(marker + " "):
        return None
    words = content[len(marker) + 1 :].split()
    if not words or words[0] not in {"claim", "release"}:
        return None
    fields = dict(word.split("=", 1) for word in words[1:] if "=" in word)
    return words[0], fields


def winner(comments: list[dict], marker: str) -> dict[str, str] | None:
    """The claim that holds the card: earliest after the latest release."""
    ordered = sorted(
        enumerate(comments),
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
    for card in list_cards(client, config, layout):
        if card.step != Step.QUEUED.value or card.harness != UNASSIGNED:
            continue
        comments = client.list_objects("comments", {"task_id": card.task_id})
        if winner(comments, config.bot_marker) is None:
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
    on one device cannot both win.
    """
    nonce = secrets.token_hex(6)
    text = claim_text(config.bot_marker, config.device, harness, session, nonce)
    post_comment(client, layout, card.task_id, text)
    comments = client.list_objects("comments", {"task_id": card.task_id})
    held = winner(comments, config.bot_marker) or {}
    return held.get("nonce") == nonce, held
