"""``manifest board hook <client> <event>``: lifecycle hooks -> the board.

Each supported client's documented hook events map onto four board events:

    start     session began or resumed: report the item as working and show
              every pending directive for the session
    prompt    the user sent a prompt: back to working; show new directives
    turn_end  the agent finished its turn and is waiting on the user: review
    end       the session ended: done
    tool      (Claude Code only) a tool is about to run: refuse it while a
              /cancel or /pause for this session is unacknowledged

Only events in :data:`CLIENTS` are wired; nothing is emulated for a client
that does not document it. A hook never breaks its harness: every failure
exits 0 with the client's neutral reply, and a busy ledger spools the write.
The one exception is ``tool``: a tool call the hook cannot check is refused
while any stop for the harness is pending, or when pending stops can't be read.
Directive text comes from Todoist comments and is framed as data.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import Ledger
from manifest_agent.board.locking import LockBusy
from manifest_agent.board.model import Step
from manifest_agent.board.reports import (
    HOOK_LOCK_SECONDS,
    locked,
    preview,
    record,
    session_item_id,
)
from manifest_agent.board.routing import (
    due,
    fit,
    for_session,
    harness_stopped,
    mark_delivered,
    owner_of,
    stop_directive,
)
from manifest_agent.hooks.core import safe_reason

CONTEXT_CAP = 9000  # Claude Code caps injected context at 10,000 characters
STDIN_SECONDS = 5.0


@dataclass(frozen=True)
class ClientSpec:
    harness: str
    label: str
    events: dict[str, str]  # native event name -> board event
    session_key: str
    reply: str  # claude | codex | gemini | antigravity


CLIENTS: dict[str, ClientSpec] = {
    "claude-code": ClientSpec(
        "claude-code",
        "Claude Code",
        {
            "SessionStart": "start",
            "UserPromptSubmit": "prompt",
            "Stop": "turn_end",
            "SessionEnd": "end",
            "PreToolUse": "tool",
        },
        "session_id",
        "claude",
    ),
    "codex": ClientSpec(
        "codex",
        "Codex",
        {
            "SessionStart": "start",
            "UserPromptSubmit": "prompt",
            "Stop": "turn_end",
            "SessionEnd": "end",
        },
        "session_id",
        "codex",
    ),
    "gemini": ClientSpec(
        "gemini-cli",
        "Gemini CLI",
        {
            "SessionStart": "start",
            "BeforeAgent": "prompt",
            "AfterAgent": "turn_end",
            "SessionEnd": "end",
        },
        "session_id",
        "gemini",
    ),
    "antigravity": ClientSpec(
        "antigravity",
        "Antigravity",
        {"SessionStart": "start", "PreInvocation": "prompt", "Stop": "turn_end"},
        "conversationId",
        "antigravity",
    ),
}

_STEPS = {
    "start": Step.WORKING,
    "prompt": Step.WORKING,
    "turn_end": Step.REVIEW,
    "end": Step.DONE,
}
_SUMMARIES = {
    "start": "Session running.",
    "prompt": "Working on your latest prompt.",
    "turn_end": "Turn finished; waiting for your next prompt.",
    "end": "Session ended.",
}


def _workdir(spec: ClientSpec, payload: dict[str, Any]) -> str:
    if spec.reply == "antigravity":
        paths = payload.get("workspacePaths") or []
        return str(paths[0]) if paths and isinstance(paths[0], str) else ""
    return str(payload.get("cwd") or "")


def _report(
    ledger: Ledger, config: BoardConfig, spec: ClientSpec, payload: dict, event: str
) -> tuple[str, str]:
    """Record the session's state; returns (item id, session id)."""
    session = str(payload.get(spec.session_key) or "")
    if not session:
        raise ValueError(f"{spec.label} hook payload has no {spec.session_key}")
    workdir = _workdir(spec, payload)
    place = os.path.basename(os.path.normpath(workdir)) if workdir else ""
    item_id = session_item_id(spec.harness, config.device, session)
    fields = {
        "title": f"{spec.label} session" + (f" in {place}" if place else ""),
        "harness": spec.harness,
        "device": config.device,
        "step": _STEPS[event].value,
        "summary": _SUMMARIES[event],
        "session": session,
        "workdir": workdir or None,
    }
    record(ledger, config, "report", {"item_id": item_id, "fields": fields})
    return item_id, session


def _directives_text(
    ledger: Ledger, config: BoardConfig, spec: ClientSpec, session: str, event: str
) -> str:
    """Select and reserve this session's directives in one ledger transaction.

    A directive addressed to a harness rather than one session (a peer review,
    or an item no hook owns) goes to the first session to reserve it. When
    the ledger stays busy, only directives owned by this very session are
    shown, with their delivery spooled; harness-wide ones wait for the lock,
    so two sessions never both receive one.
    """
    now, fresh = time.time(), event == "start"
    try:
        with locked(ledger, config, HOOK_LOCK_SECONDS) as state:
            pending = due(state, spec.harness, session, now, fresh_start=fresh)
            shown, text = fit(pending, CONTEXT_CAP)
            mark_delivered(state, shown, session, now)
    except LockBusy:
        state = preview(ledger, config)
        shown, text = fit(
            [
                directive
                for directive in due(
                    state, spec.harness, session, now, fresh_start=fresh
                )
                if (owner := owner_of(state, directive)) and owner.session == session
            ],
            CONTEXT_CAP,
        )
        if shown:
            ids = [d.directive_id for d in shown]
            payload = {"ids": ids, "session": session, "at": now}
            record(ledger, config, "delivered", payload, timeout=0)
    return text


def is_ack_command(payload: dict, pending: set[str]) -> bool:
    """True for a Bash call that only acknowledges this session's directives.

    The command must be exactly ``manifest board ack <id>... [--by <name>]``
    in canonical shell quoting (so no operator, substitution, redirect or
    second command can ride along), and every id must be pending for the
    session. Anything else stays refused while a stop is pending.
    """
    if payload.get("tool_name") != "Bash":
        return False
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if shlex.join(words) != command.strip() or words[:3] != [
        "manifest",
        "board",
        "ack",
    ]:
        return False
    ids = words[3:]
    if len(ids) >= 2 and ids[-2] == "--by":
        ids = ids[:-2]
    return bool(ids) and set(ids) <= pending


def _tool_reply(
    ledger: Ledger, config: BoardConfig, spec: ClientSpec, payload: dict
) -> dict | None:
    session = str(payload.get(spec.session_key) or "")
    state = preview(ledger, config)  # includes acks spooled while sync runs
    directive = stop_directive(state, spec.harness, session)
    if directive is None:
        return None
    pending = {d.directive_id for d in for_session(state, spec.harness, session)}
    if is_ack_command(payload, pending):
        return None
    return _deny(
        f"Stopped from the Todoist agent board ({directive.action.value}, "
        f"{directive.directive_id}). Do not continue the task. Tell the user, "
        f"then run: manifest board ack {shlex.quote(directive.directive_id)}"
    )


def _deny(reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def unchecked_tool_reply(
    client: str, ledger: Ledger, load_config: Callable[[], BoardConfig], why: str
) -> dict | None:
    """Fail closed for a tool call the hook could not check (``why``).

    The session is unknown, so any pending stop for the harness refuses it,
    and so does a ledger that can't be read. With nothing pending it is
    allowed, so a large payload alone never blocks work.
    """
    harness = CLIENTS[client].harness
    try:
        stopped = harness_stopped(preview(ledger, load_config()), harness)
    except Exception as error:  # any failure here must refuse, not allow
        return _deny(
            "The Todoist agent board hook could not read its state "
            f"({why}; {safe_reason(error)}), so it cannot rule out a pending "
            "/cancel or /pause. Tell the user; fix the board config or remove "
            "the hook to continue."
        )
    if not stopped:
        return None
    return _deny(
        f"A /cancel or /pause from the Todoist agent board is pending for a "
        f"{harness} session, and this tool call could not be checked ({why}). "
        "Do not continue the task. Tell the user, then run: manifest board inbox"
    )


def reply_for(spec: ClientSpec, native: str, event: str, context: str) -> dict | None:
    """The client's documented reply shape for this event."""
    if spec.reply == "antigravity":
        if not context:
            return None
        # Documented step shape: {"systemMessage": {"systemMessage": text}}
        return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
    if context and event in {"start", "prompt"}:
        return {
            "hookSpecificOutput": {
                "hookEventName": native,
                "additionalContext": context,
            }
        }
    if spec.reply == "codex" and event == "turn_end":
        return {}  # Codex requires JSON on stdout from a Stop hook
    return None


def handle(
    client: str, native: str, payload: dict, ledger: Ledger, config: BoardConfig
) -> dict | None:
    spec = CLIENTS[client]
    event = spec.events[native]
    if event == "tool":
        return _tool_reply(ledger, config, spec, payload)
    _item, session = _report(ledger, config, spec, payload, event)
    context = ""
    if event in {"start", "prompt"}:
        context = _directives_text(ledger, config, spec, session, event)
    return reply_for(spec, native, event, context)


def neutral_reply(client: str, native: str) -> dict | None:
    spec = CLIENTS.get(client)
    if spec is None or native not in spec.events:
        return None
    return reply_for(spec, native, spec.events[native], "")


def emit(reply: dict | None) -> None:
    if reply is not None:
        sys.stdout.write(json.dumps(reply))
        sys.stdout.flush()
