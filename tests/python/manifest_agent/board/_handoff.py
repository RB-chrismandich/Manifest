"""Helpers shared by the GTD handoff tests."""

from __future__ import annotations

from manifest_agent.board import remote
from manifest_agent.board.model import Step


def gtd_task(fake, project_id, labels=("next", "agent"), content="Order school photos"):
    return fake.seed(
        "tasks",
        content=content,
        description="Deadline is Friday.",
        project_id=project_id,
        labels=list(labels),
        checked=False,
    )


def card_of(fake, config, layout, state, item_id):
    task = fake.objects["tasks"][state.written[item_id].task_id]
    return remote.to_card(task, config, layout)


def comments(fake, task_id):
    return [c["content"] for c in fake.find("comments", task_id=task_id)]


def cycle(handoff, engine, state, now=0.0):
    report = handoff.intake(state)
    engine.push(state, report, now=now)
    engine.pull(state, report, now=now)
    engine.archive_done(state, report, now=now)
    return handoff.reconcile(state, report, now=now)


def fail_completing(fake, monkeypatch, task_id):
    """Make checking off ``task_id`` fail; returns the real method."""
    real = fake.set_task_completed

    def flaky(target, completed):
        if target == task_id:
            raise RuntimeError("Todoist is unavailable")
        real(target, completed)

    monkeypatch.setattr(fake, "set_task_completed", flaky)
    return real


def checked_off_in_done(parts, fake, layout, task):
    """Hand ``task`` over, then move its card to Done and check it off."""
    handoff, engine, state = parts
    cycle(handoff, engine, state)
    item_id = f"gtd-{task['id']}"
    card_id = state.written[item_id].task_id
    fake.human_move(card_id, layout.section_id("family", Step.DONE))
    fake.human_complete(card_id)
    return item_id
