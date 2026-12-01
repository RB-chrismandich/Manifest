"""Board layout planning, creation, idempotence, and scoping."""

from __future__ import annotations

import pytest

from manifest_agent.board.model import Step
from manifest_agent.board.structure import (
    LayoutMissing,
    apply_layout,
    ensure_filter,
    load_layout,
    plan_filter,
    plan_layout,
)


def test_plan_on_empty_account_lists_everything_and_writes_nothing(fake, config):
    planned = plan_layout(fake, config)

    assert planned[0] == "create project 'Agents'"
    streams = len(config.workstreams)
    assert streams == 8
    assert (
        sum(entry.startswith("create project Agents/") for entry in planned) == streams
    )
    assert config.column_names() == ["Up next", "Working", "Needs you", "Done"]
    assert sum(entry.startswith("create section") for entry in planned) == streams * 4
    assert "create label 'agent'" in planned
    assert "create label 'could-agent'" in planned
    assert fake.calls == []


def test_apply_builds_board_projects_under_root_only(fake, config):
    layout = apply_layout(fake, config)

    root = fake.objects["projects"][layout.root_id]
    assert root["name"] == "Agents"
    for stream in config.workstreams:
        project = fake.objects["projects"][layout.projects[stream.key]]
        assert project["parent_id"] == layout.root_id
        assert project["view_style"] == "board"
        names = [s["name"] for s in fake.find("sections", project_id=project["id"])]
        assert names == config.column_names()
    decoy = fake.find("projects", name="Dev fleet", parent_id=None)[0]
    assert decoy["id"] not in layout.project_ids()


def test_apply_is_idempotent(fake, config):
    apply_layout(fake, config)
    fake.calls.clear()

    assert plan_layout(fake, config) == []
    again = apply_layout(fake, config)
    assert fake.calls == []
    assert again.section_id("dev", Step.REVIEW)


def test_partial_board_only_creates_the_missing_column(fake, config):
    layout = apply_layout(fake, config)
    needs_you = layout.section_id("admin", Step.REVIEW)
    del fake.objects["sections"][needs_you]
    fake.calls.clear()

    assert plan_layout(fake, config) == ["create section Admin assistant/Needs you"]
    apply_layout(fake, config)
    assert fake.calls == [("create", "sections")]


def test_load_layout_refuses_a_missing_board(fake, config):
    with pytest.raises(LayoutMissing, match="manifest board setup --apply"):
        load_layout(fake, config)


def test_steps_that_share_a_column_share_its_section(layout):
    assert layout.section_id("dev", Step.PLANNING) == layout.section_id(
        "dev", Step.WORKING
    )
    needs_you = layout.section_id("dev", Step.BLOCKED)
    assert needs_you == layout.section_id("dev", Step.REVIEW)
    assert layout.step_of(needs_you) is Step.REVIEW
    assert layout.step_of(layout.section_id("dev", Step.PLANNING)) is Step.WORKING


def test_needs_you_filter_is_planned_then_created_once(fake, config):
    planned = plan_filter(fake, config)

    query = "(##Agents & /Needs you) | @could-agent"
    assert planned == [f"create filter 'Agents: Needs you' ({query})"]
    assert fake.calls == []
    assert ensure_filter(fake, config) is True
    assert fake.find("filters", name="Agents: Needs you")[0]["query"] == query
    assert ensure_filter(fake, config) is False
    assert plan_filter(fake, config) == []


def test_a_missing_filter_never_blocks_loading_the_board(fake, config):
    apply_layout(fake, config)

    assert load_layout(fake, config).project_ids()
