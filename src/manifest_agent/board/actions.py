"""What each board command actually does, said back on the card.

Receipts
    After a pull, a command that controls an agent gets one ``[manifest]``
    reply on its card saying what happens next, so the board never implies
    more than was done: a /review says whether a reviewer was launched or
    only queued, a /cancel says how it reaches the agent, and a command from
    someone outside ``control.authorized_users`` says it went through as a
    plain note.

Dispatch
    ``manifest board dispatch`` is the only thing that launches anything.
    It turns each pending /review into a read-only manifest-delegate review
    (``delegate.py review --backend <harness> --background``) run in the
    session's working directory, and only when ``dispatch.delegate`` points
    at delegate.py on this device. Every other case is reported as
    unsupported with the reason; nothing falls back to another route.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.model import Action, Directive, WorkItem
from manifest_agent.board.sync import BoardSync, ScopeError, SyncReport

Runner = Callable[[Sequence[str], str], tuple[int, str]]


def _stop_receipt(item: WorkItem, verb: str) -> str:
    if item.source == "delegate":
        return (
            f"{verb} recorded on {item.device}. Delegate jobs are not stopped from "
            f"the board; run delegate.py cancel {item.source_ref} in its workspace."
        )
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


def _review_receipt(config: BoardConfig, item: WorkItem, harness: str) -> str:
    if config.dispatch.delegate and item.workdir:
        return (
            f"Review by {harness} queued on {item.device}. It starts as a "
            "read-only delegate review the next time manifest board dispatch "
            "--run runs there; no reviewer has started yet."
        )
    return (
        f"Review by {harness} queued for {harness} agents on {item.device}. "
        "No reviewer has been launched: dispatch is not set up for this card."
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
        return _review_receipt(config, item, directive.target_harness or "unknown")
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


# -- dispatch ----------------------------------------------------------------


@dataclass
class Dispatch:
    directive_id: str
    item_id: str
    status: str  # planned | launched | failed | unsupported
    detail: str
    command: list[str]

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def default_runner(command: Sequence[str], cwd: str) -> tuple[int, str]:
    done = subprocess.run(
        list(command),
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return done.returncode, (done.stdout or done.stderr).strip()[-500:]


def _plan(state: LedgerState, config: BoardConfig, directive: Directive) -> Dispatch:
    item = state.items.get(directive.item_id)
    harness = directive.target_harness or ""
    base = Dispatch(directive.directive_id, directive.item_id, "unsupported", "", [])
    delegate = config.dispatch.delegate
    if not delegate or not Path(delegate).expanduser().is_file():
        base.detail = "dispatch.delegate is not set to delegate.py on this device"
    elif item is None or not item.workdir or not Path(item.workdir).is_dir():
        base.detail = "the card has no working directory on this device"
    elif not harness:
        base.detail = "/review named no reviewer harness"
    else:
        base.status = "planned"
        base.command = [
            sys.executable,
            str(Path(delegate).expanduser()),
            "review",
            "--backend",
            harness,
            "--background",
        ]
        base.detail = item.workdir
    return base


def dispatch(
    state: LedgerState,
    config: BoardConfig,
    run: bool,
    runner: Runner = default_runner,
) -> list[Dispatch]:
    """Plan (or with ``run``, launch) every pending /review on this device."""
    results = []
    for directive in [d for d in state.inbox if d.action is Action.PEER_REVIEW]:
        planned = _plan(state, config, directive)
        if run and planned.status == "planned":
            code, output = runner(planned.command, planned.detail)
            planned.status = "launched" if code == 0 else "failed"
            planned.detail = output or f"exit {code}"
            if code == 0:
                state.ack({directive.directive_id}, by="dispatch", at=time.time())
        results.append(planned)
    return results
