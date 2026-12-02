"""Releasing a claimed card, and what the intake device keeps after it."""

from __future__ import annotations

import json

from tests.python.manifest_agent.board.test_board_control import (  # noqa: F401
    INTAKE,
    _handoff,
    on,
    run,
)


def test_a_handoff_released_then_checked_off_in_done_closes_your_task(
    run,  # noqa: F811
    fake,
    on,  # noqa: F811
):
    task, card = _handoff(run, fake, on)
    item_id = f"gtd-{task['id']}"
    run("claim", card["id"], "--harness", "codex", "--session", "cx")
    run("release", card["id"])  # back to the intake device, which still owns it
    done = fake.find("sections", name="Done", project_id=card["project_id"])[0]
    fake.human_move(card["id"], done["id"])
    fake.human_complete(card["id"])  # finished before the next sync

    out = json.loads(run("sync", "--json"))

    assert out["gtd_closed"] == [item_id] and out["gtd_returned"] == []
    assert fake.objects["tasks"][task["id"]]["checked"] is True
