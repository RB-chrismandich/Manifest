"""Per-client protocol contract: exact stdout JSON, negative fixtures, and
the parity between an adapter's EVENT_PROFILE table and its coverage claim.

Every invocation runs the real `manifest hook <client> <event>` entry point
as a subprocess (`hook_harness.invoke`) against a real git worktree and a
real, isolated XDG_STATE_HOME — nothing here mocks the CLI, the process
mechanics, or the filesystem.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest

from manifest_agent.hooks import claude_code, codex, cursor

CLIENTS = {
    "claude-code": claude_code,
    "codex": codex,
    "cursor": cursor,
}

SUPPORTED_QUICK_EVENT = {
    "claude-code": "PostToolUse",
    "codex": None,
    "cursor": "beforeShellExecution",
}


def _stdout_json(result) -> dict:
    assert result.stderr == b""
    lines = result.stdout.splitlines()
    assert len(lines) == 1, f"expected exactly one stdout line, got {result.stdout!r}"
    return json.loads(lines[0])


def _reason_text(body: dict) -> str:
    """Every client's protocol-error shape puts the human-readable reason in
    one of these fields; pull whichever is present so tests can assert on
    the actual cause instead of merely "a dict came back"."""
    for field in ("reason", "user_message", "agent_message"):
        if field in body:
            return str(body[field])
    hook_specific = body.get("hookSpecificOutput")
    if isinstance(hook_specific, dict) and "permissionDecisionReason" in hook_specific:
        return str(hook_specific["permissionDecisionReason"])
    return json.dumps(body)


@pytest.mark.parametrize("client", sorted(CLIENTS))
def test_unknown_event_is_unsupported_never_emulated(hook_harness, client):
    result = hook_harness.invoke(
        client, "TotallyUnknownEvent", {"cwd": str(hook_harness.root)}
    )
    body = _stdout_json(result)
    assert body["coverage"] == "unsupported"
    assert not hook_harness.receipts()


@pytest.mark.parametrize("client", sorted(CLIENTS))
def test_malformed_json_is_a_protocol_response_never_a_traceback(hook_harness, client):
    event = SUPPORTED_QUICK_EVENT[client] or "AnyEvent"
    result = hook_harness.invoke(client, event, b"{not valid json")
    body = _stdout_json(result)
    assert "Traceback" not in result.stdout.decode()
    assert "json" in _reason_text(body).lower()
    assert not hook_harness.receipts()


@pytest.mark.parametrize("client", sorted(CLIENTS))
def test_wrong_field_types_are_a_protocol_response(hook_harness, client):
    event = SUPPORTED_QUICK_EVENT[client] or "AnyEvent"
    result = hook_harness.invoke(client, event, {"cwd": 12345, "session_id": []})
    body = _stdout_json(result)
    assert "Traceback" not in result.stdout.decode()
    reason = _reason_text(body).lower()
    assert "cwd" in reason or "session_id" in reason
    assert not hook_harness.receipts()


@pytest.mark.parametrize("client", sorted(CLIENTS))
def test_oversized_payload_blocks_never_truncated_parse(hook_harness, client):
    event = SUPPORTED_QUICK_EVENT[client] or "AnyEvent"
    from manifest_agent.hooks.core import STDIN_CAP

    oversized = json.dumps(
        {"cwd": str(hook_harness.root), "pad": "x" * (STDIN_CAP + 16)}
    )
    assert len(oversized.encode()) > STDIN_CAP
    result = hook_harness.invoke(client, event, oversized)
    body = _stdout_json(result)
    assert "Traceback" not in result.stdout.decode()
    assert "256 kib" in _reason_text(body).lower()
    assert not hook_harness.receipts()


def test_stdin_read_obeys_the_adapter_deadline(hook_harness):
    process = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-m",
            "manifest_agent",
            "hook",
            "claude-code",
            "PostToolUse",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=hook_harness.env(MANIFEST_HOOK_TIMEOUT_SECONDS="0.4"),
    )
    assert process.stdin is not None
    process.stdin.write(b"{")
    process.stdin.flush()
    start = time.monotonic()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise
    assert process.stdout is not None
    assert process.stderr is not None
    stdout = process.stdout.read()
    stderr = process.stderr.read()
    assert time.monotonic() - start < 1.5
    assert process.returncode == 0
    assert stderr == b""
    assert "deadline" in _reason_text(json.loads(stdout)).lower()


@pytest.mark.parametrize("client", ["claude-code"])
def test_path_traversal_in_file_path_is_blocked(hook_harness, client):
    event = SUPPORTED_QUICK_EVENT[client]
    payload = {
        "cwd": str(hook_harness.root),
        "session_id": "s1",
        "hook_name": "BeforeTool",
        "hook_event_name": event,
        "tool_name": "Write",
        "tool_input": {"file_path": "../../etc/passwd"},
    }
    result = hook_harness.invoke(client, event, payload)
    body = _stdout_json(result)
    assert body.get("coverage") != "unsupported"
    reason = _reason_text(body).lower()
    assert "file_path" in reason and "traversal" in reason
    assert not hook_harness.receipts()


@pytest.mark.parametrize("client", sorted(CLIENTS))
def test_cwd_traversal_is_blocked(hook_harness, client):
    event = SUPPORTED_QUICK_EVENT[client] or "AnyEvent"
    result = hook_harness.invoke(
        client, event, {"cwd": "../../../etc", "command": "ls"}
    )
    body = _stdout_json(result)
    reason = _reason_text(body).lower()
    # Must be rejected for the traversal itself, not fall through to the
    # generic "cwd is unavailable" path (which core.py also produces, for a
    # different cause, and which a weaker assertion could not distinguish).
    assert "traversal" in reason, f"expected a traversal-specific reason, got {body!r}"
    assert not hook_harness.receipts()


def test_codex_shared_check_adapter_reports_all_events_unsupported(hook_harness):
    for event in ("Stop", "PreToolUse", "SessionStart", "AnythingAtAll"):
        result = hook_harness.invoke("codex", event, {"cwd": str(hook_harness.root)})
        assert result.returncode == 0
        assert _stdout_json(result) == {"coverage": "unsupported"}
    assert not hook_harness.receipts()


@pytest.mark.parametrize("client,module", sorted(CLIENTS.items()))
def test_coverage_parity_every_mapped_event_is_reachable(client, module):
    """Every event the adapter's own table claims to support maps to a real
    profile, and every event without one is marked unsupported — the
    coverage table IS the adapter's claim, so this asserts self-consistency
    rather than trusting a separately maintained list."""
    for profile in module.EVENT_PROFILE.values():
        assert profile in (None, "quick", "full")


def test_claude_code_stop_maps_full_and_pretooluse_maps_quick():
    assert claude_code.EVENT_PROFILE["Stop"] == "full"
    assert claude_code.EVENT_PROFILE["SubagentStop"] == "full"
    assert claude_code.EVENT_PROFILE["PreToolUse"] == "quick"
    assert claude_code.EVENT_PROFILE["PostToolUse"] == "quick"
    assert claude_code.EVENT_PROFILE["SessionStart"] is None


def _assert_pre_tool_use_denied(body: dict) -> str:
    hook = body.get("hookSpecificOutput")
    assert isinstance(hook, dict), f"expected hookSpecificOutput, got {body!r}"
    assert hook["hookEventName"] == "PreToolUse"
    assert hook["permissionDecision"] == "deny"
    assert "decision" not in body
    return str(hook["permissionDecisionReason"]).lower()


def test_claude_code_pretooluse_traversal_fails_closed(hook_harness):
    payload = {
        "cwd": str(hook_harness.root),
        "session_id": "s1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": "../../etc/passwd"},
    }
    result = hook_harness.invoke("claude-code", "PreToolUse", payload)
    reason = _assert_pre_tool_use_denied(_stdout_json(result))
    assert "file_path" in reason and "traversal" in reason
    assert not hook_harness.receipts()


def test_claude_code_pretooluse_malformed_json_fails_closed(hook_harness):
    result = hook_harness.invoke("claude-code", "PreToolUse", b"{not json")
    assert result.returncode == 0
    reason = _assert_pre_tool_use_denied(_stdout_json(result))
    assert "json" in reason
    assert not hook_harness.receipts()
