"""Authorization, receipts, dispatch, claims across devices, and the schedule."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

import manifest_agent.board.cli as board_cli
from manifest_agent.board import remote, schedule
from manifest_agent.board.actions import dispatch
from manifest_agent.board.config import load_config
from manifest_agent.board.ledger import Ledger
from manifest_agent.cli import cli
from tests.python.manifest_agent.board._fake_todoist import OWNER_UID


@pytest.fixture
def run(xdg, fake, monkeypatch):
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    runner = CliRunner()

    def invoke(*args, code=0):
        result = runner.invoke(cli, ["board", *args])
        assert result.exit_code == code, result.output
        return result.stdout

    invoke("setup", "--apply")
    return invoke


def _device(xdg: Path, name: str, extra: str = "") -> None:
    """Switch the board.yml device, as if the CLI ran on another machine."""
    path = xdg / "config" / "manifest" / "board.yml"
    path.write_text(f"device: {name}\n{extra}", "utf-8")


def _card(fake, title):
    """The board card for ``title`` (not a GTD task with the same name)."""
    return next(
        task
        for task in fake.find("tasks", content=title)
        if "manifest-item:" in str(task.get("description") or "")
    )


def _bot_comments(fake, task_id):
    return [
        c["content"]
        for c in fake.find("comments", task_id=task_id)
        if c["content"].startswith("[manifest]")
    ]


# -- authorization and receipts ------------------------------------------------


def test_commands_from_other_accounts_arrive_as_plain_notes(run, fake):
    run(
        "report",
        "--item",
        "a",
        "--title",
        "Job A",
        "--harness",
        "omp",
        "--session",
        "s1",
    )
    run("sync")
    task = _card(fake, "Job A")
    fake.human_comment(task["id"], "/cancel now", uid="someone-else")
    directive = json.loads(run("sync", "--json"))["directives"][0]
    assert directive["action"] == "steer"
    assert directive["meta"]["unauthorized"] is True
    assert directive["text"] == "/cancel now"
    assert any("may not control agents" in c for c in _bot_comments(fake, task["id"]))


def test_authorized_users_override_the_token_owner(run, fake, xdg):
    _device(xdg, "Mac Studio", "control:\n  authorized_users: ['42']\n")
    run("report", "--item", "a", "--title", "Job A")
    run("sync")
    task = _card(fake, "Job A")
    fake.human_comment(task["id"], "/pause", uid=OWNER_UID)
    fake.human_comment(task["id"], "/pause", uid="42")
    actions = [d["action"] for d in json.loads(run("sync", "--json"))["directives"]]
    assert actions == ["steer", "pause"]


def test_cancel_receipt_says_how_it_reaches_the_session(run, fake):
    run(
        "report",
        "--item",
        "a",
        "--title",
        "Job A",
        "--harness",
        "claude-code",
        "--session",
        "s1",
    )
    run("sync")
    task = _card(fake, "Job A")
    fake.human_comment(task["id"], "/cancel")
    run("sync")
    run("sync")  # a second sync posts no second receipt
    notes = _bot_comments(fake, task["id"])
    assert len(notes) == 1 and "next hook event" in notes[0]


def test_review_receipt_never_claims_a_launch(run, fake):
    run("report", "--item", "a", "--title", "Job A", "--harness", "omp")
    run("sync")
    task = _card(fake, "Job A")
    fake.human_comment(task["id"], "/review codex")
    run("sync")
    (note,) = _bot_comments(fake, task["id"])
    assert "No reviewer has been launched" in note


def test_receipts_can_be_turned_off(run, fake, xdg):
    _device(xdg, "Mac Studio", "control:\n  receipts: false\n")
    run("report", "--item", "a", "--title", "Job A")
    run("sync")
    fake.human_comment(_card(fake, "Job A")["id"], "/cancel")
    run("sync")
    assert _bot_comments(fake, _card(fake, "Job A")["id"]) == []


# -- dispatch ----------------------------------------------------------------


def _review_pending(run, fake, workdir: Path, harness="omp"):
    run(
        "report",
        "--item",
        "a",
        "--title",
        "Job A",
        "--harness",
        harness,
        "--session",
        "s1",
    )
    with Ledger().transaction() as state:
        item = state.items["a"]
        state.items["a"] = type(item)(**{**item.to_dict(), "workdir": str(workdir)})
    run("sync")
    fake.human_comment(_card(fake, "Job A")["id"], "/review codex")
    run("sync")


def test_dispatch_reports_unsupported_without_delegate(run, fake, tmp_path):
    _review_pending(run, fake, tmp_path)
    (row,) = json.loads(run("dispatch", "--json"))
    assert row["status"] == "unsupported" and "dispatch.delegate" in row["detail"]
    assert Ledger().read().inbox  # still pending: nothing was done


def test_dispatch_runs_a_read_only_delegate_review(run, fake, xdg, tmp_path):
    delegate = tmp_path / "delegate.py"
    delegate.write_text("", "utf-8")
    _device(xdg, "Mac Studio", f"dispatch:\n  delegate: {delegate}\n")
    _review_pending(run, fake, tmp_path)
    calls = []

    def runner(command, cwd):
        calls.append((list(command), cwd))
        return 0, "job-123"

    with Ledger().transaction() as state:
        planned = dispatch(state, load_config(), run=False, runner=runner)
        assert planned[0].status == "planned" and calls == []
        (done,) = dispatch(state, load_config(), run=True, runner=runner)
    assert done.status == "launched" and done.detail == "job-123"
    command, cwd = calls[0]
    assert command[1:] == [
        str(delegate),
        "review",
        "--backend",
        "codex",
        "--background",
    ]
    assert cwd == str(tmp_path)
    assert Ledger().read().inbox == []  # acked by dispatch


def test_failed_dispatch_stays_pending(run, fake, xdg, tmp_path):
    delegate = tmp_path / "delegate.py"
    delegate.write_text("", "utf-8")
    _device(xdg, "Mac Studio", f"dispatch:\n  delegate: {delegate}\n")
    _review_pending(run, fake, tmp_path)
    with Ledger().transaction() as state:
        (row,) = dispatch(state, load_config(), True, lambda c, d: (2, "unknown"))
    assert row.status == "failed" and Ledger().read().inbox


# -- claims across devices ---------------------------------------------------

INTAKE = "handoff:\n  device: Mac Studio\n"


@pytest.fixture
def on(xdg, monkeypatch):
    """Act as another device: its own board.yml device and its own ledger."""

    def switch(name: str, extra: str = "") -> None:
        _device(xdg, name, extra)
        monkeypatch.setenv("XDG_STATE_HOME", str(xdg / f"state-{name}"))

    return switch


def _handoff(run, fake, on):
    on("Mac Studio", INTAKE)
    home = fake.find("projects", name="Home & Family")[0]
    task = fake.seed(
        "tasks",
        content="Book the dentist",
        project_id=home["id"],
        labels=["agent"],
        checked=False,
    )
    run("sync")
    return task, _card(fake, "Book the dentist")


def test_queue_lists_unclaimed_handoffs(run, fake, on):
    _task, card = _handoff(run, fake, on)
    rows = json.loads(run("queue", "--json"))
    assert [r["task_id"] for r in rows] == [card["id"]]


def test_one_claim_wins_across_devices(run, fake, on):
    _task, card = _handoff(run, fake, on)
    on("Laptop")
    assert "claimed" in run("claim", card["id"], "--harness", "codex")
    on("Desk")
    lost = CliRunner().invoke(cli, ["board", "claim", card["id"], "--harness", "omp"])
    assert lost.exit_code == 1 and "codex on Laptop" in lost.output
    assert "gtd-" not in json.dumps(Ledger().read().to_dict()["items"])
    assert json.loads(run("queue", "--json")) == []


def test_two_sessions_on_one_device_cannot_both_win(run, fake, on):
    _task, card = _handoff(run, fake, on)
    on("Laptop")
    run("claim", card["id"], "--harness", "codex", "--session", "a")
    run("claim", card["id"], "--harness", "codex", "--session", "b", code=1)


def test_claimant_takes_the_card_and_the_intake_device_lets_go(run, fake, on):
    task, card = _handoff(run, fake, on)
    item_id = f"gtd-{task['id']}"
    on("Laptop")
    run("claim", card["id"], "--harness", "codex", "--session", "cx")
    run("sync")
    live = fake.get_task(card["id"])
    assert "device: Laptop · harness: codex · step: planning" in live["description"]
    assert "device-laptop" in live["labels"]

    on("Mac Studio", INTAKE)  # the intake device sees the claim and lets go
    fake.calls.clear()
    run("sync")
    assert ("update", card["id"]) not in fake.calls
    assert ("move", card["id"]) not in fake.calls
    assert Ledger().read().cards[item_id].owner == "Laptop"

    on("Laptop")  # the claimant finishes
    run("report", "--item", item_id, "--step", "done")
    run("sync")
    on("Mac Studio", INTAKE)  # the intake device checks off the GTD task
    out = json.loads(run("sync", "--json"))
    assert out["gtd_closed"] == [item_id]
    assert fake.objects["tasks"][task["id"]]["checked"] is True
    assert out["directives"] == []  # the claimant's moves are not news here


def test_release_returns_the_card_to_the_queue(run, fake, on):
    _task, card = _handoff(run, fake, on)
    on("Laptop")
    run("claim", card["id"], "--harness", "codex")
    assert json.loads(run("queue", "--json")) == []
    run("release", card["id"])
    assert [r["task_id"] for r in json.loads(run("queue", "--json"))] == [card["id"]]


def test_winner_ignores_a_release_from_a_different_device():
    marker = "[manifest]"
    comments = [
        {"content": f"{marker} claim device=A harness=x session=- nonce=1"},
        {"content": f"{marker} release device=B nonce=2"},
        {"content": f"{marker} claim device=B harness=y session=- nonce=3"},
    ]
    assert remote.winner(comments, marker)["device"] == "A"


def test_claim_refuses_cards_off_the_board(run, fake):
    home = fake.find("projects", name="Home & Family")[0]
    mine = fake.seed("tasks", content="Mine", project_id=home["id"], checked=False)
    run("claim", mine["id"], "--harness", "codex", code=1)
    assert fake.find("comments", task_id=mine["id"]) == []


# -- schedule ----------------------------------------------------------------


def test_schedule_plans_systemd_and_launchd(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    target = schedule.plan("/usr/bin/manifest", 7, "systemd", tmp_path)
    service, timer = target.files.values()
    assert "ExecStart=/usr/bin/manifest board sync --if-idle --quiet" in service
    assert "OnUnitActiveSec=7min" in timer
    plist = schedule.plan("/m", 5, "launchd", tmp_path)
    assert "<integer>300</integer>" in next(iter(plist.files.values()))
    assert schedule.plan("m", 5, "windows").files == {}


def test_schedule_install_and_remove_are_symmetric(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    target = schedule.plan("/m", 10, "systemd", tmp_path)
    ran = []
    assert schedule.install(target, lambda c: ran.append(list(c)) or 0) == []
    assert all(path.is_file() for path in target.files)
    assert ran[-1][-2:] == ["--now", "manifest-board-sync.timer"]
    assert schedule.remove(target, lambda c: ran.append(list(c)) or 0) == []
    assert not any(path.exists() for path in target.files)
    assert ran[2][:3] == ["systemctl", "--user", "disable"]


def test_schedule_show_installs_nothing(run, xdg):
    out = run("schedule", "install")
    assert "re-run with --apply" in out
    assert not (xdg / "config" / "systemd").exists()


def test_failed_load_stops_and_is_reported(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    target = schedule.plan("/m", 10, "systemd", tmp_path)
    failed = schedule.install(target, lambda c: 1)
    assert failed == ["systemctl --user daemon-reload"]
