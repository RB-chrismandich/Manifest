"""Directive parsing, ledger persistence, config, and delegate import."""

from __future__ import annotations

import json
import stat

import pytest

from manifest_agent.board import directives
from manifest_agent.board.config import load_config
from manifest_agent.board.ledger import CardLink, Ledger
from manifest_agent.board.model import Action, Step, WorkItem
from manifest_agent.board.sources import delegate_items, import_delegate_jobs
from manifest_agent.board.todoist import TodoistError, resolve_token


@pytest.mark.parametrize(
    ("content", "action", "text"),
    [
        ("/cancel", Action.CANCEL, ""),
        ("STOP now", Action.CANCEL, "now"),
        ("/archive", Action.ARCHIVE, ""),
        ("/move-on", Action.MOVE_ON, ""),
        ("lgtm ship it", Action.MOVE_ON, "ship it"),
        ("/retry with smaller diff", Action.RETRY, "with smaller diff"),
        ("/pause", Action.PAUSE, ""),
        ("please cancel the old branch", Action.STEER, "please cancel the old branch"),
    ],
)
def test_comment_commands(content, action, text):
    parsed = directives.from_comment("x", {"id": "9", "content": content}, now=1.0)

    assert (parsed.action, parsed.text) == (action, text)
    assert parsed.directive_id == "comment:9"


def test_review_command_targets_a_harness():
    parsed = directives.from_comment("x", {"id": "1", "content": "/review Gemini CLI"})

    assert parsed.action is Action.PEER_REVIEW
    assert parsed.target_harness == "gemini"
    assert parsed.text == "CLI"


@pytest.mark.parametrize(
    ("before", "after", "action"),
    [
        (Step.WORKING, Step.DONE, Action.MOVE_ON),
        (Step.WORKING, Step.BLOCKED, Action.PAUSE),
        (Step.REVIEW, Step.WORKING, Action.RETRY),
        (Step.QUEUED, Step.WORKING, Action.MOVE),
    ],
)
def test_moves(before, after, action):
    assert directives.from_move("x", before, after, now=5.0).action is action


def test_ledger_round_trip_is_private(xdg):
    ledger = Ledger()
    item = WorkItem("a", "Title", "dev", "mac", "omp", Step.PLANNING)
    with ledger.transaction() as state:
        state.items["a"] = item
        state.cards["a"] = CardLink("t1", "p1", "planning", "planning")
        state.add_directive(directives.from_completion("a", deleted=False, now=1.0))

    reread = ledger.read()
    assert reread.items["a"] == item
    assert reread.cards["a"].task_id == "t1"
    assert reread.handoffs == {}
    assert reread.ack({"complete:a"}) == 1
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600


def test_user_override_and_validation(xdg, tmp_path):
    override = tmp_path / "board.yml"
    override.write_text("root_project: Bots\ndefault_workstream: nope\n", "utf-8")

    with pytest.raises(ValueError, match="unknown workstream"):
        load_config(override)
    override.write_text("root_project: Bots\ncolumns: {done: Shipped}\n", "utf-8")
    config = load_config(override)
    assert config.root_project == "Bots"
    assert config.columns[Step.DONE] == "Shipped"
    assert config.columns[Step.QUEUED] == "Up next"


def _job(root, workspace, job_id, prompt="Refactor the parser", **record):
    job_dir = root / workspace / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "record.json").write_text(
        json.dumps({"job_id": job_id, "backend": "codex", **record}), "utf-8"
    )
    (job_dir / "prompt.txt").write_text(f"# {prompt}\nmore\n", "utf-8")


def test_delegate_jobs_map_to_columns(config, xdg):
    root = xdg / "delegations"
    _job(root, "manifest-0123456789abcdef", "a" * 32, state="running", kind="task")
    _job(root, "manifest-0123456789abcdef", "b" * 32, state="completed", kind="review")
    _job(root, "manifest-0123456789abcdef", "c" * 32, state="failed", kind="gate")

    items = {item.source_ref: item for item in delegate_items(config)}

    assert set(items) == {"a" * 32, "b" * 32}
    running = items["a" * 32]
    assert running.step is Step.WORKING
    assert running.title == "manifest: Refactor the parser"
    assert (running.harness, running.device) == ("codex", "Mac Studio")
    assert items["b" * 32].step is Step.DONE


def test_archived_delegate_job_is_not_resurrected(config, xdg):
    from manifest_agent.board.ledger import LedgerState

    _job(xdg / "delegations", "w-0123456789abcdef", "d" * 32, state="running")
    state = LedgerState()
    assert import_delegate_jobs(state, config) == ["delegate-dddddddddddd"]
    state.cards["delegate-dddddddddddd"] = CardLink("t", "p", "working", "working")
    state.cards["delegate-dddddddddddd"].completed = True
    del state.items["delegate-dddddddddddd"]

    assert import_delegate_jobs(state, config) == []


def test_token_file_must_be_private(xdg, monkeypatch):
    token = xdg / "config" / "manifest" / "todoist.token"
    token.write_text("secret\n", "utf-8")
    token.chmod(0o644)

    with pytest.raises(TodoistError, match="chmod 600") as caught:
        resolve_token()
    assert "secret" not in str(caught.value)
    token.chmod(0o600)
    assert resolve_token() == "secret"
    monkeypatch.setenv("TODOIST_API_TOKEN", "from-env")
    assert resolve_token() == "from-env"
