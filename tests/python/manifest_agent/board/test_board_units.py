"""Directive parsing, ledger persistence, and config."""

from __future__ import annotations

import stat

import pytest

from manifest_agent.board import directives, remote
from manifest_agent.board.config import load_config
from manifest_agent.board.ledger import Ledger, LedgerState, Written
from manifest_agent.board.model import Action, Step, WorkItem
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
    with ledger.transaction() as state:
        state.queue["a"] = {"title": "Title", "step": "planning"}
        state.written["a"] = Written("t1", "omp", "s-1")
        state.add_directive(directives.from_completion("a", deleted=False, now=1.0))

    reread = ledger.read()
    assert reread.queue["a"] == {"title": "Title", "step": "planning"}
    assert reread.live("a") == Written("t1", "omp", "s-1")
    assert reread.ack({"complete:a"}) == 1
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600
    assert set(reread.to_dict()) == {
        "version",
        "queue",
        "inbox",
        "deliveries",
        "acked",
        "written",
        "spool_applied",
    }


def test_a_version_1_ledger_is_carried_over():
    item = WorkItem("a", "Title", "dev", "mac", "omp", Step.PLANNING, session="s-1")
    closed = WorkItem("b", "Old", "dev", "mac", "omp", Step.DONE)
    v1 = {
        "version": 1,
        "items": {"a": item.to_dict(), "b": closed.to_dict()},
        "cards": {
            "a": {"task_id": "t1", "completed": False, "seen_comment_ids": ["c1"]},
            "b": {"task_id": "t2", "completed": True},
        },
        "inbox": [
            directives.from_completion("a", deleted=False, now=1.0).to_dict(),
        ],
        "handoffs": {"gtd-9": {"task_id": "9"}},
        "scanned": {"9": 1.0},
        "receipts": ["x"],
    }

    state = LedgerState.from_dict(v1)

    assert state.queue == {"a": item.to_dict()}  # b's card is closed for good
    assert state.live("a") == Written("t1", "omp", "s-1")
    assert state.written["b"].retired is True
    assert [d.directive_id for d in state.inbox] == ["complete:a"]
    assert state.known("comment:c1")  # pulled before; not replayed
    assert state.to_dict()["version"] == 2


def test_retired_items_are_capped_and_acks_follow_their_cards():
    state = LedgerState()
    for index in range(510):
        state.written[f"i{index}"] = Written(f"t{index}")
        state.retire(f"i{index}", at=float(index))
    state.acked = {
        "comment:1": {"task": "live", "at": 0.0},
        "comment:2": {"task": "gone", "at": 0.0},
        "comment:3": {"task": None, "at": 100.0},
        "comment:4": {"task": None, "at": 0.0},
    }

    state.forget_acks({"live"}, now=24 * 3600 + 50.0)

    assert len(state.written) == 500
    assert "i0" not in state.written and "i509" in state.written
    assert set(state.acked) == {"comment:1", "comment:3"}


def test_footer_round_trip_and_summary_with_a_rule():
    item = WorkItem(
        "a",
        "Title",
        "dev",
        "mac",
        "omp",
        Step.REVIEW,
        summary="Notes\n\n---\nmore notes",
        source="gtd",
        source_ref="42",
        url="https://example.test/x",
        session="s-1",
    )
    seen = remote.Seen(Step.REVIEW, 3, 1700.0)
    description = remote.describe(item, seen)
    fields = remote._footer(description)

    assert remote._summary(description) == "Notes\n\n---\nmore notes"
    assert fields["item"] == "a" and fields["step"] == "review"
    assert fields["source"] == "gtd 42" and fields["session"] == "s-1"
    assert remote.Seen.parse(fields["seen"]) == seen
    moved = remote.with_seen(description, remote.Seen(Step.DONE, 4, 1800.0))
    assert remote.Seen.parse(remote._footer(moved)["seen"]).count == 4
    assert remote._summary(moved) == "Notes\n\n---\nmore notes"
    assert moved.endswith("manifest-item: a")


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
