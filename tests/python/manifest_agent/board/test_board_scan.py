"""Daily scan: which of the user's own tasks get suggested, and how."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from manifest_agent.board import cli
from manifest_agent.board.handoff import GtdHandoff
from manifest_agent.board.ledger import Ledger, LedgerState
from manifest_agent.board.scan import ScanError, TaskScan, mark_scanned, scan_prompt

DAY = 24 * 3600


@pytest.fixture
def home(fake):
    return fake.find("projects", name="Home & Family")[0]["id"]


def _task(fake, project, content, **fields):
    return fake.seed(
        "tasks",
        **{"project_id": project, "content": content, "checked": False, **fields},
    )


def test_candidates_are_only_unheld_tasks_outside_the_board(fake, config, layout, home):
    keep = _task(fake, home, "Compare 529 plans", labels=["next"])
    _task(fake, home, "Already handed off", labels=["agent"])
    _task(fake, home, "Already suggested", labels=["could-agent"])
    _task(fake, home, "Someone has it", labels=["waiting"])
    _task(fake, home, "Done already", checked=True)
    parent = _task(fake, home, "Plan trip")
    _task(fake, home, "Subtask", parent_id=parent["id"])
    _task(fake, layout.projects["dev"], "A board card")

    found = TaskScan(fake, config, layout).candidates(LedgerState(), now=0.0)

    assert {row["task_id"] for row in found} == {keep["id"], parent["id"]}
    row = next(row for row in found if row["task_id"] == keep["id"])
    assert row["project"] == "Home & Family"
    assert row["labels"] == ["next"]
    assert fake.calls == []


def test_reviewed_tasks_wait_out_the_rescan_window(fake, config, layout, home):
    task = _task(fake, home, "Draft the HOA letter")
    state = LedgerState()
    mark_scanned(state, [task["id"]], now=0.0)

    assert TaskScan(fake, config, layout).candidates(state, now=29 * DAY) == []
    again = TaskScan(fake, config, layout).candidates(state, now=30 * DAY)

    assert [row["task_id"] for row in again] == [task["id"]]
    assert state.scanned == {}


def test_candidates_stop_at_max_tasks(fake, config, layout, home):
    from dataclasses import replace

    for index in range(5):
        _task(fake, home, f"task {index}")
    small = replace(config, scan=replace(config.scan, max_tasks=2))

    assert len(TaskScan(fake, small, layout).candidates(LedgerState(), now=0.0)) == 2


def test_suggest_adds_only_the_label_and_one_marked_comment(fake, config, layout, home):
    task = _task(fake, home, "Find a dentist open Saturdays", labels=["next"])
    state = LedgerState()

    TaskScan(fake, config, layout).suggest(
        state, task["id"], "  Search and list\n three.  "
    )

    assert fake.objects["tasks"][task["id"]]["labels"] == ["next", "could-agent"]
    [note] = fake.find("comments", task_id=task["id"])
    assert note["content"] == "[manifest] could-agent: Search and list three."
    assert sorted(fake.calls) == [("create", "comments"), ("update", task["id"])]
    assert task["id"] in state.scanned


@pytest.mark.parametrize("labels", [["agent"], ["could-agent"], ["waiting"]])
def test_suggest_refuses_held_tasks(fake, config, layout, home, labels):
    task = _task(fake, home, "Held", labels=labels)

    with pytest.raises(ScanError):
        TaskScan(fake, config, layout).suggest(LedgerState(), task["id"], "do it")
    assert fake.calls == []


def test_suggest_refuses_board_cards_missing_tasks_and_empty_how(
    fake, config, layout, home
):
    card = _task(fake, layout.projects["dev"], "Board card")
    task = _task(fake, home, "Mine")

    for task_id, how in ((card["id"], "x"), ("nope", "x"), (task["id"], "  ")):
        with pytest.raises(ScanError):
            TaskScan(fake, config, layout).suggest(LedgerState(), task_id, how)
    assert fake.calls == []


def test_swapping_could_agent_for_agent_hands_off_and_drops_the_suggestion(
    fake, config, layout, home
):
    task = _task(fake, home, "Draft reply to the landlord")
    state = LedgerState()
    TaskScan(fake, config, layout).suggest(state, task["id"], "Draft it for review.")
    labels = fake.objects["tasks"][task["id"]]["labels"]
    fake.objects["tasks"][task["id"]]["labels"] = [
        "agent" if label == "could-agent" else label for label in labels
    ]

    GtdHandoff(fake, config, layout).intake(state)

    assert fake.objects["tasks"][task["id"]]["labels"] == ["agent", "waiting"]
    assert f"gtd-{task['id']}" in state.items


def test_suggestions_show_in_the_needs_you_filter(config):
    assert config.needs_you_query() == "(##Agents & /Needs you) | @could-agent"


def test_prompt_names_the_labels_and_the_commands(config):
    text = scan_prompt(config)

    assert "`could-agent`" in text
    assert "`agent`" in text
    assert "manifest board scan --suggest" in text
    assert "{label}" not in text


def test_cli_lists_suggests_and_marks_reviewed(fake, config, layout, home, monkeypatch):
    monkeypatch.setattr(cli, "client_factory", lambda: fake)
    first = _task(fake, home, "Research standing desks")
    second = _task(fake, home, "Call the plumber")
    runner = CliRunner()

    listed = runner.invoke(cli.board, ["scan"])
    suggested = runner.invoke(
        cli.board, ["scan", "--suggest", first["id"], "--how", "Compare three."]
    )
    marked = runner.invoke(cli.board, ["scan", "--done", second["id"]])
    after = runner.invoke(cli.board, ["scan", "--json"])

    assert listed.exit_code == 0, listed.output
    assert "Research standing desks" in listed.output
    assert suggested.exit_code == 0, suggested.output
    assert marked.exit_code == 0, marked.output
    assert after.output.strip() == '{"tasks": []}'
    assert set(Ledger().read().scanned) == {first["id"], second["id"]}


def test_cli_refusal_is_a_clean_error(fake, config, layout, home, monkeypatch):
    monkeypatch.setattr(cli, "client_factory", lambda: fake)
    task = _task(fake, home, "Held", labels=["agent"])

    result = CliRunner().invoke(
        cli.board, ["scan", "--suggest", task["id"], "--how", "x"]
    )

    assert result.exit_code != 0
    assert "handed off, or held" in result.output
