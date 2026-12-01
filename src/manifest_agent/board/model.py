"""Immutable records shared by the board ledger, sync engine, and CLI."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class Step(StrEnum):
    """Kanban column an agent work item sits in."""

    QUEUED = "queued"
    PLANNING = "planning"
    WORKING = "working"
    REVIEW = "review"
    BLOCKED = "blocked"
    DONE = "done"


class Action(StrEnum):
    """What the human (or a peer agent) asked an agent to do from Todoist."""

    STEER = "steer"  # free-text guidance from a comment
    CANCEL = "cancel"  # stop the work now
    ARCHIVE = "archive"  # accept and close the card; nothing more to do
    MOVE_ON = "move_on"  # approve the current step and advance
    PEER_REVIEW = "peer_review"  # ask another harness to review
    RETRY = "retry"  # redo the current step (e.g. card dragged back)
    PAUSE = "pause"  # hold until told otherwise
    MOVE = "move"  # card dragged to a column with no fixed meaning


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slug(value: str) -> str:
    """Lower-case, hyphenated label fragment (``Mac Studio`` -> ``mac-studio``)."""
    return _SLUG_RE.sub("-", value.lower()).strip("-") or "unknown"


@dataclass(frozen=True)
class WorkItem:
    """One unit of agent work as the board shows it.

    ``item_id`` is stable across reports from the same agent run. ``source`` and
    ``source_ref`` say where the item came from (``report`` for an agent that
    called ``manifest board report``; ``delegate`` plus a job id for a delegate
    job) so directives can be executed against the right system. ``session`` is
    the harness's own session id when a hook (or ``--session``) supplied one;
    directives for the item are routed to that session.
    """

    item_id: str
    title: str
    workstream: str
    device: str
    harness: str
    step: Step
    summary: str = ""
    source: str = "report"
    source_ref: str | None = None
    url: str | None = None
    session: str | None = None
    workdir: str | None = None  # local only; never written to the card

    def __post_init__(self) -> None:
        if not self.item_id or not self.title:
            raise ValueError("work item needs an item_id and a title")
        object.__setattr__(self, "step", Step(self.step))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["step"] = self.step.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkItem:
        known = set(cls.__dataclass_fields__)
        return cls(**{key: value for key, value in data.items() if key in known})


@dataclass(frozen=True)
class Directive:
    """Feedback read from Todoist, addressed to one work item.

    ``target_harness`` is set for peer-review requests. ``origin`` records which
    Todoist signal produced it (``comment``, ``move``, ``complete``) so an agent
    can tell a typed instruction from a drag.
    """

    directive_id: str
    item_id: str
    action: Action
    text: str = ""
    origin: str = "comment"
    target_harness: str | None = None
    target_step: Step | None = None
    received_at: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["action"] = self.action.value
        data["target_step"] = self.target_step.value if self.target_step else None
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Directive:
        known = set(cls.__dataclass_fields__)
        values = {key: value for key, value in data.items() if key in known}
        values["action"] = Action(values["action"])
        if values.get("target_step"):
            values["target_step"] = Step(values["target_step"])
        return cls(**values)
