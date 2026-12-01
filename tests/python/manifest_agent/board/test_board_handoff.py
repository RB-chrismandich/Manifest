"""GTD handoff: labelled tasks in the user's own projects go to an agent."""

from __future__ import annotations

from dataclasses import replace

import pytest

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


def _cycle(handoff, engine, state, now=0.0):
    report = handoff.intake(state)
    engine.push(state, report, now=now)
    engine.pull(state, report, now=now)
    engine.archive_done(state, report, now=now)
    return handoff.reconcile(state, report, now=now)


def test_labelled_task_gets_a_card_and_the_waiting_label(parts, fake, home, layout):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)

    report = _cycle(handoff, engine, state)

    item_id = f"gtd-{task['id']}"
    assert report.handed_off == [item_id]
    assert task["labels"] == ["next", "agent", "waiting"]
    assert task["checked"] is False
    card = fake.objects["tasks"][state.cards[item_id].task_id]
    assert card["section_id"] == layout.section_id("family", Step.QUEUED)
    assert card["content"] == "Order school photos"
    assert "Deadline is Friday." in card["description"]
    assert state.items[item_id].source == "gtd"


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

    streams = [state.items[f"gtd-{t['id']}"].workstream for t in tasks]
    assert streams == ["maker", "wishlist", "dev"]


def test_agent_done_checks_off_your_task(parts, fake, home):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    state.items[item_id] = replace(state.items[item_id], step=Step.DONE)

    report = _cycle(handoff, engine, state)

    assert report.gtd_closed == [item_id]
    assert task["checked"] is True
    assert state.handoffs[item_id].status == "closed"


def test_dragging_the_card_to_done_also_closes_it(parts, fake, home, layout):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    card = state.cards[f"gtd-{task['id']}"]
    fake.human_move(card.task_id, layout.section_id("family", Step.DONE))

    _cycle(handoff, engine, state)

    assert task["checked"] is True


def test_card_checked_off_before_done_hands_the_task_back(parts, fake, home):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    fake.human_complete(state.cards[item_id].task_id)

    report = _cycle(handoff, engine, state)

    assert report.gtd_returned == [item_id]
    assert task["labels"] == ["next"]
    assert task["checked"] is False
    assert _cycle(handoff, engine, state).handed_off == []


def test_checking_off_your_task_tells_the_agent(parts, fake, home):
    handoff, engine, state = parts
    task = _gtd_task(fake, home)
    _cycle(handoff, engine, state)
    fake.human_complete(task["id"])

    _cycle(handoff, engine, state)

    gone = [d for d in state.inbox if d.origin == "gtd"]
    assert [(d.item_id, d.action) for d in gone] == [
        (f"gtd-{task['id']}", Action.ARCHIVE)
    ]
    assert state.handoffs[f"gtd-{task['id']}"].status == "gone"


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
