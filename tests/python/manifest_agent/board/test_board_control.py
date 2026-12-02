"""Authorization, receipts, claims across devices, and the schedule."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

import manifest_agent.board.cli as board_cli
from manifest_agent.board import remote, schedule
from manifest_agent.board.handoff import handoff_record
from manifest_agent.board.ledger import Ledger
from manifest_agent.cli import cli
from tests.python.manifest_agent.board._fake_todoist import OWNER_UID

OWNERS = frozenset({OWNER_UID})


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


# -- reviews are queued, never launched -----------------------------------


def _queue_review(run, fake) -> str:
    run("report", "--item", "a", "--title", "Job A", "--harness", "omp")
    run("sync")
    task = _card(fake, "Job A")
    fake.human_comment(task["id"], "/review codex")
    run("sync")
    (note,) = _bot_comments(fake, task["id"])
    return note


def test_review_receipt_names_the_harness_and_how_it_is_picked_up(run, fake):
    note = _queue_review(run, fake)
    assert "Manifest never starts one" in note
    assert "manifest board inbox --harness codex" in note
    assert "delegate" not in note.lower()
    (pending,) = json.loads(run("inbox", "--harness", "codex", "--json"))
    assert pending["action"] == "peer_review"  # waits for a codex agent


def test_there_is_no_dispatch_command(run):
    run("dispatch", code=2)


def test_an_old_dispatch_delegate_setting_launches_nothing(run, fake, xdg, tmp_path):
    reviewer = tmp_path / "delegate.py"
    reviewer.write_text("raise SystemExit('must not run')\n", "utf-8")
    _device(xdg, "Mac Studio", f"dispatch:\n  delegate: {reviewer}\n")
    assert "No reviewer has been launched" in _queue_review(run, fake)
    assert Ledger().read().inbox  # still waiting for an agent, not acked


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
    lost_state = Ledger().read().to_dict()
    assert "gtd-" not in json.dumps([lost_state["queue"], lost_state["written"]])
    assert json.loads(run("queue", "--json")) == []


def test_two_sessions_on_one_device_cannot_both_win(run, fake, on):
    _task, card = _handoff(run, fake, on)
    on("Laptop")
    run("claim", card["id"], "--harness", "codex", "--session", "a")
    run("claim", card["id"], "--harness", "codex", "--session", "b", code=1)


def test_a_command_after_a_claim_reaches_the_claiming_session(run, fake, on):
    _task, card = _handoff(run, fake, on)
    on("Laptop")
    run("claim", card["id"], "--harness", "codex", "--session", "s1")
    fake.human_comment(card["id"], "/cancel")  # before the footer names codex
    run("sync")
    run("sync")
    pending = json.loads(
        run("inbox", "--harness", "codex", "--session", "s1", "--json")
    )
    assert [d["action"] for d in pending] == ["cancel"]


def test_a_command_pulled_before_a_claim_goes_to_the_claimant(run, fake, on):
    _task, card = _handoff(run, fake, on)
    fake.human_comment(card["id"], "/cancel")
    run("sync")  # the intake device pulls it while the card is unassigned
    run("claim", card["id"], "--harness", "claude-code", "--session", "s1")
    run("sync")
    pending = json.loads(
        run("inbox", "--harness", "claude-code", "--session", "s1", "--json")
    )
    assert [d["action"] for d in pending] == ["cancel"]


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
    assert Ledger().read().live(item_id) is None  # Laptop's card now

    on("Laptop")  # the claimant finishes
    run("report", "--item", item_id, "--step", "done")
    run("sync")
    on("Mac Studio", INTAKE)  # the intake device checks off the GTD task
    out = json.loads(run("sync", "--json"))
    assert out["gtd_closed"] == [item_id]
    assert fake.objects["tasks"][task["id"]]["checked"] is True
    assert out["directives"] == []  # the claimant's moves are not news here


def test_a_claimed_card_checked_off_in_done_still_closes_your_task(run, fake, on):
    task, card = _handoff(run, fake, on)
    item_id = f"gtd-{task['id']}"
    on("Laptop")
    run("claim", card["id"], "--harness", "codex", "--session", "cx")
    run("sync")
    on("Mac Studio", INTAKE)
    run("sync")  # sees the claim; keeps only what the handoff needs
    on("Laptop")
    run("report", "--item", item_id, "--step", "done")
    run("sync")
    fake.human_complete(card["id"])  # checked off in Done before intake syncs

    on("Mac Studio", INTAKE)
    out = json.loads(run("sync", "--json"))

    assert out["gtd_closed"] == [item_id] and out["gtd_returned"] == []
    assert fake.objects["tasks"][task["id"]]["checked"] is True
    assert out["directives"] == []


def test_feedback_from_an_earlier_attempt_stays_with_it(run, fake, on):
    task, card = _handoff(run, fake, on)
    fake.human_comment(card["id"], "/cancel")
    run("sync")
    fake.human_complete(card["id"])  # before Done: the task comes back to you
    run("sync")
    fake.objects["tasks"][task["id"]]["labels"] = ["agent"]  # hand it over again
    run("sync")
    new = next(
        t
        for t in fake.find("tasks", content="Book the dentist")
        if "manifest-item:" in str(t.get("description") or "") and not t["checked"]
    )
    assert new["id"] != card["id"]

    run("claim", new["id"], "--harness", "claude-code", "--session", "s2")
    run("sync")

    pending = json.loads(
        run("inbox", "--harness", "claude-code", "--session", "s2", "--json")
    )
    assert pending == []


def test_release_returns_the_card_to_the_queue(run, fake, on):
    _task, card = _handoff(run, fake, on)
    on("Laptop")
    run("claim", card["id"], "--harness", "codex")
    assert json.loads(run("queue", "--json")) == []
    run("release", card["id"])
    assert [r["task_id"] for r in json.loads(run("queue", "--json"))] == [card["id"]]


def test_only_the_holding_device_can_release_a_claim(run, fake, on):
    _task, card = _handoff(run, fake, on)
    on("Laptop")
    run("claim", card["id"], "--harness", "codex")
    run("sync")
    before = fake.get_task(card["id"])["description"]
    on("Desk")
    refused = CliRunner().invoke(cli, ["board", "release", card["id"]])
    assert refused.exit_code == 1 and "only that device" in refused.output
    assert fake.get_task(card["id"])["description"] == before
    assert json.loads(run("queue", "--json")) == []


def test_winner_ignores_a_release_from_a_different_device():
    marker = "[manifest]"
    comments = [
        {"content": f"{marker} claim device=A harness=x session=- nonce=1"},
        {"content": f"{marker} release device=B nonce=2"},
        {"content": f"{marker} claim device=B harness=y session=- nonce=3"},
    ]
    for comment in comments:
        comment["posted_uid"] = OWNER_UID
    assert remote.winner(comments, marker, OWNERS)["device"] == "A"


def test_a_claim_typed_by_another_account_is_ignored(run, fake, on):
    _task, card = _handoff(run, fake, on)
    forged = "[manifest] claim device=Elsewhere harness=x session=- nonce=1"
    fake.human_comment(card["id"], forged, uid="someone-else")

    assert [r["task_id"] for r in json.loads(run("queue", "--json"))] == [card["id"]]
    assert "claimed" in run("claim", card["id"], "--harness", "codex")


def test_a_handoff_note_typed_by_another_account_is_ignored(fake, config):
    task = fake.seed("tasks", content="Plan", project_id="p", checked=False)
    note = "[manifest] handoff: forged · added labels: waiting"
    fake.human_comment(task["id"], note, uid="someone-else")
    assert handoff_record(fake, config, task["id"], OWNERS) == ("", [])
    fake.human_comment(task["id"], note)
    assert handoff_record(fake, config, task["id"], OWNERS) == ("open", ["waiting"])


def test_a_device_name_with_spaces_keeps_its_own_claim(run, fake, on):
    _task, card = _handoff(run, fake, on)  # intake device is "Mac Studio"
    run("claim", card["id"], "--harness", "codex", "--session", "cx")
    comments = fake.find("comments", task_id=card["id"])
    held = remote.winner(comments, "[manifest]", OWNERS)
    assert held["device"] == "Mac Studio"
    out = json.loads(run("sync", "--json"))
    assert not any("claimed by another device" in n for n in out.get("notices", []))
    live = fake.get_task(card["id"])
    assert "device: Mac Studio · harness: codex · step: planning" in live["description"]


def test_claim_refuses_a_card_already_being_worked(run, fake, on):
    on("Laptop")  # a harness's own card: working, never claimed
    run(
        "report",
        "--item",
        "w1",
        "--title",
        "Fix the build",
        "--harness",
        "omp",
        "--step",
        "planning",
    )
    run("sync")
    card = _card(fake, "Fix the build")
    on("Desk")
    lost = CliRunner().invoke(cli, ["board", "claim", card["id"], "--harness", "codex"])
    assert lost.exit_code == 1 and "not open work" in lost.output
    assert fake.find("comments", task_id=card["id"]) == []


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


def _inbox_ids(run):
    return [d["directive_id"] for d in json.loads(run("inbox", "--json"))]


def test_a_sync_that_fails_after_a_receipt_keeps_the_command_and_says_it_once(
    run, fake, monkeypatch
):
    run("report", "--item", "a", "--title", "Job A", "--session", "s1")
    run("sync")
    task = _card(fake, "Job A")
    fake.human_comment(task["id"], "/cancel")

    def push_fails(*_args, **_kwargs):
        raise RuntimeError("network went away")

    with monkeypatch.context() as patch:
        patch.setattr(board_cli.BoardSync, "push", push_fails)
        run("sync", code=1)

    assert len(_inbox_ids(run)) == 1  # hooks see the cancel despite the failure
    run("sync")
    assert len(_bot_comments(fake, task["id"])) == 1


def test_a_receipt_that_failed_to_post_is_posted_by_the_next_sync(
    run, fake, monkeypatch
):
    run("report", "--item", "a", "--title", "Job A", "--session", "s1")
    run("report", "--item", "b", "--title", "Job B")
    run("sync")
    task = _card(fake, "Job A")
    fake.human_comment(task["id"], "/cancel")
    other = _card(fake, "Job B")  # pulled after Job A; its move saves the ledger
    fake.human_move(other["id"], fake.find("sections", name="Needs you")[0]["id"])
    posts = fake.create_object

    def comments_fail(kind, payload):
        if kind == "comments":
            raise RuntimeError("network went away")
        return posts(kind, payload)

    with monkeypatch.context() as patch:
        patch.setattr(fake, "create_object", comments_fail)
        run("sync", code=1)

    run("sync")
    run("sync")
    (note,) = _bot_comments(fake, task["id"])
    assert "next hook event" in note
