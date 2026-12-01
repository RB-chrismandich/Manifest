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
from manifest_agent.board.model import Action, Directive, WorkItem
from manifest_agent.board.sync import BoardSync, ScopeError, SyncReport


def _stop_receipt(item: WorkItem, verb: str) -> str:
    if item.session:
        return (
            f"{verb} recorded for the {item.harness} session on {item.device}. It "
            "reaches the agent at its next hook event; a Claude Code session with "
            "the board hooks also refuses tool calls until it is acknowledged."
        )
    return (
        f"{verb} recorded on {item.device}. An agent sees it when it checks "
        "manifest board inbox; nothing stops the work automatically."
    )


def _review_receipt(item: WorkItem, harness: str) -> str:
    return (
        f"Review by {harness} queued on this card. No reviewer has been launched: "
        f"Manifest never starts one. The next {harness} session on {item.device} "
        "with the board hooks sees it at a hook event, or an agent there can "
        f"pick it up with manifest board inbox --harness {harness}."
    )


def receipt_text(
    state: LedgerState, config: BoardConfig, directive: Directive
) -> str | None:
    if directive.meta.get("unauthorized"):
        asked = directive.meta.get("asked", "command")
        return (
            f"/{asked} came from an account that may not control agents, so it "
            "was passed to the agent as a plain note."
        )
    item = state.items.get(directive.item_id)
    if item is None:
        return None
    if directive.action is Action.CANCEL:
        return _stop_receipt(item, "Cancel")
    if directive.action is Action.PAUSE and directive.origin == "comment":
        return _stop_receipt(item, "Pause")
    if directive.action is Action.PEER_REVIEW:
        return _review_receipt(item, directive.target_harness or "unknown")
    return None


def post_receipts(
    engine: BoardSync, state: LedgerState, report: SyncReport
) -> list[str]:
    """Reply once on each card whose new directive needs a receipt."""
    if not engine.config.control.receipts:
        return []
    posted = []
    for directive in report.directives:
        if directive.directive_id in state.receipts:
            continue
        text = receipt_text(state, engine.config, directive)
        card = state.cards.get(directive.item_id)
        if text is None or card is None:
            continue
        try:
            engine.comment(card, text, "board")
        except ScopeError:
            continue  # the card left the board; the archive covers it
        state.receipts.append(directive.directive_id)
        posted.append(directive.directive_id)
        engine.checkpoint()
    del state.receipts[:-500]
    return posted
