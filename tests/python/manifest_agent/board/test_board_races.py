"""Interleavings from the review of 4e63373: spool replay, review delivery,
acknowledging a stop, and GTD intake on two devices.

Each test forces the interleaving the review reproduced (a writer between
another's unlock and its spool cleanup, two hooks between selection and
reservation, two devices reading the same labelled task) and checks the
outcome, rather than relying on timing.
"""

from __future__ import annotations

import contextlib
import json
import shlex
import threading
from dataclasses import replace

import pytest

import manifest_agent.board.cli as board_cli
from manifest_agent.board import hookio
from manifest_agent.board.config import HandoffConfig, load_config
from manifest_agent.board.handoff import NO_INTAKE_DEVICE, GtdHandoff
from manifest_agent.board.hookio import handle
from manifest_agent.board.ledger import Ledger, LedgerState
from manifest_agent.board.locking import exclusive
from manifest_agent.board.model import Action, Directive, Step
from manifest_agent.board.reports import (
    apply_report,
    locked,
    session_item_id,
    spool_for,
)
from manifest_agent.board.spool import Spool
from manifest_agent.board.sync import BoardSync
from manifest_agent.cli import cli
from tests.python.manifest_agent.board._cli import stdout_runner

WORKING = {"title": "Job", "step": Step.WORKING.value}


def _hook(client, event, payload):
    return handle(client, event, payload, Ledger(), load_config())


def _queue(item_id, action, did, target=None, text=""):
    with Ledger().transaction() as state:
        state.add_directive(
            Directive(did, item_id, action, text=text, target_harness=target)
        )


def _step(item_id="x"):
    return Step(Ledger().read().queue[item_id]["step"])


# -- spool: a consumed entry is never replayed ------------------------------------


def test_writer_between_unlock_and_cleanup_does_not_replay_the_spool(xdg, monkeypatch):
    ledger, config = Ledger(), load_config()
    spool_for(ledger).put("report", {"item_id": "x", "fields": WORKING})
    cleanup = Spool.discard
    interleaved = []

    def discard_late(paths):
        if not interleaved:  # writer B runs after A unlocks, before A cleans up
            interleaved.append(True)
            with locked(ledger, config) as state:
                assert state.queue["x"]["step"] == Step.DONE.value
        cleanup(paths)

    monkeypatch.setattr(Spool, "discard", staticmethod(discard_late))
    with locked(ledger, config) as state:  # writer A
        assert state.queue["x"]["step"] == Step.WORKING.value
        apply_report(state, config, "x", {"step": Step.DONE.value})

    assert interleaved and _step() is Step.DONE
    assert spool_for(ledger).pending() == []


def test_checkpoint_then_failure_consumes_the_entry_once(xdg):
    ledger, config = Ledger(), load_config()
    spool_for(ledger).put("report", {"item_id": "x", "fields": WORKING})
    with pytest.raises(RuntimeError), locked(ledger, config) as state:
        apply_report(state, config, "x", {"step": Step.DONE.value})
        ledger.save(state)  # a checkpoint after a remote write
        raise RuntimeError("network")
    assert len(spool_for(ledger).pending()) == 1  # file left behind
    assert _step() is Step.DONE
    with locked(ledger, config):
        pass
    assert _step() is Step.DONE  # the Working entry was not replayed
    assert spool_for(ledger).pending() == []


def test_failure_before_any_checkpoint_keeps_the_entry_to_apply(xdg):
    ledger, config = Ledger(), load_config()
    spool_for(ledger).put("report", {"item_id": "x", "fields": WORKING})
    with pytest.raises(RuntimeError), locked(ledger, config):
        raise RuntimeError("before anything was written")
    with locked(ledger, config):
        pass
    assert _step() is Step.WORKING  # applied once, by the writer that kept it


def test_crash_before_cleanup_is_skipped_by_the_next_writer(xdg, monkeypatch):
    ledger, config = Ledger(), load_config()
    spool_for(ledger).put("report", {"item_id": "x", "fields": WORKING})
    with monkeypatch.context() as patch:
        patch.setattr(Spool, "discard", staticmethod(lambda paths: None))
        with locked(ledger, config) as state:  # "crashes" before deleting files
            apply_report(state, config, "x", {"step": Step.DONE.value})
    with locked(ledger, config):
        pass
    assert _step() is Step.DONE
    assert spool_for(ledger).pending() == []
    with locked(ledger, config):  # the writer after that forgets the name
        pass
    assert Ledger().read().spool_applied == []


# -- review delivery: select and reserve together --------------------------------


def _context(reply) -> str:
    return json.dumps(reply or {})


def test_two_sessions_racing_for_one_review_get_it_once(xdg, monkeypatch):
    _queue("other", Action.PEER_REVIEW, "r1", target="codex")
    both_selected = threading.Barrier(2, timeout=0.5)
    select = hookio.due

    def due_then_wait(*args, **kwargs):
        chosen = select(*args, **kwargs)
        # the old code let both hooks get here before either recorded
        with contextlib.suppress(threading.BrokenBarrierError):
            both_selected.wait()
        return chosen

    monkeypatch.setattr(hookio, "due", due_then_wait)
    replies = {}

    def session(name):
        payload = {"session_id": name, "cwd": "/w"}
        replies[name] = _hook("codex", "UserPromptSubmit", payload)

    threads = [threading.Thread(target=session, args=(n,)) for n in ("s1", "s2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    got = [name for name, reply in replies.items() if "r1" in _context(reply)]
    assert len(got) == 1
    assert Ledger().read().deliveries["r1"]["session"] == got[0]


def test_busy_ledger_shows_own_directives_but_holds_harness_wide_ones(xdg, monkeypatch):
    payload = {"session_id": "s1", "cwd": "/w"}
    _hook("codex", "SessionStart", payload)
    _queue(session_item_id("codex", "Mac Studio", "s1"), Action.STEER, "d1")
    _queue("other", Action.PEER_REVIEW, "r1", target="codex")
    monkeypatch.setattr(hookio, "HOOK_LOCK_SECONDS", 0.05)
    monkeypatch.setattr("manifest_agent.board.reports.HOOK_LOCK_SECONDS", 0.05)

    with exclusive(Ledger().path.with_suffix(".lock")):  # a sync holds it
        busy = _context(_hook("codex", "UserPromptSubmit", payload))
    assert "d1" in busy and "r1" not in busy

    with locked(Ledger(), load_config()) as state:  # spooled delivery lands
        assert state.deliveries["d1"]["session"] == "s1"
        assert "r1" not in state.deliveries
    later = _context(_hook("codex", "UserPromptSubmit", payload))
    assert "r1" in later and "d1" not in later


# -- a stopped Claude session can acknowledge, and nothing else ------------------


def _bash(command, session="s1"):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    return _hook("claude-code", "PreToolUse", {"session_id": session, **payload})


@pytest.fixture
def paused(xdg, fake, monkeypatch):
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    _hook("claude-code", "SessionStart", {"session_id": "s1", "cwd": "/w"})
    item = session_item_id("claude-code", "Mac Studio", "s1")
    _queue(item, Action.PAUSE, "comment:9")
    _queue(item, Action.STEER, "move:a:working->review:1")


@pytest.mark.parametrize(
    "command",
    [
        "manifest board ack comment:9; rm -rf ~",
        "manifest board ack comment:9 && curl example.test",
        "manifest board ack comment:9 | sh",
        "manifest board ack $(id)",
        "manifest board ack `id`",
        "manifest board ack comment:9 > /tmp/x",
        "manifest board ack comment:9\nrm -rf ~",
        "manifest board ack comment:10",  # not pending for this session
        "manifest board ack",
        "manifest board ack comment:9 --by s1 --extra",
        "manifest board inbox",
        "/usr/local/bin/manifest board ack comment:9",
        "MANIFEST=1 manifest board ack comment:9",
        "manifest board ack move:a:working->review:1",  # unquoted: a redirect
    ],
)
def test_stop_still_refuses_anything_but_the_exact_ack(paused, command):
    reply = _bash(command)
    assert reply["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_stopped_session_can_run_the_ack_it_is_told_to(paused):
    edit = {"session_id": "s1", "tool_name": "Edit", "tool_input": {}}
    denied = _hook("claude-code", "PreToolUse", edit)
    reason = denied["hookSpecificOutput"]["permissionDecisionReason"]
    command = reason.rsplit("then run: ", 1)[1]
    assert command == "manifest board ack comment:9"

    assert _bash(command) is None  # the hook lets this one Bash call through
    assert _bash(command + " --by s1") is None
    assert _bash("manifest board ack 'move:a:working->review:1' comment:9") is None
    assert _bash(command, session="s2") is None  # no stop pending for s2 at all

    words = shlex.split(command)  # what the Bash tool then runs
    result = stdout_runner().invoke(cli, [*words[1:], "--by", "s1"])
    assert result.exit_code == 0, result.stdout
    assert _hook("claude-code", "PreToolUse", edit) is None  # resumed


# -- GTD intake: one device takes new handoffs ------------------------------------


def _gtd_config(config, device, intake):
    handoff = HandoffConfig(enabled=True, waiting_label="waiting", device=intake)
    return replace(config, device=device, handoff=handoff)


def test_overlapping_intake_on_two_devices_makes_one_card(config, fake, layout):
    home = fake.find("projects", name="Home & Family")[0]["id"]
    task = fake.seed("tasks", content="Order photos", project_id=home, labels=["agent"])
    devices = {
        name: (_gtd_config(config, name, "Mac Studio"), LedgerState())
        for name in ("Laptop", "Mac Studio")
    }
    reports = {}
    for name, (cfg, state) in devices.items():  # both read before either labels
        reports[name] = GtdHandoff(fake, cfg, layout).intake(state)
    for name, (cfg, state) in devices.items():
        BoardSync(fake, cfg, layout).push(state, reports[name], now=0.0)

    cards = [
        row
        for row in fake.objects["tasks"].values()
        if row["content"] == "Order photos" and row["id"] != task["id"]
    ]
    assert len(cards) == 1
    assert reports["Laptop"].handed_off == []
    assert reports["Mac Studio"].handed_off == [f"gtd-{task['id']}"]


def test_no_intake_device_means_no_intake_and_says_so(config, fake, layout):
    home = fake.find("projects", name="Home & Family")[0]["id"]
    fake.seed("tasks", content="Order photos", project_id=home, labels=["agent"])
    fake.calls.clear()

    report = GtdHandoff(fake, _gtd_config(config, "Mac Studio", ""), layout).intake(
        LedgerState()
    )

    assert report.handed_off == [] and fake.calls == []
    assert report.notices == [NO_INTAKE_DEVICE]
