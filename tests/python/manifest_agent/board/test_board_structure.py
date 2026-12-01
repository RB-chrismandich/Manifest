"""Board layout planning, creation, idempotence, and scoping."""

from __future__ import annotations

import pytest

from manifest_agent.board.model import Step
from manifest_agent.board.structure import (
    LayoutMissing,
    apply_layout,
    load_layout,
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
    assert sum(entry.startswith("create section") for entry in planned) == streams * 6
    assert "create label 'agent'" in planned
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
        assert names == list(config.columns.values())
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
    blocked = layout.section_id("admin", Step.BLOCKED)
    del fake.objects["sections"][blocked]
    fake.calls.clear()

    assert plan_layout(fake, config) == ["create section Admin assistant/Blocked"]
    apply_layout(fake, config)
    assert fake.calls == [("create", "sections")]


def test_load_layout_refuses_a_missing_board(fake, config):
    with pytest.raises(LayoutMissing, match="manifest board setup --apply"):
        load_layout(fake, config)
