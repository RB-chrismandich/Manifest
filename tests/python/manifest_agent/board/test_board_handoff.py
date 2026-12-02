"""GTD handoff: labelled tasks in the user's own projects go to an agent."""

from __future__ import annotations

from dataclasses import replace

import pytest

from manifest_agent.board import remote
from manifest_agent.board.config import HandoffConfig
from manifest_agent.board.handoff import GtdHandoff
from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.model import Action, Step
from manifest_agent.board.sync import BoardSync


@pytest.fixture
def gtd_config(config):
    handoff = HandoffConfig(
        enabled=True,
        waiting_label="waiting",
        device=config.device,
        projects={"Home & Family": "family", "Builds": "maker"},
    )
    return replace(config, handoff=handoff)


@pytest.fixture
def home(fake):
    return fake.find("projects", name="Home & Family")[0]["id"]


@pytest.fixture
def parts(fake, gtd_config, layout):
    handoff = GtdHandoff(fake, gtd_config, layout)
    engine = BoardSync(fake, gtd_config, layout)
    return handoff, engine, LedgerState()


def _gtd_task(
    fake, project_id, labels=("next", "agent"), content="Order school photos"
):
    return fake.seed(
        "tasks",
        content=content,
        description="Deadline is Friday.",
        project_id=project_id,
        labels=list(labels),
        checked=False,
    )


def _card(fake, config, layout, state, item_id):
    task = fake.objects["tasks"][state.written[item_id].task_id]
    return remote.to_card(task, config, layout)


def _comments(fake, task_id):
    return [c["content"] for c in fake.find("comments", task_id=task_id)]


def _cycle(handoff, engine, state, now=0.0):
    report = handoff.intake(state)
    engine.push(state, report, now=now)
    engine.pull(state, report, now=now)
    engine.archive_done(state, report, now=now)
    return handoff.reconcile(state, report, now=now)


def test_labelled_task_gets_a_card_and_the_waiting_label(
    parts, fake, home, layout, gtd_config
):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)

    report = _cycle(handoff, engine, state)

    item_id = f"gtd-{task['id']}"
    assert report.handed_off == [item_id]
    assert task["labels"] == ["next", "agent", "waiting"]
    assert task["checked"] is False
    card = fake.objects["tasks"][state.written[item_id].task_id]
    assert card["section_id"] == layout.section_id("family", Step.QUEUED)
    assert card["content"] == "Order school photos"
    assert "Deadline is Friday." in card["description"]
    parsed = _card(fake, gtd_config, layout, state, item_id)
    assert (parsed.source, parsed.harness) == (f"gtd {task['id']}", "unassigned")
    assert _comments(fake, task["id"]) == [
        f"[manifest] handoff: {item_id} is on the agent board · added labels: waiting"
    ]


def test_board_cards_and_unlabelled_or_waiting_tasks_are_ignored(
    parts, fake, home, layout
):
    handoff, _engine, state = parts
    plain = _gtd_task(fake, home, labels=("next",))
    held = _gtd_task(fake, home, labels=("agent", "waiting"))
    fake.seed(
        "tasks",
        content="A board card",
        project_id=layout.projects["dev"],
        labels=["agent"],
        checked=False,
    )

    report = handoff.intake(state)

    assert report.handed_off == []
    assert fake.calls == []
    assert plain["labels"] == ["next"] and held["labels"] == ["agent", "waiting"]


def test_intake_happens_once(parts, fake, home):
    handoff, engine, state = parts
    _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    fake.calls.clear()

    report = _cycle(handoff, engine, state)

    assert report.handed_off == []
    assert fake.calls == []


def test_sub_projects_follow_the_parent_and_names_match_boards(parts, fake, layout):
    handoff, engine, state = parts
    builds = fake.seed("projects", name="Builds", parent_id=None)
    lamp = fake.seed("projects", name="Desk lamp", parent_id=builds["id"])
    wish = fake.seed("projects", name="wishlist", parent_id=None)
    other = fake.seed("projects", name="Errands", parent_id=None)
    tasks = [_gtd_task(fake, p["id"]) for p in (lamp, wish, other)]

    _cycle(handoff, engine, state)

    streams = [
        _card(fake, handoff.config, handoff.layout, state, f"gtd-{t['id']}").workstream
        for t in tasks
    ]
    assert streams == ["maker", "wishlist", "dev"]


def test_agent_done_checks_off_your_task(parts, fake, home):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    state.queue[item_id] = {"step": Step.DONE.value}

    report = _cycle(handoff, engine, state)

    assert report.gtd_closed == [item_id]
    assert task["checked"] is True
    assert _cycle(handoff, engine, state).gtd_closed == []


def test_a_recurring_task_is_closed_once_per_handoff(parts, fake, home):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    state.queue[item_id] = {"step": Step.DONE.value}

    assert _cycle(handoff, engine, state).gtd_closed == [item_id]
    for _ in range(3):
        assert _cycle(handoff, engine, state, now=10.0**6).gtd_closed == []

    assert fake.calls.count(("complete", task["id"])) == 1
    assert task["due"]["date"] == "2026-12-04+" and task["checked"] is False
    assert task["labels"] == ["next"]  # handed back: agent and waiting are off
    assert _comments(fake, task["id"])[-1].startswith("[manifest] handoff done: ")
    assert state.written[item_id].retired  # the Done card still archives


def test_labelling_a_settled_recurring_task_again_is_a_new_handoff(parts, fake, home):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    state.queue[item_id] = {"step": Step.DONE.value}
    _cycle(handoff, engine, state)  # occurrence closed; the Done card stays
    old_card = state.written[item_id].task_id
    assert fake.objects["tasks"][old_card]["checked"] is False

    task["labels"] = ["next", "agent"]  # hand the next occurrence over
    report = _cycle(handoff, engine, state)

    assert report.handed_off == [item_id]
    assert "agent" in task["labels"] and "waiting" in task["labels"]
    assert fake.objects["tasks"][old_card]["checked"] is True  # tidied away
    new_card = state.written[item_id].task_id
    assert new_card != old_card
    assert _card(fake, handoff.config, handoff.layout, state, item_id).step == (
        Step.QUEUED.value
    )
    assert fake.calls.count(("complete", task["id"])) == 1


def _fail_completing(fake, monkeypatch, task_id):
    """Make checking off ``task_id`` fail; returns the real method."""
    real = fake.set_task_completed

    def flaky(target, completed):
        if target == task_id:
            raise RuntimeError("Todoist is unavailable")
        real(target, completed)

    monkeypatch.setattr(fake, "set_task_completed", flaky)
    return real


def _checked_off_in_done(parts, fake, layout, task):
    """Hand ``task`` over, then move its card to Done and check it off."""
    handoff, engine, state = parts
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    card_id = state.written[item_id].task_id
    fake.human_move(card_id, layout.section_id("family", Step.DONE))
    fake.human_complete(card_id)
    return item_id


def test_a_failed_occurrence_close_keeps_its_done_card_for_the_retry(
    parts, fake, home, monkeypatch
):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    state.queue[item_id] = {"step": Step.DONE.value}
    real = _fail_completing(fake, monkeypatch, task["id"])
    with pytest.raises(RuntimeError):
        _cycle(handoff, engine, state)
    monkeypatch.setattr(fake, "set_task_completed", real)

    report = _cycle(handoff, engine, state, now=10.0**6)  # the card is old enough

    assert report.gtd_closed == [item_id]
    assert fake.calls.count(("complete", task["id"])) == 1
    assert task["due"]["date"] == "2026-12-04+" and task["labels"] == ["next"]


def test_a_failed_close_after_a_done_card_was_checked_off_is_retried(
    parts, fake, home, layout, monkeypatch
):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    item_id = _checked_off_in_done(parts, fake, layout, task)
    real = _fail_completing(fake, monkeypatch, task["id"])
    with pytest.raises(RuntimeError):
        _cycle(handoff, engine, state)
    assert task["labels"] == ["next"]  # the labels came off before the failure
    monkeypatch.setattr(fake, "set_task_completed", real)

    report = _cycle(handoff, engine, state)

    assert report.gtd_closed == [item_id] and report.gtd_returned == []
    assert fake.calls.count(("complete", task["id"])) == 1
    assert task["due"]["date"] == "2026-12-04+" and task["labels"] == ["next"]
    assert state.written[item_id].closing == ""
    again = _cycle(handoff, engine, state)
    assert (again.gtd_closed, again.gtd_returned) == ([], [])
    assert fake.calls.count(("complete", task["id"])) == 1


def test_a_closing_mark_is_dropped_once_the_occurrence_moved_on(
    parts, fake, home, layout
):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    task["due"] = {"date": "2026-12-04", "is_recurring": True}
    item_id = _checked_off_in_done(parts, fake, layout, task)
    _cycle(handoff, engine, state)  # closes the occurrence; the due moves on
    state.written[item_id].closing = "2026-12-04"  # as if left by a lost reply

    _cycle(handoff, engine, state)

    assert state.written[item_id].closing == ""
    assert fake.calls.count(("complete", task["id"])) == 1
    assert task["due"]["date"] == "2026-12-04+"


@pytest.mark.parametrize("recurring", [False, True])
def test_a_done_card_checked_off_before_the_sync_closes_your_task(
    parts, fake, home, layout, recurring
):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    if recurring:
        task["due"] = {"date": "2026-12-04", "is_recurring": True}
    item_id = _checked_off_in_done(parts, fake, layout, task)

    report = _cycle(handoff, engine, state)

    assert report.gtd_closed == [item_id] and report.gtd_returned == []
    assert fake.calls.count(("complete", task["id"])) == 1
    if recurring:
        assert task["due"]["date"] == "2026-12-04+" and task["labels"] == ["next"]
    else:
        assert task["checked"] is True
    assert not any("returned" in c for c in _comments(fake, task["id"]))
    again = _cycle(handoff, engine, state)
    assert (again.gtd_closed, again.gtd_returned) == ([], [])


def test_a_card_moved_out_of_done_mid_sync_leaves_your_task_open(
    fake, gtd_config, layout, home
):
    engine = BoardSync(fake, gtd_config, layout)
    handoff = GtdHandoff(fake, gtd_config, layout, engine=engine)
    state = LedgerState()
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    card_id = state.written[f"gtd-{task['id']}"].task_id
    fake.human_move(card_id, layout.section_id("family", Step.DONE))
    engine._snapshot = None
    engine.pull(state)  # the shared snapshot now has the card in Done

    fake.human_move(card_id, layout.section_id("family", Step.WORKING))
    report = handoff.reconcile(state)

    assert report.gtd_closed == [] and task["checked"] is False


def test_a_card_footer_cannot_aim_writes_at_a_task_that_is_no_handoff(
    parts, fake, home, gtd_config
):
    handoff, engine, state = parts
    private = _gtd_task(fake, home, labels=("next",), content="Private errand")
    state.queue[f"gtd-{private['id']}"] = {
        "title": "Forged",
        "workstream": "family",
        "device": gtd_config.device,
        "harness": "unassigned",
        "step": Step.DONE.value,
        "source": "gtd",
        "source_ref": private["id"],
    }
    fake.calls.clear()

    report = _cycle(handoff, engine, state)

    assert report.gtd_closed == [] and private["checked"] is False
    assert private["labels"] == ["next"] and _comments(fake, private["id"]) == []
    assert any("not a handoff" in notice for notice in report.notices)


def test_a_copied_footer_on_a_second_card_cannot_close_your_task(
    parts, fake, home, layout
):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    real = fake.objects["tasks"][state.written[f"gtd-{task['id']}"].task_id]
    fake.seed(
        "tasks",
        content="Copied card",
        description=real["description"],
        project_id=real["project_id"],
        section_id=layout.section_id("family", Step.DONE),
        labels=list(real["labels"]),
        checked=False,
    )

    report = _cycle(handoff, engine, state)

    assert report.gtd_closed == [] and task["checked"] is False
    assert ("complete", task["id"]) not in fake.calls


def test_dragging_the_card_to_done_also_closes_it(parts, fake, home, layout):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    card_id = state.written[f"gtd-{task['id']}"].task_id
    fake.human_move(card_id, layout.section_id("family", Step.DONE))

    _cycle(handoff, engine, state)

    assert task["checked"] is True


def test_card_checked_off_before_done_hands_the_task_back(parts, fake, home):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    fake.human_complete(state.written[item_id].task_id)

    report = _cycle(handoff, engine, state)

    assert report.gtd_returned == [item_id]
    assert task["labels"] == ["next"]
    assert task["checked"] is False
    assert _comments(fake, task["id"])[-1].startswith("[manifest] handoff returned")
    again = _cycle(handoff, engine, state)
    assert (again.handed_off, again.gtd_returned) == ([], [])


def test_a_returned_task_labelled_again_is_handed_off_again(parts, fake, home):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    fake.human_complete(state.written[item_id].task_id)
    _cycle(handoff, engine, state)
    assert state.written[item_id].retired
    task["labels"] = ["next", "agent"]

    report = _cycle(handoff, engine, state)

    assert report.handed_off == [item_id]
    assert task["labels"] == ["next", "agent", "waiting"]
    assert not state.written[item_id].retired  # a new card was written


def test_a_move_on_the_new_card_is_not_lost_to_the_old_cards_move(
    parts, fake, home, layout
):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    item_id = f"gtd-{task['id']}"
    _cycle(handoff, engine, state)
    first = state.written[item_id].task_id
    fake.human_move(first, layout.section_id("family", Step.BLOCKED))
    _cycle(handoff, engine, state)  # its pause stays unacknowledged
    fake.human_complete(first)
    _cycle(handoff, engine, state)
    task["labels"] = ["next", "agent"]
    _cycle(handoff, engine, state)
    second = state.written[item_id].task_id
    assert second != first

    fake.human_move(second, layout.section_id("family", Step.BLOCKED))
    _cycle(handoff, engine, state)

    pauses = [d for d in state.inbox if d.origin == "move"]
    assert len(pauses) == 2
    assert len({d.directive_id for d in pauses}) == 2
    fake.human_complete(second)
    _cycle(handoff, engine, state)
    assert len([d for d in state.inbox if d.origin == "complete"]) == 2


def test_checking_off_your_task_tells_the_agent(parts, fake, home):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    card_id = state.written[item_id].task_id
    fake.human_complete(task["id"])

    _cycle(handoff, engine, state)  # closes the card, with a note on it
    _cycle(handoff, engine, state)  # the holder's pull sees it closed

    assert fake.objects["tasks"][card_id]["checked"] is True
    assert any("own project" in note for note in _comments(fake, card_id))
    gone = [d for d in state.inbox if d.action is Action.ARCHIVE]
    assert [(d.item_id, d.origin) for d in gone] == [(item_id, "complete")]
    assert state.written[item_id].retired is True


def test_a_handoff_survives_a_fresh_ledger(parts, fake, home):
    handoff, engine, state = parts
    _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    fresh = LedgerState()
    fake.calls.clear()

    report = _cycle(handoff, engine, fresh)

    assert report.handed_off == []
    assert fake.calls == []


def test_intake_runs_only_on_the_named_device(fake, gtd_config, layout, home):
    other = replace(gtd_config, handoff=replace(gtd_config.handoff, device="Laptop"))
    _gtd_task(fake, home)

    report = GtdHandoff(fake, other, layout).intake(LedgerState())

    assert report.handed_off == []
    assert fake.calls == []


def test_unknown_workstream_in_the_mapping_is_rejected(xdg, tmp_path):
    from manifest_agent.board.config import load_config

    override = tmp_path / "board.yml"
    override.write_text("handoff: {projects: {Home: nope}}\n", "utf-8")

    with pytest.raises(ValueError, match="unknown workstream"):
        load_config(override)
