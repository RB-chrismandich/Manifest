"""Push/pull behaviour of the board sync engine against a fake Todoist."""

from __future__ import annotations

import pytest

from manifest_agent.board import remote
from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.model import Action, Step
from manifest_agent.board.sync import BoardSync, ScopeError

DAY = 24 * 3600


def _fields(step=Step.WORKING, **overrides):
    fields = {
        "title": "Fix login redirect",
        "workstream": "dev",
        "device": "Mac Studio",
        "harness": "Claude Code",
        "step": step.value,
        "summary": "Reproduced; writing the test.",
    }
    fields.update(overrides)
    return fields


def _report(state, step=Step.WORKING, item_id="fix-login", **overrides):
    state.queue[item_id] = _fields(step, **overrides)


@pytest.fixture
def engine(fake, config, layout):
    return BoardSync(fake, config, layout)


@pytest.fixture
def state():
    ledger_state = LedgerState()
    _report(ledger_state)
    return ledger_state


def _task_id(state, item_id="fix-login"):
    return state.written[item_id].task_id


def _card(fake, config, layout, state, item_id="fix-login"):
    task = fake.objects["tasks"][_task_id(state, item_id)]
    return remote.to_card(task, config, layout)


def test_push_creates_a_labelled_card_in_the_right_column(engine, state, layout, fake):
    report = engine.push(state)

    assert report.created == ["fix-login"]
    assert state.queue == {}
    task = fake.objects["tasks"][_task_id(state)]
    assert task["project_id"] == layout.projects["dev"]
    assert task["section_id"] == layout.section_id("dev", Step.WORKING)
    assert task["labels"] == ["agent", "device-mac-studio", "harness-claude-code"]
    assert "manifest-item: fix-login" in task["description"]
    assert {"device-mac-studio", "harness-claude-code"} <= set(report.labels_created)


def test_the_card_holds_the_whole_item(engine, state, fake, config, layout):
    _report(state, session="s-1", url="https://example.test/pr/1", workdir="/w/app")
    engine.push(state, now=500.0)

    card = _card(fake, config, layout, state)
    item = card.item(config.default_workstream)
    assert (item.title, item.workstream, item.harness) == (
        "Fix login redirect",
        "dev",
        "Claude Code",
    )
    assert (item.step, item.session, item.url) == (
        Step.WORKING,
        "s-1",
        "https://example.test/pr/1",
    )
    assert item.summary == "Reproduced; writing the test."
    assert card.seen == remote.Seen(Step.WORKING, 0, 500.0)
    assert "/w/app" not in fake.objects["tasks"][card.task_id]["description"]


def test_second_push_without_changes_writes_nothing(engine, state, fake):
    engine.push(state)
    fake.calls.clear()
    _report(state)

    report = engine.push(state)

    assert fake.calls == []
    assert (report.created, report.moved, report.updated) == ([], [], [])


def test_a_report_with_only_some_fields_keeps_the_rest_from_the_card(
    engine, state, fake
):
    engine.push(state)
    state.queue["fix-login"] = {"summary": "Tests pass."}

    engine.push(state)

    task = fake.objects["tasks"][_task_id(state)]
    assert task["content"] == "Fix login redirect"
    assert task["description"].startswith("Tests pass.")
    assert "step: working" in task["description"]


def test_new_step_moves_the_card(engine, state, layout, fake):
    engine.push(state)
    _report(state, Step.REVIEW, summary="PR open")

    report = engine.push(state)

    task = fake.objects["tasks"][_task_id(state)]
    assert report.moved == ["fix-login"]
    assert task["section_id"] == layout.section_id("dev", Step.REVIEW)


def test_own_move_is_not_read_back_as_a_drag(engine, state, fake):
    engine.push(state)
    _report(state, Step.REVIEW)
    engine.push(state)

    assert engine.pull(state).directives == []


def test_human_drag_becomes_a_directive_and_is_not_undone(engine, state, layout, fake):
    engine.push(state)
    task_id = _task_id(state)
    fake.human_move(task_id, layout.section_id("dev", Step.DONE))

    report = engine.pull(state)
    _report(state)  # the same step again: not a new step, so no move
    engine.push(state)

    assert [d.action for d in report.directives] == [Action.MOVE_ON]
    assert report.directives[0].target_step is Step.DONE
    assert fake.objects["tasks"][task_id]["section_id"] == layout.section_id(
        "dev", Step.DONE
    )


def test_a_drag_is_reported_once_with_a_counted_id(engine, state, layout, fake):
    engine.push(state)
    task_id = _task_id(state)
    fake.human_move(task_id, layout.section_id("dev", Step.REVIEW))

    first = engine.pull(state)
    second = engine.pull(state)
    fake.human_move(task_id, layout.section_id("dev", Step.WORKING))
    third = engine.pull(state)

    assert [d.directive_id for d in first.directives] == [f"move:fix-login:{task_id}:1"]
    assert second.directives == []
    assert [d.directive_id for d in third.directives] == [f"move:fix-login:{task_id}:2"]


def test_a_drag_seen_before_the_footer_write_failed_is_not_repeated(
    engine, state, layout, fake, monkeypatch
):
    engine.push(state)
    task_id = _task_id(state)
    fake.human_move(task_id, layout.section_id("dev", Step.REVIEW))
    real = fake.update_task

    def broken(task, payload):
        raise RuntimeError("network down")

    monkeypatch.setattr(fake, "update_task", broken)
    with pytest.raises(RuntimeError):
        engine.pull(state)
    monkeypatch.setattr(fake, "update_task", real)

    again = engine.pull(state)

    assert [d.directive_id for d in state.inbox] == [f"move:fix-login:{task_id}:1"]
    assert again.directives == []


def test_drag_back_from_review_asks_for_a_retry(engine, state, layout, fake):
    _report(state, Step.REVIEW)
    engine.push(state)
    fake.human_move(_task_id(state), layout.section_id("dev", Step.WORKING))

    assert [d.action for d in engine.pull(state).directives] == [Action.RETRY]


def test_comments_become_directives_once_and_bot_comments_are_ignored(
    engine, state, fake
):
    _report(state, session="s-1")
    engine.push(state)
    task_id = _task_id(state)
    fake.human_comment(task_id, "/cancel wrong approach")
    fake.human_comment(task_id, "/review codex focus on the tests")
    fake.human_comment(task_id, "Use the staging creds, not prod")
    engine.comment(task_id, "pushed a fix", author="claude-code")

    first = engine.pull(state)
    second = engine.pull(state)

    actions = [(d.action, d.target_harness, d.text) for d in first.directives]
    assert actions == [
        (Action.CANCEL, None, "wrong approach"),
        (Action.PEER_REVIEW, "codex", "focus on the tests"),
        (Action.STEER, None, "Use the staging creds, not prod"),
    ]
    assert first.directives[0].meta["session"] == "s-1"
    assert first.directives[0].meta["harness"] == "Claude Code"
    assert first.directives[0].meta["task"] == task_id
    assert second.directives == []
    assert len(state.inbox) == 3


def test_acknowledged_comments_do_not_come_back(engine, state, fake):
    engine.push(state)
    fake.human_comment(_task_id(state), "Use the staging creds")
    pulled = engine.pull(state).directives
    state.ack({d.directive_id for d in pulled}, by="s-1", at=1.0)

    assert engine.pull(state).directives == []
    assert state.inbox == []


def test_completed_card_archives_once_and_is_then_left_alone(engine, state, fake):
    engine.push(state)
    task_id = _task_id(state)
    fake.human_complete(task_id)

    first = engine.pull(state)
    _report(state, Step.DONE)
    fake.calls.clear()
    engine.push(state)
    second = engine.pull(state)

    assert [d.action for d in first.directives] == [Action.ARCHIVE]
    assert first.directives[0].origin == "complete"
    assert state.written["fix-login"].retired is True
    assert state.queue == {}
    assert second.directives == []
    assert fake.calls == []


def test_deleted_card_archives(engine, state, fake):
    engine.push(state)
    del fake.objects["tasks"][_task_id(state)]

    directive = engine.pull(state).directives[0]

    assert (directive.action, directive.origin) == (Action.ARCHIVE, "delete")


def test_card_moved_out_in_todoist_is_retired_and_never_written(
    engine, state, layout, fake
):
    """The live project decides scope, not anything kept locally."""
    _report(state, Step.DONE)
    engine.push(state, now=0.0)
    task_id = _task_id(state)
    outside = fake.find("projects", name="Home & Family")[0]["id"]
    fake.objects["tasks"][task_id]["project_id"] = outside  # remote move only
    fake.calls.clear()

    _report(state, Step.REVIEW, title="Renamed")
    pushed = engine.push(state, now=1.0)
    archived = engine.archive_done(state, now=10 * DAY)
    with pytest.raises(ScopeError):
        engine.comment(task_id, "late note", author="claude-code")

    assert (pushed.moved, pushed.updated, archived.archived) == ([], [], [])
    assert fake.calls == []
    directives = engine.pull(state, now=2.0).directives
    assert [(d.action, d.origin) for d in directives] == [(Action.ARCHIVE, "moved")]
    assert state.written["fix-login"].retired is True
    engine.push(state)
    assert fake.calls == []
    assert fake.objects["tasks"][task_id]["content"] == "Fix login redirect"


def test_push_skips_a_card_deleted_in_todoist(engine, state, fake):
    engine.push(state)
    del fake.objects["tasks"][_task_id(state)]
    _report(state, Step.REVIEW, summary="PR open")
    fake.calls.clear()

    report = engine.push(state)

    assert (report.moved, report.updated, fake.calls) == ([], [], [])
    assert "fix-login" in state.queue  # kept until the pull retires the item


def test_workstream_routing(engine, layout, fake):
    state = LedgerState()
    _report(state, Step.QUEUED, item_id="draft-reply", workstream="admin")

    engine.push(state)

    task = fake.objects["tasks"][_task_id(state, "draft-reply")]
    assert task["section_id"] == layout.section_id("admin", Step.QUEUED)


def test_new_step_in_the_same_column_records_without_a_move(
    engine, state, fake, config, layout
):
    _report(state, Step.PLANNING)
    engine.push(state)
    fake.calls.clear()
    _report(state, Step.WORKING)

    report = engine.push(state)

    assert report.moved == []
    assert ("move", _task_id(state)) not in fake.calls
    assert _card(fake, config, layout, state).pushed == "working"


def test_blocked_sits_in_needs_you_with_the_blocked_label(engine, state, layout, fake):
    _report(state, Step.BLOCKED)
    engine.push(state)
    task = fake.objects["tasks"][_task_id(state)]
    assert task["section_id"] == layout.section_id("dev", Step.REVIEW)
    assert "blocked" in task["labels"]

    _report(state, Step.REVIEW)
    report = engine.push(state)

    assert report.moved == []
    assert report.updated == ["fix-login"]
    assert "blocked" not in task["labels"]


def test_done_cards_archive_after_a_day_and_stay_quiet(engine, state, fake):
    _report(state, Step.DONE)
    engine.push(state, now=1000.0)
    task_id = _task_id(state)

    assert engine.archive_done(state, now=1000.0 + DAY - 1).archived == []
    report = engine.archive_done(state, now=1000.0 + DAY)

    assert report.archived == ["fix-login"]
    assert fake.objects["tasks"][task_id]["checked"] is True
    assert state.written["fix-login"].retired is True
    assert engine.pull(state).directives == []


def test_human_drag_into_done_starts_the_clock_and_out_stops_it(
    engine, state, layout, fake, config
):
    engine.push(state, now=0.0)
    task_id = _task_id(state)
    fake.human_move(task_id, layout.section_id("dev", Step.DONE))
    engine.pull(state, now=50.0)
    assert _card(fake, config, layout, state).seen == remote.Seen(Step.DONE, 1, 50.0)

    fake.human_move(task_id, layout.section_id("dev", Step.WORKING))
    engine.pull(state, now=60.0)

    assert _card(fake, config, layout, state).seen.step is Step.WORKING
    assert engine.archive_done(state, now=60.0 + 2 * DAY).archived == []


def test_zero_hours_keeps_done_cards(fake, config, layout, state):
    from dataclasses import replace

    keep = BoardSync(fake, replace(config, done_archive_hours=0), layout)
    _report(state, Step.DONE)
    keep.push(state, now=0.0)

    assert keep.archive_done(state, now=10 * DAY).archived == []


def test_a_fresh_ledger_takes_its_cards_back_from_todoist(
    engine, state, layout, fake, config
):
    _report(state, session="s-1")
    engine.push(state)
    task_id = _task_id(state)
    fake.human_comment(task_id, "Old note, already handled")

    fresh = LedgerState()  # a new device, or a wiped ledger
    rebuilt = engine.pull(fresh)
    fake.human_move(task_id, layout.section_id("dev", Step.REVIEW))
    fake.human_comment(task_id, "New note")
    later = engine.pull(fresh)
    fresh.queue["fix-login"] = {"summary": "Still going."}
    fake.calls.clear()
    engine.push(fresh)

    assert rebuilt.directives == []
    assert fresh.written["fix-login"].task_id == task_id
    assert [d.action for d in later.directives] == [Action.MOVE, Action.STEER]
    assert later.directives[1].text == "New note"
    assert later.directives[1].meta["session"] == "s-1"
    assert fake.calls == [("update", task_id)]  # no duplicate card
    task = fake.objects["tasks"][task_id]
    assert task["description"].startswith("Still going.")
    assert task["content"] == "Fix login redirect"


def test_another_devices_cards_are_left_alone(engine, fake, config, layout):
    from dataclasses import replace

    laptop = BoardSync(fake, replace(config, device="Laptop"), layout)
    theirs = LedgerState()
    _report(theirs, device="Laptop")
    laptop.push(theirs)
    fake.human_comment(_task_id(theirs), "for the laptop agent")
    fake.calls.clear()

    mine = LedgerState()
    report = engine.pull(mine)
    engine.archive_done(mine, now=10 * DAY)

    assert report.directives == []
    assert mine.written == {}
    assert fake.calls == []


# -- writes reread the card: the pass's snapshot can go stale ------------------


def test_a_card_checked_off_after_the_pull_is_not_written(engine, state, fake):
    engine.push(state, now=0.0)
    task_id = _task_id(state)
    engine.pull(state, now=1.0)  # the snapshot the push reuses
    fake.human_complete(task_id)
    fake.calls.clear()

    _report(state, Step.REVIEW, title="Renamed")
    pushed = engine.push(state, now=2.0)

    assert (pushed.moved, pushed.updated, fake.calls) == ([], [], [])
    assert "fix-login" in state.queue  # kept until the next pull retires it
    directives = engine.pull(state, now=3.0).directives
    assert [(d.action, d.origin) for d in directives] == [(Action.ARCHIVE, "complete")]
    engine.push(state, now=4.0)
    assert fake.calls == [] and state.queue == {}


def test_a_card_moved_by_hand_after_the_pull_is_not_moved_back(
    engine, state, layout, fake
):
    engine.push(state, now=0.0)
    task_id = _task_id(state)
    engine.pull(state, now=1.0)
    blocked = layout.section_id("dev", Step.BLOCKED)
    fake.human_move(task_id, blocked)
    fake.calls.clear()

    _report(state, Step.REVIEW)
    pushed = engine.push(state, now=2.0)

    assert (pushed.moved, fake.calls) == ([], [])
    assert fake.objects["tasks"][task_id]["section_id"] == blocked
    moves = engine.pull(state, now=3.0).directives
    assert len(moves) == 1 and moves[0].directive_id.startswith("move:")
    assert "fix-login" in state.queue  # written after the pull has read the move


def test_a_done_card_moved_out_of_done_after_the_pull_is_not_archived(
    engine, state, layout, fake
):
    _report(state, Step.DONE)
    engine.push(state, now=0.0)
    task_id = _task_id(state)
    engine.pull(state, now=DAY)
    fake.human_move(task_id, layout.section_id("dev", Step.WORKING))
    fake.calls.clear()

    assert engine.archive_done(state, now=2 * DAY).archived == []
    assert fake.calls == []
    assert fake.objects["tasks"][task_id]["checked"] is False


def test_the_pull_does_not_write_a_card_checked_off_while_it_runs(
    engine, state, layout, fake, monkeypatch
):
    engine.push(state, now=0.0)
    task_id = _task_id(state)
    fake.human_move(task_id, layout.section_id("dev", Step.REVIEW))
    reads = fake.list_objects

    def check_off_mid_pull(kind, params=None):
        if kind == "comments":  # read after the snapshot, before the footer write
            fake.human_complete(task_id)
        return reads(kind, params)

    monkeypatch.setattr(fake, "list_objects", check_off_mid_pull)
    fake.calls.clear()
    engine.pull(state, now=1.0)

    assert ("update", task_id) not in fake.calls
