"""``manifest board``: the Todoist kanban surface for agent work."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import click

from manifest_agent.board.config import BoardConfig, load_config
from manifest_agent.board.dryrun import DryRunClient
from manifest_agent.board.handoff import GtdHandoff
from manifest_agent.board.ledger import Ledger, LedgerState
from manifest_agent.board.model import Action, Directive, Step, WorkItem
from manifest_agent.board.sources import import_delegate_jobs
from manifest_agent.board.structure import (
    Layout,
    LayoutMissing,
    apply_layout,
    ensure_filter,
    load_layout,
    plan_filter,
    plan_layout,
)
from manifest_agent.board.sync import BoardSync, ScopeError, SyncReport
from manifest_agent.board.todoist import (
    HttpTodoistClient,
    TodoistClient,
    TodoistError,
    resolve_token,
)


def _http_client() -> TodoistClient:
    return HttpTodoistClient(resolve_token())


# Tests replace this to drive the CLI against an in-memory fake.
client_factory: Callable[[], TodoistClient] = _http_client

_FAILURES = (TodoistError, LayoutMissing, ScopeError, ValueError)


def _emit(payload: Any, as_json: bool, lines: list[str]) -> None:
    if as_json:
        click.echo(json.dumps(payload, sort_keys=True))
    else:
        for line in lines:
            click.echo(line)


@click.group()
def board() -> None:
    """Mirror agent work onto Todoist kanban boards and read feedback back."""


@board.command()
@click.option("--apply", is_flag=True, help="Create what is missing (default: plan).")
@click.option("--json", "as_json", is_flag=True)
def setup(apply: bool, as_json: bool) -> None:
    """Plan (or with --apply, create) the board projects, columns, and filter."""
    config = load_config()
    try:
        client = client_factory()
        planned = plan_layout(client, config)
        planned_filter = plan_filter(client, config)
        if apply and planned:
            apply_layout(client, config)
    except _FAILURES as error:
        raise click.ClickException(str(error)) from error
    warning = ""
    if apply and planned_filter:
        try:
            ensure_filter(client, config)
        except TodoistError as error:
            warning = f"board created, but the Needs you filter was not: {error}"
    planned = planned + planned_filter
    verb = "created" if apply else "would create"
    lines = [f"{verb}: {entry}" for entry in planned] or ["board is up to date"]
    if planned and not apply:
        lines.append("re-run with --apply to create these in Todoist")
    if warning:
        lines.append(warning)
    _emit({"applied": apply, "changes": planned, "warning": warning}, as_json, lines)


@board.command()
@click.option("--item", "item_id", required=True, help="Stable id for this work.")
@click.option("--title", help="Card title (required the first time).")
@click.option(
    "--workstream",
    help="Workstream key from board.yml (dev, admin, research, family, ...).",
)
@click.option("--harness", help="claude-code, omp, codex, cursor, ...")
@click.option("--step", type=click.Choice([step.value for step in Step]), default=None)
@click.option("--summary", help="One or two lines on where the work stands.")
@click.option("--device", help="Defaults to board.yml device or the hostname.")
@click.option("--url", help="Link to the PR, doc, or session.")
def report(item_id: str, **fields: Any) -> None:
    """Record an agent's current state locally (no network; sync pushes it)."""
    config = load_config()
    with Ledger().transaction() as state:
        try:
            item = _merge_report(state, config, item_id, fields)
        except ValueError as error:
            raise click.ClickException(str(error)) from error
        state.items[item_id] = item
    click.echo(f"{item_id}: {item.step.value}")


def _merge_report(
    state: LedgerState, config: BoardConfig, item_id: str, fields: dict
) -> WorkItem:
    prior = state.items.get(item_id)
    base = (
        prior.to_dict()
        if prior
        else {
            "item_id": item_id,
            "workstream": config.default_workstream,
            "device": config.device,
            "harness": "unknown",
            "step": Step.QUEUED.value,
        }
    )
    updates = {key: value for key, value in fields.items() if value is not None}
    merged = {**base, **updates}
    if not merged.get("title"):
        raise ValueError(f"{item_id}: --title is required for a new item")
    config.workstream(merged["workstream"])
    return WorkItem.from_dict(merged)


@board.command()
@click.option("--dry-run", is_flag=True, help="Read Todoist, write nothing.")
@click.option("--no-delegate", is_flag=True, help="Skip delegate job import.")
@click.option("--json", "as_json", is_flag=True)
def sync(dry_run: bool, no_delegate: bool, as_json: bool) -> None:
    """Push local items to Todoist, then pull moves, completions, and comments."""
    config = load_config()
    ledger = Ledger()
    try:
        if dry_run:
            report_, writes = _dry_sync(ledger.read(), config, no_delegate)
        else:
            with ledger.transaction() as state:
                report_, writes = _sync(state, config, no_delegate), []
    except _FAILURES as error:
        raise click.ClickException(str(error)) from error
    lines = [
        f"created {len(report_.created)}, moved {len(report_.moved)}, "
        f"updated {len(report_.updated)}, archived {len(report_.archived)}, "
        f"new directives {len(report_.directives)}",
        *(f"handed off to an agent: {i}" for i in report_.handed_off),
        *(f"checked off your task: {i}" for i in report_.gtd_closed),
        *(f"handed back to you: {i}" for i in report_.gtd_returned),
        *(f"would {entry}" for entry in writes),
        *(_directive_line(d) for d in report_.directives),
    ]
    _emit({**report_.to_dict(), "dry_run": dry_run, "writes": writes}, as_json, lines)


def _sync(state: LedgerState, config: BoardConfig, no_delegate: bool) -> SyncReport:
    if not no_delegate:
        import_delegate_jobs(state, config)
    client = client_factory()
    return _run(client, config, load_layout(client, config), state)


def _dry_sync(
    state: LedgerState, config: BoardConfig, no_delegate: bool
) -> tuple[SyncReport, list[str]]:
    if not no_delegate:
        import_delegate_jobs(state, config)
    client = DryRunClient(client_factory())
    return _run(client, config, apply_layout(client, config), state), client.writes


def _run(
    client: TodoistClient, config: BoardConfig, layout: Layout, state: LedgerState
) -> SyncReport:
    """Take new handoffs, push, pull feedback, tidy Done, then settle handoffs."""
    engine = BoardSync(client, config, layout)
    handoff = GtdHandoff(client, config, layout)
    report_ = handoff.intake(state)
    engine.push(state, report_)
    engine.pull(state, report_)
    engine.archive_done(state, report_)
    return handoff.reconcile(state, report_)


@board.command()
@click.option("--item", "item_id", help="Only directives for this item.")
@click.option(
    "--harness",
    help="Directives for items on this harness, plus peer reviews asked of it.",
)
@click.option("--json", "as_json", is_flag=True)
def inbox(item_id: str | None, harness: str | None, as_json: bool) -> None:
    """List feedback from Todoist that agents have not acknowledged yet."""
    state = Ledger().read()
    pending = [d for d in state.inbox if _matches(state, d, item_id, harness)]
    lines = [_directive_line(d) for d in pending] or ["inbox empty"]
    _emit([d.to_dict() for d in pending], as_json, lines)


def _matches(
    state: LedgerState, directive: Directive, item_id: str | None, harness: str | None
) -> bool:
    if item_id and directive.item_id != item_id:
        return False
    if not harness:
        return True
    if directive.action is Action.PEER_REVIEW:
        return directive.target_harness == harness
    item = state.items.get(directive.item_id)
    return item is not None and item.harness == harness


def _directive_line(directive: Directive) -> str:
    extra = directive.text or (
        directive.target_step.value if directive.target_step else ""
    )
    target = f" -> {directive.target_harness}" if directive.target_harness else ""
    return (
        f"{directive.directive_id}  {directive.item_id}  "
        f"{directive.action.value}{target}  {extra}".rstrip()
    )


@board.command()
@click.argument("directive_ids", nargs=-1, required=True)
def ack(directive_ids: tuple[str, ...]) -> None:
    """Mark directives as handled so they leave the inbox."""
    with Ledger().transaction() as state:
        removed = state.ack(set(directive_ids))
    click.echo(f"acknowledged {removed}")


@board.command()
@click.option("--item", "item_id", required=True)
@click.option("--text", required=True, help="Update or review note to post.")
@click.option("--author", required=True, help="Who is speaking, e.g. codex-review.")
def comment(item_id: str, text: str, author: str) -> None:
    """Post a marked comment on an item's card (agent update or peer review)."""
    config = load_config()
    try:
        with Ledger().transaction() as state:
            card = state.cards.get(item_id)
            if card is None:
                raise ValueError(f"{item_id} has no card yet; run manifest board sync")
            client = client_factory()
            engine = BoardSync(client, config, load_layout(client, config))
            engine.comment(card, text, author)
    except _FAILURES as error:
        raise click.ClickException(str(error)) from error
    click.echo(f"commented on {item_id}")


@board.command()
@click.option("--json", "as_json", is_flag=True)
def status(as_json: bool) -> None:
    """Show local items, their columns, and pending directive counts."""
    config = load_config()
    state = Ledger().read()
    rows = []
    for item in state.items.values():
        card = state.cards.get(item.item_id)
        rows.append(
            {
                **item.to_dict(),
                "card": card.task_id if card else None,
                "column": config.columns[Step(card.section_step)] if card else None,
                "archived": bool(card and card.completed),
                "pending": sum(d.item_id == item.item_id for d in state.inbox),
            }
        )
    lines = [
        f"{row['item_id']}  {row['workstream']}/{row['step']}  {row['harness']}@"
        f"{row['device']}  {row['title']}  ({row['pending']} pending)"
        for row in rows
    ] or ["no items"]
    _emit({"items": rows, "at": time.time()}, as_json, lines)
