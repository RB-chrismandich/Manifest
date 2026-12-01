"""Push/pull behaviour of the board sync engine against a fake Todoist."""

from __future__ import annotations

import pytest

from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.model import Action, Step, WorkItem
from manifest_agent.board.sync import BoardSync, ScopeError


def _item(step=Step.WORKING, **overrides):
    fields = {
        "item_id": "fix-login",
        "title": "Fix login redirect",
        "workstream": "dev",
        "device": "Mac Studio",
        "harness": "Claude Code",
        "step": step,
        "summary": "Reproduced; writing the test.",
    }
    fields.update(overrides)
    return WorkItem(**fields)


@pytest.fixture
def engine(fake, config, layout):
    return BoardSync(fake, config, layout)


@pytest.fixture
def state():
    ledger_state = LedgerState()
    ledger_state.items["fix-login"] = _item()
    return ledger_state


def test_push_creates_a_labelled_card_in_the_right_column(engine, state, layout, fake):
    report = engine.push(state)

    assert report.created == ["fix-login"]
    task = fake.objects["tasks"][state.cards["fix-login"].task_id]
    assert task["project_id"] == layout.projects["dev"]
    assert task["section_id"] == layout.section_id("dev", Step.WORKING)
    assert task["labels"] == ["agent", "device-mac-studio", "harness-claude-code"]
    assert "manifest-item: fix-login" in task["description"]
    assert {"device-mac-studio", "harness-claude-code"} <= set(report.labels_created)


def test_second_push_without_changes_writes_nothing(engine, state, fake):
    engine.push(state)
    fake.calls.clear()

    report = engine.push(state)

    assert fake.calls == []
    assert (report.created, report.moved, report.updated) == ([], [], [])


def test_new_step_moves_the_card(engine, state, layout, fake):
    engine.push(state)
    state.items["fix-login"] = _item(Step.REVIEW, summary="PR open")

    report = engine.push(state)

    task = fake.objects["tasks"][state.cards["fix-login"].task_id]
    assert report.moved == ["fix-login"]
    assert task["section_id"] == layout.section_id("dev", Step.REVIEW)


def test_human_drag_becomes_a_directive_and_is_not_undone(engine, state, layout, fake):
    engine.push(state)
    task_id = state.cards["fix-login"].task_id
    fake.human_move(task_id, layout.section_id("dev", Step.DONE))

    report = engine.pull(state)
    engine.push(state)

    assert [d.action for d in report.directives] == [Action.MOVE_ON]
    assert report.directives[0].target_step is Step.DONE
    assert fake.objects["tasks"][task_id]["section_id"] == layout.section_id(
        "dev", Step.DONE
    )


def test_drag_back_from_review_asks_for_a_retry(engine, state, layout, fake):
    state.items["fix-login"] = _item(Step.REVIEW)
    engine.push(state)
    task_id = state.cards["fix-login"].task_id
    fake.human_move(task_id, layout.section_id("dev", Step.WORKING))

    assert [d.action for d in engine.pull(state).directives] == [Action.RETRY]


def test_comments_become_directives_once_and_bot_comments_are_ignored(
    engine, state, fake
):
    engine.push(state)
    card = state.cards["fix-login"]
    fake.human_comment(card.task_id, "/cancel wrong approach")
    fake.human_comment(card.task_id, "/review codex focus on the tests")
    fake.human_comment(card.task_id, "Use the staging creds, not prod")
    engine.comment(card, "pushed a fix", author="claude-code")

    first = engine.pull(state)
    second = engine.pull(state)

    actions = [(d.action, d.target_harness, d.text) for d in first.directives]
    assert actions == [
        (Action.CANCEL, None, "wrong approach"),
        (Action.PEER_REVIEW, "codex", "focus on the tests"),
        (Action.STEER, None, "Use the staging creds, not prod"),
    ]
    assert second.directives == []
    assert len(state.inbox) == 3


def test_completed_card_archives_once_and_is_then_left_alone(engine, state, fake):
    engine.push(state)
    card = state.cards["fix-login"]
    fake.human_complete(card.task_id)

    first = engine.pull(state)
    state.items["fix-login"] = _item(Step.DONE)
    fake.calls.clear()
    engine.push(state)
    second = engine.pull(state)

    assert [d.action for d in first.directives] == [Action.ARCHIVE]
    assert first.directives[0].origin == "complete"
    assert card.completed is True
    assert second.directives == []
    assert fake.calls == []


def test_deleted_card_archives(engine, state, fake):
    engine.push(state)
    del fake.objects["tasks"][state.cards["fix-login"].task_id]

    directive = engine.pull(state).directives[0]

    assert (directive.action, directive.origin) == (Action.ARCHIVE, "delete")


def test_card_moved_out_in_todoist_is_retired_and_never_written(
    engine, state, layout, fake
):
    """The live project decides scope, not the ledger's cached project."""
    state.items["fix-login"] = _item(Step.DONE)
    engine.push(state, now=0.0)
    card = state.cards["fix-login"]
    outside = fake.find("projects", name="Home & Family")[0]["id"]
    fake.objects["tasks"][card.task_id]["project_id"] = outside  # remote move only
    assert card.project_id == layout.projects["dev"]
    fake.calls.clear()

    state.items["fix-login"] = _item(Step.REVIEW, title="Renamed")
    pushed = engine.push(state, now=1.0)
    archived = engine.archive_done(state, now=10 * DAY)
    with pytest.raises(ScopeError):
        engine.comment(card, "late note", author="claude-code")

    assert (pushed.moved, pushed.updated, archived.archived) == ([], [], [])
    assert fake.calls == []
    directives = engine.pull(state, now=2.0).directives
    assert [(d.action, d.origin) for d in directives] == [(Action.ARCHIVE, "moved")]
    assert card.completed is True
    assert card.project_id == outside
    engine.push(state)
    assert fake.calls == []
    assert fake.objects["tasks"][card.task_id]["content"] == "Fix login redirect"


def test_push_skips_a_card_deleted_in_todoist(engine, state, fake):
    engine.push(state)
    del fake.objects["tasks"][state.cards["fix-login"].task_id]
    state.items["fix-login"] = _item(Step.REVIEW, summary="PR open")
    fake.calls.clear()

    report = engine.push(state)

    assert (report.moved, report.updated, fake.calls) == ([], [], [])


def test_workstream_routing(engine, layout, fake):
    state = LedgerState()
    state.items["draft-reply"] = _item(
        item_id="draft-reply", workstream="admin", step=Step.QUEUED
    )

    engine.push(state)

    task = fake.objects["tasks"][state.cards["draft-reply"].task_id]
    assert task["section_id"] == layout.section_id("admin", Step.QUEUED)


def test_new_step_in_the_same_column_records_without_a_move(engine, state, fake):
    state.items["fix-login"] = _item(Step.PLANNING)
    engine.push(state)
    fake.calls.clear()
    state.items["fix-login"] = _item(Step.WORKING)

    report = engine.push(state)

    assert report.moved == []
    assert ("move", state.cards["fix-login"].task_id) not in fake.calls
    assert state.cards["fix-login"].pushed_step == "working"


def test_blocked_sits_in_needs_you_with_the_blocked_label(engine, state, layout, fake):
    state.items["fix-login"] = _item(Step.BLOCKED)
    engine.push(state)
    task = fake.objects["tasks"][state.cards["fix-login"].task_id]
    assert task["section_id"] == layout.section_id("dev", Step.REVIEW)
    assert "blocked" in task["labels"]

    state.items["fix-login"] = _item(Step.REVIEW)
    report = engine.push(state)

    assert report.moved == []
    assert report.updated == ["fix-login"]
    assert "blocked" not in task["labels"]


DAY = 24 * 3600


def test_done_cards_archive_after_a_day_and_stay_quiet(engine, state, fake):
    state.items["fix-login"] = _item(Step.DONE)
    engine.push(state, now=1000.0)
    card = state.cards["fix-login"]

    assert engine.archive_done(state, now=1000.0 + DAY - 1).archived == []
    report = engine.archive_done(state, now=1000.0 + DAY)

    assert report.archived == ["fix-login"]
    assert fake.objects["tasks"][card.task_id]["checked"] is True
    assert card.completed is True
    assert engine.pull(state).directives == []


def test_human_drag_into_done_starts_the_clock_and_out_stops_it(
    engine, state, layout, fake
):
    engine.push(state, now=0.0)
    card = state.cards["fix-login"]
    fake.human_move(card.task_id, layout.section_id("dev", Step.DONE))
    engine.pull(state, now=50.0)
    assert card.done_since == 50.0

    fake.human_move(card.task_id, layout.section_id("dev", Step.WORKING))
    engine.pull(state, now=60.0)

    assert card.done_since is None
    assert engine.archive_done(state, now=60.0 + 2 * DAY).archived == []


def test_zero_hours_keeps_done_cards(fake, config, layout, state):
    from dataclasses import replace

    keep = BoardSync(fake, replace(config, done_archive_hours=0), layout)
    state.items["fix-login"] = _item(Step.DONE)
    keep.push(state, now=0.0)

    assert keep.archive_done(state, now=10 * DAY).archived == []
