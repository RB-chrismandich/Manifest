"""End-to-end ``manifest board`` flows with the fake Todoist injected."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

import manifest_agent.board.cli as board_cli
from manifest_agent.cli import cli


@pytest.fixture
def run(xdg, fake, monkeypatch):
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(cli, ["board", *args])
        assert result.exit_code == 0, result.output
        return result.output

    return invoke


def test_setup_plans_by_default_and_applies_on_request(run, fake):
    output = run("setup")
    assert "would create: create project 'Agents'" in output
    assert fake.calls == []

    run("setup", "--apply")
    assert ("create", "projects") in fake.calls
    assert "board is up to date" in run("setup")


def test_report_sync_feedback_ack_loop(run, fake):
    run("setup", "--apply")
    run(
        "report",
        "--item",
        "inv-1",
        "--title",
        "Draft reply to landlord",
        "--workstream",
        "admin",
        "--harness",
        "omp",
        "--step",
        "review",
    )
    sync = json.loads(run("sync", "--json"))
    assert sync["created"] == ["inv-1"]

    task = fake.find("tasks", content="Draft reply to landlord")[0]
    fake.human_comment(task["id"], "/review codex tone check")
    sync = json.loads(run("sync", "--json"))
    assert [d["action"] for d in sync["directives"]] == ["peer_review"]

    for_codex = json.loads(run("inbox", "--harness", "codex", "--json"))
    assert [d["item_id"] for d in for_codex] == ["inv-1"]
    assert json.loads(run("inbox", "--harness", "omp", "--json")) == []

    run("ack", for_codex[0]["directive_id"])
    assert "inbox empty" in run("inbox")


def test_dry_run_sync_writes_nothing_even_before_setup(run, fake):
    run(
        "report",
        "--item",
        "w1",
        "--title",
        "Wishlist: espresso grinder",
        "--workstream",
        "wishlist",
    )

    output = run("sync", "--dry-run")

    assert "would create project 'Agents'" in output
    assert "would create task 'Wishlist: espresso grinder'" in output
    assert fake.calls == []
    status = json.loads(run("status", "--json"))
    assert status["items"][0]["card"] is None


def test_report_requires_a_title_and_a_known_workstream(xdg, fake, monkeypatch):
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    runner = CliRunner()

    missing = runner.invoke(cli, ["board", "report", "--item", "x"])
    unknown = runner.invoke(
        cli, ["board", "report", "--item", "x", "--title", "t", "--workstream", "zzz"]
    )

    assert missing.exit_code != 0 and "--title is required" in missing.output
    assert unknown.exit_code != 0 and "unknown workstream" in unknown.output


def test_sync_before_setup_explains_what_to_run(xdg, fake, monkeypatch):
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)

    result = CliRunner().invoke(cli, ["board", "sync"])

    assert result.exit_code != 0
    assert "manifest board setup --apply" in result.output


def test_setup_creates_the_needs_you_filter_and_sync_takes_handoffs(run, fake):
    assert "create filter 'Agents: Needs you'" in run("setup")
    run("setup", "--apply")
    assert fake.find("filters", name="Agents: Needs you")
    assert "board is up to date" in run("setup")

    home = fake.find("projects", name="Home & Family")[0]["id"]
    task = fake.seed(
        "tasks", content="Book a plumber", project_id=home, labels=["agent"]
    )
    output = run("sync")

    assert f"handed off to an agent: gtd-{task['id']}" in output
    assert task["labels"] == ["agent", "waiting"]
    status = json.loads(run("status", "--json"))
    assert status["items"][0]["column"] == "Up next"


def test_a_filter_the_plan_cannot_hold_does_not_fail_setup(run, fake, monkeypatch):
    from manifest_agent.board.todoist import TodoistError

    original = fake.create_object

    def refuse_filters(kind, payload):
        if kind == "filters":
            raise TodoistError("sync filter_add: maximum number of filters")
        return original(kind, payload)

    monkeypatch.setattr(fake, "create_object", refuse_filters)
    output = run("setup", "--apply")

    assert "Needs you filter was not" in output
    assert fake.find("projects", name="Agents")


def test_a_report_that_only_changes_workstream_moves_the_card(run, fake):
    run("setup", "--apply")
    run("report", "--item", "w", "--title", "Tidy inbox", "--step", "working")
    run("sync")
    run("report", "--item", "w", "--workstream", "admin")
    run("sync")

    (task,) = fake.find("tasks", content="Tidy inbox")
    project = fake.objects["projects"][task["project_id"]]
    section = fake.objects["sections"][task["section_id"]]
    assert (project["name"], section["name"]) == ("Admin assistant", "Working")
