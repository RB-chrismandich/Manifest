"""Sync recovers from deleted cards and from failures halfway through."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

import manifest_agent.board.cli as board_cli
from manifest_agent.board.config import load_config
from manifest_agent.board.ledger import Ledger, LedgerState
from manifest_agent.board.model import Step
from manifest_agent.board.structure import load_layout
from manifest_agent.board.sync import BoardSync
from manifest_agent.board.todoist import TodoistError
from manifest_agent.cli import cli


@pytest.fixture
def board(xdg, fake, monkeypatch):
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    runner = CliRunner()

    def invoke(*args, ok=True):
        result = runner.invoke(cli, ["board", *args])
        if ok:
            assert result.exit_code == 0, result.output
        return result

    invoke("setup", "--apply")
    return invoke


def _report(board, item, title, step="working"):
    board(
        "report",
        "--item",
        item,
        "--title",
        title,
        "--workstream",
        "dev",
        "--harness",
        "codex",
        "--step",
        step,
    )


def _sync(board):
    return json.loads(
        board(
            "sync",
            "--json",
        ).output
    )


@pytest.fixture
def layout_of():
    return lambda fake: load_layout(fake, load_config())


@pytest.fixture
def fail_on(fake, monkeypatch):
    """Make the nth call of a fake method fail, before or after it takes effect.

    With ``kind``, only calls whose first argument is that kind are counted.
    The returned function puts the real method back.
    """

    def install(method, nth, *, after=False, kind=None):
        real = getattr(fake, method)
        count = {"n": 0}

        def flaky(*args, **kwargs):
            if kind is not None and args[0] != kind:
                return real(*args, **kwargs)
            count["n"] += 1
            if count["n"] != nth:
                return real(*args, **kwargs)
            if after:
                real(*args, **kwargs)
            raise TodoistError("HTTP 503 from Todoist")

        monkeypatch.setattr(fake, method, flaky)
        return lambda: monkeypatch.setattr(fake, method, real)

    return install


def test_deleted_card_with_pending_changes_does_not_block_other_feedback(board, fake):
    _report(board, "a", "Card A")
    _report(board, "b", "Card B")
    _sync(board)
    cards = Ledger().read().written
    del fake.objects["tasks"][cards["a"].task_id]
    _report(board, "a", "Card A", step="review")
    fake.human_comment(cards["b"].task_id, "Use the staging creds")

    sync = _sync(board)

    found = [(d["item_id"], d["action"], d["origin"]) for d in sync["directives"]]
    assert found == [("a", "archive", "delete"), ("b", "steer", "comment")]
    assert Ledger().read().written["a"].retired is True
    assert "a" not in Ledger().read().queue  # the late report is not replayed
    assert _sync(board)["directives"] == []


def test_failure_after_a_create_never_duplicates_the_card(board, fake, fail_on):
    _report(board, "a", "Card A")
    _report(board, "b", "Card B")
    restore = fail_on("create_object", 2, kind="tasks")

    assert board("sync", ok=False).exit_code != 0
    assert set(Ledger().read().written) == {"a"}  # A's create was kept
    restore()
    _sync(board)

    assert len(fake.find("tasks", content="Card A")) == 1
    assert len(fake.find("tasks", content="Card B")) == 1


def test_a_create_whose_reply_was_lost_is_adopted_not_duplicated(board, fake, fail_on):
    _report(board, "a", "Card A")
    restore = fail_on("create_object", 1, after=True, kind="tasks")

    assert board("sync", ok=False).exit_code != 0
    assert Ledger().read().written == {}
    restore()
    sync = _sync(board)

    [task] = fake.find("tasks", content="Card A")
    assert Ledger().read().written["a"].task_id == task["id"]
    assert sync["created"] == []  # the pull found it by its footer


def test_an_adopted_card_gets_the_report_made_after_the_lost_reply(
    board, fake, fail_on, layout_of
):
    _report(board, "a", "Card A")
    restore = fail_on("create_object", 1, after=True, kind="tasks")
    assert board("sync", ok=False).exit_code != 0
    restore()
    board("report", "--item", "a", "--step", "review", "--summary", "PR is open")

    _sync(board)
    again = _sync(board)

    [task] = fake.find("tasks", content="Card A")
    assert task["section_id"] == layout_of(fake).section_id("dev", Step.REVIEW)
    assert task["description"].startswith("PR is open")
    assert (again["moved"], again["updated"]) == ([], [])


def _handoff_task(fake):
    home = fake.find("projects", name="Home & Family")[0]["id"]
    return fake.seed("tasks", project_id=home, content="Book the vet", labels=["agent"])


def test_failure_after_adding_waiting_keeps_the_handoff(board, fake, fail_on):
    task = _handoff_task(fake)
    restore = fail_on("create_object", 1, kind="tasks")

    assert board("sync", ok=False).exit_code != 0
    assert fake.objects["tasks"][task["id"]]["labels"] == ["agent", "waiting"]
    assert f"gtd-{task['id']}" in Ledger().read().queue
    restore()
    _sync(board)

    cards = fake.find("tasks", content="Book the vet")
    assert len(cards) == 2  # the task itself and one card on the board
    assert Ledger().read().live(f"gtd-{task['id']}") is not None


def test_failure_adding_waiting_keeps_the_handoff_and_its_card(board, fake, fail_on):
    task = _handoff_task(fake)
    restore = fail_on("update_task", 1)

    assert board("sync", ok=False).exit_code != 0
    assert f"gtd-{task['id']}" in Ledger().read().queue
    restore()
    sync = _sync(board)

    assert sync["created"] == [f"gtd-{task['id']}"]
    assert sync["handed_off"] == []
    assert len(fake.find("tasks", content="Book the vet")) == 2
    assert fake.objects["tasks"][task["id"]]["labels"] == ["agent", "waiting"]
    notes = [c["content"] for c in fake.find("comments", task_id=task["id"])]
    assert len(notes) == 1 and notes[0].startswith("[manifest] handoff:")


def test_save_outside_a_transaction_is_refused(xdg):
    from manifest_agent.board.ledger import LedgerState

    with pytest.raises(RuntimeError):
        Ledger().save(LedgerState())


# -- a session that resumes after its Done card was tidied away ----------------

DAY = 24 * 3600


def _session_report(state, step):
    state.queue["session-1"] = {
        "title": "Fix login redirect",
        "workstream": "dev",
        "device": "Mac Studio",
        "harness": "Claude Code",
        "step": step.value,
    }


@pytest.mark.parametrize("tidied_by", ["archive", "human"])
def test_a_resumed_session_gets_a_new_card_after_its_done_card_closes(
    fake, config, layout, tidied_by
):
    engine, state = BoardSync(fake, config, layout), LedgerState()
    _session_report(state, Step.DONE)
    engine.push(state, now=0.0)
    first = state.written["session-1"].task_id
    if tidied_by == "archive":
        engine.archive_done(state, now=2 * DAY)
    else:  # checked off in Done by a person, or by another device's archive
        fake.objects["tasks"][first]["checked"] = True
        engine.pull(state, now=2 * DAY)
    assert state.written["session-1"].archived

    _session_report(state, Step.DONE)  # a late Done report revives nothing
    assert engine.push(state, now=3 * DAY).created == []
    _session_report(state, Step.WORKING)  # the session resumed
    assert engine.push(state, now=3 * DAY).created == ["session-1"]

    second = state.written["session-1"].task_id
    assert second != first and not fake.objects["tasks"][second]["checked"]


def test_a_card_removed_before_done_stays_gone_when_its_session_resumes(
    fake, config, layout
):
    engine, state = BoardSync(fake, config, layout), LedgerState()
    _session_report(state, Step.WORKING)
    engine.push(state, now=0.0)
    fake.objects["tasks"][state.written["session-1"].task_id]["checked"] = True
    engine.pull(state, now=1.0)

    _session_report(state, Step.WORKING)
    assert engine.push(state, now=2.0).created == []
    assert "session-1" not in state.queue
