"""What each board command actually does, said back on the card.

Receipts
    After a pull, a command that controls an agent gets one ``[manifest]``
    reply on its card saying what happens next, so the board never implies
    more than was done: a /review says it was only queued for the named
    harness (Manifest launches no reviewer), a /cancel says how it reaches
    the agent, and a command from someone outside
    ``control.authorized_users`` says it went through as a plain note.
"""

from __future__ import annotations

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.model import Action, Directive
from manifest_agent.board.sync import BoardSync, ScopeError, SyncReport


def _stop_receipt(directive: Directive, device: str, verb: str) -> str:
    harness = directive.meta.get("harness") or "unknown"
    if directive.meta.get("session"):
        return (
            f"{verb} recorded for the {harness} session on {device}. It "
            "reaches the agent at its next hook event; a Claude Code session with "
            "the board hooks also refuses tool calls until it is acknowledged."
        )
    return (
        f"{verb} recorded on {device}. An agent sees it when it checks "
        "manifest board inbox; nothing stops the work automatically."
    )


def _review_receipt(device: str, harness: str) -> str:
    return (
        f"Review by {harness} queued on this card. No reviewer has been launched: "
        f"Manifest never starts one. The next {harness} session on {device} "
        "with the board hooks sees it at a hook event, or an agent there can "
        f"pick it up with manifest board inbox --harness {harness}."
    )


def receipt_text(
    state: LedgerState, config: BoardConfig, directive: Directive
) -> str | None:
    """What the card should say back about this directive, if anything.

    The directive reached this device, so this device holds the card.
    """
    del state  # the directive carries what the receipt needs
    if directive.meta.get("unauthorized"):
        asked = directive.meta.get("asked", "command")
        return (
            f"/{asked} came from an account that may not control agents, so it "
            "was passed to the agent as a plain note."
        )
    if directive.action is Action.CANCEL:
        return _stop_receipt(directive, config.device, "Cancel")
    if directive.action is Action.PAUSE and directive.origin == "comment":
        return _stop_receipt(directive, config.device, "Pause")
    if directive.action is Action.PEER_REVIEW:
        return _review_receipt(config.device, directive.target_harness or "unknown")
    return None


def post_receipts(
    engine: BoardSync, state: LedgerState, report: SyncReport
) -> list[str]:
    """Reply once on each card whose new directive needs a receipt.

    A pull reports each directive once, so each receipt is posted once.
    """
    if not engine.config.control.receipts:
        return []
    posted = []
    for directive in report.directives:
        text = receipt_text(state, engine.config, directive)
        task_id = directive.meta.get("task")
        if text is None or not task_id:
            continue
        try:
            engine.comment(str(task_id), text, "board")
        except ScopeError:
            continue  # the card left the board; the archive covers it
        posted.append(directive.directive_id)
    return posted
