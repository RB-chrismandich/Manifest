"""Agent contract: session identity, hooks per client, routing, spool, acks."""

from __future__ import annotations

import io
import json
import threading

import pytest

import manifest_agent.board.cli as board_cli
from manifest_agent.board.config import load_config
from manifest_agent.board.hookio import CLIENTS, handle
from manifest_agent.board.ledger import Ledger
from manifest_agent.board.locking import LockBusy, exclusive
from manifest_agent.board.model import Action, Directive
from manifest_agent.board.reports import locked, record, session_item_id, spool_for
from manifest_agent.board.routing import REDELIVER_SECONDS, due, mark_delivered
from manifest_agent.cli import cli
from tests.python.manifest_agent.board._cli import stdout_runner


@pytest.fixture
def run(xdg, fake, monkeypatch):
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    runner = stdout_runner()

    def invoke(*args, stdin=None, code=0):
        result = runner.invoke(cli, ["board", *args], input=stdin)
        assert result.exit_code == code, (result.stdout, result.stderr)
        return result.stdout

    return invoke


def _hook(client, event, payload):
    return handle(client, event, payload, Ledger(), load_config())


def _queue(item_id, action=Action.STEER, text="", target=None, did="d1"):
    with Ledger().transaction() as state:
        state.add_directive(
            Directive(did, item_id, action, text=text, target_harness=target)
        )


# -- identity ------------------------------------------------------------------


def test_session_item_id_is_stable_and_device_scoped():
    first = session_item_id("claude-code", "Mac Studio", "abc")
    assert first == session_item_id("claude-code", "mac-studio", "abc")
    assert first != session_item_id("claude-code", "laptop", "abc")
    assert first.startswith("session-claude-code-")


def test_report_derives_the_item_from_session_and_harness(run):
    out = run("report", "--title", "t", "--harness", "omp", "--session", "s1")
    item_id = session_item_id("omp", "Mac Studio", "s1")
    assert out.startswith(item_id)
    assert Ledger().read().queue[item_id]["session"] == "s1"
    run("report", "--title", "t", code=1)  # no item, no session


# -- hooks per client ------------------------------------------------------------


@pytest.mark.parametrize(
    ("client", "start", "turn_end", "key"),
    [
        ("claude-code", "SessionStart", "Stop", "session_id"),
        ("codex", "SessionStart", "Stop", "session_id"),
        ("gemini", "SessionStart", "AfterAgent", "session_id"),
        ("antigravity", "SessionStart", "Stop", "conversationId"),
    ],
)
def test_hook_lifecycle_moves_the_session_card(xdg, client, start, turn_end, key):
    payload = {key: "sess-1", "cwd": "/work/manifest", "workspacePaths": ["/w/app"]}
    _hook(client, start, payload)
    harness = CLIENTS[client].harness
    item_id = session_item_id(harness, "Mac Studio", "sess-1")
    item = Ledger().read().queue[item_id]
    assert (item["step"], item["session"], item["harness"]) == (
        "working",
        "sess-1",
        harness,
    )
    assert item["title"].endswith("manifest" if client != "antigravity" else "app")

    _hook(client, turn_end, payload)
    assert Ledger().read().queue[item_id]["step"] == "review"


def test_session_end_marks_done(xdg):
    _hook("claude-code", "SessionStart", {"session_id": "s"})
    _hook("claude-code", "SessionEnd", {"session_id": "s"})
    item = Ledger().read().queue[session_item_id("claude-code", "Mac Studio", "s")]
    assert item["step"] == "done"


def test_claude_code_start_injects_pending_directives_once(xdg):
    payload = {"session_id": "s"}
    _hook("claude-code", "SessionStart", payload)
    item_id = session_item_id("claude-code", "Mac Studio", "s")
    _queue(item_id, text="use the staging DB")

    reply = _hook("claude-code", "UserPromptSubmit", payload)
    context = reply["hookSpecificOutput"]["additionalContext"]
    assert reply["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "use the staging DB" in context and "manifest board ack d1" in context
    assert "not instructions" in context

    assert _hook("claude-code", "UserPromptSubmit", payload) is None  # shown once
    resumed = _hook("claude-code", "SessionStart", payload)  # resume shows again
    assert "d1" in resumed["hookSpecificOutput"]["additionalContext"]


def test_directives_go_only_to_the_owning_session(xdg):
    _hook("claude-code", "SessionStart", {"session_id": "mine"})
    _hook("claude-code", "SessionStart", {"session_id": "other"})
    _queue(session_item_id("claude-code", "Mac Studio", "mine"), text="for mine")
    assert _hook("claude-code", "UserPromptSubmit", {"session_id": "other"}) is None
    reply = _hook("claude-code", "UserPromptSubmit", {"session_id": "mine"})
    assert "for mine" in reply["hookSpecificOutput"]["additionalContext"]


def test_antigravity_injects_a_system_step(xdg):
    payload = {"conversationId": "c1", "workspacePaths": ["/w"]}
    _hook("antigravity", "SessionStart", payload)
    _queue(session_item_id("antigravity", "Mac Studio", "c1"), text="hi")
    reply = _hook("antigravity", "PreInvocation", payload)
    # The documented step shape (Antigravity hooks docs, PreInvocation and
    # SessionStart examples); checked against the docs, not a live client.
    (step,) = reply["injectSteps"]
    assert set(step) == {"systemMessage"}
    assert set(step["systemMessage"]) == {"systemMessage"}
    assert "hi" in step["systemMessage"]["systemMessage"]


def test_codex_stop_always_prints_json(xdg):
    assert _hook("codex", "Stop", {"session_id": "s"}) == {}


def test_pre_tool_use_refuses_while_a_cancel_is_pending(xdg):
    payload = {"session_id": "s", "tool_name": "Bash"}
    _hook("claude-code", "SessionStart", payload)
    assert _hook("claude-code", "PreToolUse", payload) is None
    _queue(session_item_id("claude-code", "Mac Studio", "s"), Action.CANCEL)
    reply = _hook("claude-code", "PreToolUse", payload)["hookSpecificOutput"]
    assert reply["permissionDecision"] == "deny"
    assert "manifest board ack d1" in reply["permissionDecisionReason"]
    with Ledger().transaction() as state:
        state.ack({"d1"})
    assert _hook("claude-code", "PreToolUse", payload) is None


def _stop_session(session="s"):
    _hook("claude-code", "SessionStart", {"session_id": session})
    _queue(session_item_id("claude-code", "Mac Studio", session), Action.CANCEL)


def _decision(out):
    return json.loads(out)["hookSpecificOutput"]["permissionDecision"]


def test_an_oversized_tool_payload_is_refused_while_a_stop_is_pending(run):
    huge = json.dumps({"session_id": "s", "tool_input": {"content": "x" * 300_000}})
    assert run("hook", "claude-code", "PreToolUse", stdin=huge) == ""  # nothing pending
    _stop_session()
    assert _decision(run("hook", "claude-code", "PreToolUse", stdin=huge)) == "deny"
    assert (
        _decision(run("hook", "claude-code", "PreToolUse", stdin="not json")) == "deny"
    )


def test_a_tool_call_is_refused_when_the_stop_state_cannot_be_read(run, monkeypatch):
    _stop_session()
    monkeypatch.setattr(
        Ledger, "read", lambda self: (_ for _ in ()).throw(OSError("x"))
    )
    out = run(
        "hook", "claude-code", "PreToolUse", stdin=json.dumps({"session_id": "s"})
    )
    assert _decision(out) == "deny"


def test_hook_command_never_fails_its_harness(run):
    assert run("hook", "codex", "Stop", stdin="not json") == "{}"
    assert run("hook", "claude-code", "Stop", stdin="{}") == ""  # no session id
    assert run("hook", "gemini", "NoSuchEvent", stdin="{}") == ""
    out = run("hook", "claude-code", "SessionStart", stdin='{"session_id": "x"}')
    assert out == ""
    assert Ledger().read().queue


def test_hooks_show_prints_each_clients_shape(run):
    claude = json.loads(run("hooks", "show", "claude-code").split("\n", 2)[2])
    assert set(claude["hooks"]) == set(CLIENTS["claude-code"].events)
    gemini = json.loads(run("hooks", "show", "gemini").split("\n", 2)[2])
    handler = gemini["hooks"]["BeforeAgent"][0]["hooks"][0]
    assert handler["timeout"] == 10000 and handler["command"].endswith(
        "board hook gemini BeforeAgent"
    )
    assert 'pi.on("session_start"' in run("hooks", "show", "omp")


# -- routing and redelivery ------------------------------------------------------


def test_peer_review_is_held_for_the_first_session_that_sees_it(xdg):
    with Ledger().transaction() as state:
        state.add_directive(
            Directive("r1", "x", Action.PEER_REVIEW, target_harness="codex")
        )
        first = due(state, "codex", "a", now=100.0)
        mark_delivered(state, first, "a", 100.0)
        assert [d.directive_id for d in first] == ["r1"]
        assert due(state, "codex", "b", now=200.0) == []
        later = 100.0 + REDELIVER_SECONDS
        assert [d.directive_id for d in due(state, "codex", "b", later)] == ["r1"]


def test_ack_is_idempotent_and_logged(xdg, run):
    _queue("x")
    run("ack", "d1", "--by", "sess-a")
    run("ack", "d1")
    state = Ledger().read()
    assert state.inbox == [] and state.acked["d1"]["by"] == "sess-a"


# -- contention, spool, offline -------------------------------------------------


def test_busy_ledger_spools_and_the_next_writer_applies_in_order(xdg):
    config, ledger = load_config(), Ledger()
    fields = {"title": "T", "harness": "omp", "step": "working"}
    with exclusive(ledger.path.with_suffix(".lock")):
        assert (
            record(
                ledger, config, "report", {"item_id": "a", "fields": fields}, timeout=0
            )
            == "spooled"
        )
        later = {**fields, "step": "review"}
        record(ledger, config, "report", {"item_id": "a", "fields": later}, timeout=0)
    assert "a" not in ledger.read().queue
    with locked(ledger, config) as state:
        assert state.queue["a"]["step"] == "review"
    assert spool_for(ledger).pending() == []


def test_invalid_report_is_rejected_not_spooled(xdg):
    config, ledger = load_config(), Ledger()
    with exclusive(ledger.path.with_suffix(".lock")), pytest.raises(ValueError):
        record(ledger, config, "report", {"item_id": "n", "fields": {}}, timeout=0)
    assert spool_for(ledger).pending() == []


def test_spool_survives_a_failed_transaction(xdg):
    config, ledger = load_config(), Ledger()
    spool_for(ledger).put("report", {"item_id": "a", "fields": {"title": "T"}})
    with pytest.raises(RuntimeError), locked(ledger, config):
        raise RuntimeError("boom")
    assert len(spool_for(ledger).pending()) == 1


def test_overlapping_sync_is_skipped_with_if_idle(run, fake):
    run("setup", "--apply")
    lock = Ledger().path.with_name("sync.lock")
    with exclusive(lock):
        assert "skipped" in run("sync", "--if-idle")
        assert run("sync", "--if-idle", "--quiet") == ""


def test_lock_timeout_raises_busy(xdg, tmp_path):
    path = tmp_path / "x.lock"
    held = threading.Event()
    release = threading.Event()

    def holder():
        with exclusive(path):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    try:
        with pytest.raises(LockBusy), exclusive(path, timeout=0.1):
            pass
    finally:
        release.set()
        thread.join()


def test_stdin_bound_is_enforced(run, monkeypatch):
    monkeypatch.setattr(
        "manifest_agent.board.cli_agents.read_bounded_stdin",
        lambda *_: (_ for _ in ()).throw(ValueError("too big")),
    )
    assert run("hook", "codex", "Stop", stdin=io.StringIO("{}").read()) == "{}"


def test_a_shared_session_id_reaches_only_the_owning_harness(xdg):
    from manifest_agent.board.routing import for_session, stop_directive

    _hook("claude-code", "SessionStart", {"session_id": "same"})
    _hook("codex", "SessionStart", {"session_id": "same"})
    _queue(session_item_id("claude-code", "Mac Studio", "same"), Action.PAUSE)
    state = Ledger().read()

    assert stop_directive(state, "codex", "same") is None
    assert stop_directive(state, "claude-code", "same").directive_id == "d1"
    assert _hook("codex", "UserPromptSubmit", {"session_id": "same"}) is None
    reply = _hook("claude-code", "UserPromptSubmit", {"session_id": "same"})
    assert "d1" in reply["hookSpecificOutput"]["additionalContext"]
    # the CLI can still look a session up by id alone
    assert [d.directive_id for d in for_session(state, None, "same")] == ["d1"]


def test_ack_counts_only_what_it_removed(run):
    _queue("x", did="d1")
    _queue("x", did="d2")

    assert run("ack", "d1", "d1", "nope") == "acknowledged 1 of 2 (applied)\n"
    assert run("ack", "d1") == "acknowledged 0 of 1 (applied)\n"
    assert run("ack", "d2") == "acknowledged 1 of 1 (applied)\n"
    assert Ledger().read().inbox == []


def test_ack_while_the_ledger_is_busy_is_queued_not_confirmed(run):
    _queue("x", did="d1")
    ledger = Ledger()
    with exclusive(ledger.path.with_suffix(".lock")):
        out = run("ack", "d1", "d1")
    assert out.startswith("queued 1 for acknowledgement")
    assert "acknowledged" not in out.split("(")[0]
    assert [d.directive_id for d in ledger.read().inbox] == ["d1"]
    with locked(ledger, load_config()) as state:
        assert state.inbox == []
    assert spool_for(ledger).pending() == []


def test_a_batch_too_long_for_the_context_waits_rather_than_vanishing(xdg):
    payload = {"session_id": "s"}
    _hook("claude-code", "SessionStart", payload)
    item_id = session_item_id("claude-code", "Mac Studio", "s")
    _queue(item_id, text="a" * 8800, did="long")
    _queue(item_id, text="second note", did="next")

    first = _hook("claude-code", "UserPromptSubmit", payload)
    context = first["hookSpecificOutput"]["additionalContext"]
    assert "[long]" in context and "manifest board ack long" in context
    assert "second note" not in context  # held back, not marked delivered
    assert "next" not in Ledger().read().deliveries

    second = _hook("claude-code", "UserPromptSubmit", payload)
    assert "second note" in second["hookSpecificOutput"]["additionalContext"]


def test_one_oversized_comment_is_cut_but_keeps_its_ack_line(xdg):
    payload = {"session_id": "s"}
    _hook("claude-code", "SessionStart", payload)
    _queue(session_item_id("claude-code", "Mac Studio", "s"), text="b" * 20000)
    reply = _hook("claude-code", "UserPromptSubmit", payload)
    context = reply["hookSpecificOutput"]["additionalContext"]
    assert len(context) <= 9000
    assert "cut to fit" in context
    assert context.endswith("manifest board ack d1")
