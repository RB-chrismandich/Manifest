"""Turn Todoist signals (comments, card moves, completion) into directives.

Comment commands are matched on the first word, with or without a leading
slash, case-insensitive::

    /cancel                  stop the work
    /archive                 accept and close; nothing more to do
    /move-on  (/approve)     approve this step and advance
    /review <harness> [note] ask another harness to review the work
    /retry [note]            redo the current step
    /pause                   hold until told otherwise

Anything else is free-text steering, delivered verbatim as data. Comment text
is never executed; agents decide how to act on it.
"""

from __future__ import annotations

import time

from manifest_agent.board.model import Action, Directive, Step, slug

_COMMANDS = {
    "cancel": Action.CANCEL,
    "stop": Action.CANCEL,
    "archive": Action.ARCHIVE,
    "move-on": Action.MOVE_ON,
    "moveon": Action.MOVE_ON,
    "approve": Action.MOVE_ON,
    "lgtm": Action.MOVE_ON,
    "review": Action.PEER_REVIEW,
    "peer-review": Action.PEER_REVIEW,
    "retry": Action.RETRY,
    "pause": Action.PAUSE,
    "hold": Action.PAUSE,
}


def is_bot_comment(content: str, marker: str) -> bool:
    return content.lstrip().startswith(marker)


def command_of(content: str) -> Action | None:
    """The control command a comment starts with, if any."""
    head = content.strip().partition(" ")[0]
    return _COMMANDS.get(head.lstrip("/").lower()) if head else None


def from_comment(
    item_id: str, comment: dict, now: float | None = None, authorized: bool = True
) -> Directive:
    """Parse one human comment into a directive for ``item_id``.

    A command from an author who may not control agents is delivered as
    plain steering text, marked ``unauthorized`` with the command it asked for.
    """
    content = str(comment.get("content", "")).strip()
    rest = content.partition(" ")[2]
    action = command_of(content)
    meta = {"comment_id": str(comment["id"]), "posted_at": comment.get("posted_at")}
    if action is not None and not authorized:
        meta.update(unauthorized=True, asked=action.value)
        action = None
        rest = content
    target = None
    text = content
    if action is Action.PEER_REVIEW:
        harness, _, note = rest.strip().partition(" ")
        target = slug(harness) if harness else None
        text = note.strip()
    elif action is not None:
        text = rest.strip()
    return Directive(
        directive_id=f"comment:{comment['id']}",
        item_id=item_id,
        action=action or Action.STEER,
        text=text,
        origin="comment",
        target_harness=target,
        received_at=now if now is not None else time.time(),
        meta=meta,
    )


def from_move(
    item_id: str,
    previous: Step,
    current: Step,
    now: float | None = None,
    seq: int | None = None,
    card: str = "",
) -> Directive:
    """A human dragged the card from ``previous`` to ``current``.

    ``seq`` is the card's move count (from its footer), which makes the id
    the same however often a pull sees the same drag. ``card`` is the Todoist
    task id, so a new card for the same item never reuses an old card's id.
    """
    stamp = now if now is not None else time.time()
    if current is Step.DONE:
        action = Action.MOVE_ON
    elif current is Step.BLOCKED:
        action = Action.PAUSE
    elif previous in {Step.REVIEW, Step.DONE} and current in {
        Step.WORKING,
        Step.PLANNING,
    }:
        action = Action.RETRY
    else:
        action = Action.MOVE
    return Directive(
        directive_id=(
            f"move:{item_id}:{card}:{seq}"
            if seq is not None
            else f"move:{item_id}:{previous.value}->{current.value}:{int(stamp)}"
        ),
        item_id=item_id,
        action=action,
        origin="move",
        target_step=current,
        received_at=stamp,
        meta={"from": previous.value},
    )


def from_completion(item_id: str, deleted: bool, now: float | None = None) -> Directive:
    """The card was checked off (or deleted): treat it as archive."""
    return from_removal(item_id, "delete" if deleted else "complete", now)


def from_removal(
    item_id: str, origin: str, now: float | None = None, card: str = ""
) -> Directive:
    """The card left the board (checked off, deleted, or moved out): archive.

    ``card`` keeps the id distinct when the same item gets a new card later.
    """
    stamp = now if now is not None else time.time()
    return Directive(
        directive_id=f"{origin}:{item_id}:{card}" if card else f"{origin}:{item_id}",
        item_id=item_id,
        action=Action.ARCHIVE,
        origin=origin,
        received_at=stamp,
    )
