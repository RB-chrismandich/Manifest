"""GTD handoff of recurring tasks: one occurrence per handoff."""

from __future__ import annotations

import pytest

from manifest_agent.board.model import Step
from tests.python.manifest_agent.board._handoff import (
    card_of,
    checked_off_in_done,
    comments,
    cycle,
    fail_completing,
    gtd_task,
)


def test_a_recurring_task_is_closed_once_per_handoff(parts, fake, home):
    handoff, engine, state = parts
    task = gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    state.queue[item_id] = {"step": Step.DONE.value}

    assert cycle(handoff, engine, state).gtd_closed == [item_id]
    for _ in range(3):
        assert cycle(handoff, engine, state, now=10.0**6).gtd_closed == []

    assert fake.calls.count(("complete", task["id"])) == 1
    assert task["due"]["date"] == "2026-12-04+" and task["checked"] is False
    assert task["labels"] == ["next"]  # handed back: agent and waiting are off
    assert comments(fake, task["id"])[-1].startswith("[manifest] handoff done: ")
    assert state.written[item_id].retired  # the Done card still archives


def test_labelling_a_settled_recurring_task_again_is_a_new_handoff(parts, fake, home):
    handoff, engine, state = parts
    task = gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    state.queue[item_id] = {"step": Step.DONE.value}
    cycle(handoff, engine, state)  # occurrence closed; the Done card stays
    old_card = state.written[item_id].task_id
    assert fake.objects["tasks"][old_card]["checked"] is False

    task["labels"] = ["next", "agent"]  # hand the next occurrence over
    report = cycle(handoff, engine, state)

    assert report.handed_off == [item_id]
    assert "agent" in task["labels"] and "waiting" in task["labels"]
    assert fake.objects["tasks"][old_card]["checked"] is True  # tidied away
    new_card = state.written[item_id].task_id
    assert new_card != old_card
    assert card_of(fake, handoff.config, handoff.layout, state, item_id).step == (
        Step.QUEUED.value
    )
    assert fake.calls.count(("complete", task["id"])) == 1


def test_a_failed_occurrence_close_keeps_its_done_card_for_the_retry(
    parts, fake, home, monkeypatch
):
    handoff, engine, state = parts
    task = gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    state.queue[item_id] = {"step": Step.DONE.value}
    real = fail_completing(fake, monkeypatch, task["id"])
    with pytest.raises(RuntimeError):
        cycle(handoff, engine, state)
    monkeypatch.setattr(fake, "set_task_completed", real)

    report = cycle(handoff, engine, state, now=10.0**6)  # the card is old enough

    assert report.gtd_closed == [item_id]
    assert fake.calls.count(("complete", task["id"])) == 1
    assert task["due"]["date"] == "2026-12-04+" and task["labels"] == ["next"]


def test_a_failed_close_after_a_done_card_was_checked_off_is_retried(
    parts, fake, home, layout, monkeypatch
):
    handoff, engine, state = parts
    task = gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    item_id = checked_off_in_done(parts, fake, layout, task)
    real = fail_completing(fake, monkeypatch, task["id"])
    with pytest.raises(RuntimeError):
        cycle(handoff, engine, state)
    assert task["labels"] == ["next"]  # the labels came off before the failure
    monkeypatch.setattr(fake, "set_task_completed", real)

    report = cycle(handoff, engine, state)

    assert report.gtd_closed == [item_id] and report.gtd_returned == []
    assert fake.calls.count(("complete", task["id"])) == 1
    assert task["due"]["date"] == "2026-12-04+" and task["labels"] == ["next"]
    assert state.written[item_id].closing == ""
    again = cycle(handoff, engine, state)
    assert (again.gtd_closed, again.gtd_returned) == ([], [])
    assert fake.calls.count(("complete", task["id"])) == 1


def test_a_closing_mark_is_dropped_once_the_occurrence_moved_on(
    parts, fake, home, layout
):
    handoff, engine, state = parts
    task = gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    item_id = checked_off_in_done(parts, fake, layout, task)
    cycle(handoff, engine, state)  # closes the occurrence; the due moves on
    state.written[item_id].closing = "2026-12-04"  # as if left by a lost reply

    cycle(handoff, engine, state)

    assert state.written[item_id].closing == ""
    assert fake.calls.count(("complete", task["id"])) == 1
    assert task["due"]["date"] == "2026-12-04+"


@pytest.mark.parametrize("recurring", [False, True])
def test_a_done_card_checked_off_before_the_sync_closes_your_task(
    parts, fake, home, layout, recurring
):
    handoff, engine, state = parts
    task = gtd_task(fake, home)
    if recurring:
        task["due"] = {"date": "2026-12-04", "is_recurring": True}
    item_id = checked_off_in_done(parts, fake, layout, task)

    report = cycle(handoff, engine, state)

    assert report.gtd_closed == [item_id] and report.gtd_returned == []
    assert fake.calls.count(("complete", task["id"])) == 1
    if recurring:
        assert task["due"]["date"] == "2026-12-04+" and task["labels"] == ["next"]
    else:
        assert task["checked"] is True
    assert not any("returned" in c for c in comments(fake, task["id"]))
    again = cycle(handoff, engine, state)
    assert (again.gtd_closed, again.gtd_returned) == ([], [])


def test_checking_off_the_occurrence_yourself_ends_its_handoff(parts, fake, home):
    handoff, engine, state = parts
    task = gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    card_id = state.written[item_id].task_id
    assert comments(fake, task["id"])[0].startswith(
        f"[manifest] handoff: {item_id} is on the agent board"
        " for the occurrence due 2026-12-04 ·"
    )
    task["due"] = {"date": "2026-12-11", "is_recurring": True}  # you checked it off

    report = cycle(handoff, engine, state)

    assert report.gtd_returned == [item_id] and report.gtd_closed == []
    assert fake.objects["tasks"][card_id]["checked"] is True
    assert task["labels"] == ["next"] and task["due"]["date"] == "2026-12-11"
    assert ("complete", task["id"]) not in fake.calls
    assert "returned: you checked off" in comments(fake, task["id"])[-1]
    again = cycle(handoff, engine, state)
    assert (again.handed_off, again.gtd_closed, again.gtd_returned) == ([], [], [])


def test_a_card_finished_after_you_closed_its_occurrence_spares_the_next(
    parts, fake, layout, home
):
    handoff, engine, state = parts
    task = gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    item_id = checked_off_in_done(parts, fake, layout, task)
    task["due"] = {"date": "2026-12-11", "is_recurring": True}  # you checked it off

    report = cycle(handoff, engine, state)

    assert report.gtd_returned == [item_id] and report.gtd_closed == []
    assert ("complete", task["id"]) not in fake.calls
    assert task["labels"] == ["next"] and task["due"]["date"] == "2026-12-11"
