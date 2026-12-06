"""``manifest board``: the Todoist kanban surface for agent work."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import click

from manifest_agent.board import remote
from manifest_agent.board.actions import post_receipts
from manifest_agent.board.config import BoardConfig, load_config
from manifest_agent.board.dryrun import DryRunClient
from manifest_agent.board.handoff import GtdHandoff
from manifest_agent.board.ledger import Ledger, LedgerState
from manifest_agent.board.locking import LockBusy, exclusive
from manifest_agent.board.model import Action, Directive, Step
from manifest_agent.board.reports import acknowledge, locked, record, session_item_id
from manifest_agent.board.routing import for_session
from manifest_agent.board.scan import ScanError, TaskScan, scan_prompt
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

_FAILURES = (
    TodoistError,
    LayoutMissing,
    ScopeError,
    ScanError,
    ValueError,
    remote.RemoteScopeError,
)


def _emit(payload: Any, as_json: bool, lines: list[str]) -> None:
    if as_json:
        click.echo(json.dumps(payload, sort_keys=True))
    else:
        for line in lines:
            click.echo(line)


@click.group()
def board() -> None:
    """Mirror agent work onto Todoist kanban boards and read feedback back."""


def setup_board(apply: bool, check_access: bool = False) -> dict[str, Any]:
    """Plan (or create) the board; the payload ``manifest board setup`` prints.

    With ``check_access`` the token is first confirmed with a read-only call,
    so a bad credential stops here before anything is planned or written.
    Raises one of ``_FAILURES`` when Todoist cannot be read.
    """
    config = load_config()
    client = client_factory()
    if check_access:
        client.current_user()
    planned = plan_layout(client, config)
    planned_filter = plan_filter(client, config)
    if apply and planned:
        apply_layout(client, config)
    warning = ""
    if apply and planned_filter:
        try:
            ensure_filter(client, config)
        except TodoistError as error:
            warning = f"board created, but the Needs you filter was not: {error}"
    payload: dict[str, Any] = {
        "applied": apply,
        "changes": planned + planned_filter,
        "warning": warning,
    }
    if check_access:
        payload["access"] = "ok"
    return payload


def setup_lines(payload: dict[str, Any]) -> list[str]:
    planned, apply = payload["changes"], payload["applied"]
    verb = "created" if apply else "would create"
    lines = [f"{verb}: {entry}" for entry in planned] or ["board is up to date"]
    if planned and not apply:
        lines.append("re-run with --apply to create these in Todoist")
    if payload.get("warning"):
        lines.append(payload["warning"])
    return lines


@board.command()
@click.option("--apply", is_flag=True, help="Create what is missing (default: plan).")
@click.option(
    "--check-access",
    is_flag=True,
    help="First confirm the token with a read-only call.",
)
@click.option("--json", "as_json", is_flag=True)
def setup(apply: bool, check_access: bool, as_json: bool) -> None:
    """Plan (or with --apply, create) the board projects, columns, and filter."""
    try:
        payload = setup_board(apply, check_access)
    except _FAILURES as error:
        raise click.ClickException(str(error)) from error
    _emit(payload, as_json, setup_lines(payload))


@board.command()
@click.option("--item", "item_id", help="Stable id (default: one per --session).")
@click.option("--title", help="Card title (required the first time).")
@click.option(
    "--workstream",
    help="Workstream key from board.yml (dev, admin, research, family, ...).",
)
@click.option("--harness", help="claude-code, omp, codex, cursor, ...")
@click.option("--session", help="The harness's own session id.")
@click.option("--step", type=click.Choice([step.value for step in Step]), default=None)
@click.option("--summary", help="One or two lines on where the work stands.")
@click.option("--device", help="Defaults to board.yml device or the hostname.")
@click.option("--url", help="Link to the PR, doc, or session.")
def report(item_id: str | None, **fields: Any) -> None:
    """Record an agent's current state locally (no network; sync pushes it).

    If the ledger is busy for more than a moment the report is spooled and
    applied by the next ledger writer, so a report is never lost.
    """
    config = load_config()
    if not item_id:
        if not (fields.get("session") and fields.get("harness")):
            raise click.ClickException("give --item, or --session with --harness")
        item_id = session_item_id(
            fields["harness"], fields.get("device") or config.device, fields["session"]
        )
    try:
        outcome = record(
            Ledger(), config, "report", {"item_id": item_id, "fields": fields}
        )
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    click.echo(f"{item_id}: {fields.get('step') or 'recorded'} ({outcome})")


@board.command()
@click.option("--dry-run", is_flag=True, help="Read Todoist, write nothing.")
@click.option(
    "--if-idle", is_flag=True, help="Exit at once if another sync is running."
)
@click.option("--quiet", is_flag=True, help="Print nothing unless something failed.")
@click.option("--json", "as_json", is_flag=True)
def sync(dry_run: bool, if_idle: bool, quiet: bool, as_json: bool) -> None:
    """Pull moves, completions, and comments, then push local items to Todoist."""
    config = load_config()
    ledger = Ledger()
    try:
        if dry_run:
            report_, writes = _dry_sync(ledger.read(), config)
        else:
            with (
                exclusive(ledger.path.with_name("sync.lock"), 0 if if_idle else None),
                locked(ledger, config) as state,
            ):
                save = lambda: ledger.save(state)  # noqa: E731
                report_, writes = _sync(state, config, save), []
    except LockBusy:
        if not quiet:
            click.echo("another board sync is running; skipped")
        return
    except _FAILURES as error:
        raise click.ClickException(str(error)) from error
    if quiet:
        return
    lines = [
        f"created {len(report_.created)}, moved {len(report_.moved)}, "
        f"updated {len(report_.updated)}, archived {len(report_.archived)}, "
        f"new directives {len(report_.directives)}",
        *(f"handed off to an agent: {i}" for i in report_.handed_off),
        *(f"checked off your task: {i}" for i in report_.gtd_closed),
        *(f"handed back to you: {i}" for i in report_.gtd_returned),
        *(f"would {entry}" for entry in writes),
        *(_directive_line(d) for d in report_.directives),
        *(f"note: {notice}" for notice in report_.notices),
    ]
    _emit({**report_.to_dict(), "dry_run": dry_run, "writes": writes}, as_json, lines)


def _sync(
    state: LedgerState,
    config: BoardConfig,
    checkpoint: Callable[[], None],
) -> SyncReport:
    client = client_factory()
    layout = load_layout(client, config)
    return _run(client, config, layout, state, checkpoint)


def _dry_sync(state: LedgerState, config: BoardConfig) -> tuple[SyncReport, list[str]]:
    client = DryRunClient(client_factory())
    return _run(client, config, apply_layout(client, config), state), client.writes


def _run(
    client: TodoistClient,
    config: BoardConfig,
    layout: Layout,
    state: LedgerState,
    checkpoint: Callable[[], None] = lambda: None,
) -> SyncReport:
    """Pull feedback, take handoffs, push, tidy Done, then settle handoffs.

    Pull runs before push so cards that were deleted, checked off, or moved
    out of the board are retired before any write to them is tried. The
    board is read once, by the pull, and reused by the steps after it.
    """
    engine = BoardSync(client, config, layout, checkpoint)
    handoff = GtdHandoff(client, config, layout, checkpoint, engine)
    report_ = engine.pull(state)
    post_receipts(engine, state)
    handoff.intake(state, report_)
    engine.push(state, report_)
    engine.archive_done(state, report_)
    return handoff.reconcile(state, report_)


@board.command()
@click.option("--item", "item_id", help="Only directives for this item.")
@click.option(
    "--harness",
    help="Directives for items on this harness, plus peer reviews asked of it.",
)
@click.option("--session", help="Only directives routed to this session.")
@click.option("--json", "as_json", is_flag=True)
def inbox(
    item_id: str | None, harness: str | None, session: str | None, as_json: bool
) -> None:
    """List feedback from Todoist that agents have not acknowledged yet."""
    state = Ledger().read()
    if session:
        pending = for_session(state, harness, session)
    else:
        pending = [d for d in state.inbox if _matches(state, d, item_id, harness)]
    pending = [d for d in pending if not item_id or d.item_id == item_id]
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
    return directive.meta.get("harness") == harness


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
@click.option("--by", default="cli", help="Who handled it (session or agent name).")
def ack(directive_ids: tuple[str, ...], by: str) -> None:
    """Mark directives as handled so they leave the inbox (idempotent)."""
    ids = list(dict.fromkeys(directive_ids))
    outcome, removed = acknowledge(Ledger(), load_config(), ids, by)
    if outcome == "spooled":
        click.echo(
            f"queued {len(ids)} for acknowledgement (ledger busy; the next "
            "board command applies it)"
        )
        return
    click.echo(f"acknowledged {removed} of {len(ids)} (applied)")
    if removed < len(ids):
        click.echo(
            "the rest were not pending: unknown, or already acknowledged", err=True
        )


@board.command()
@click.option("--item", "item_id", required=True)
@click.option("--text", required=True, help="Update or review note to post.")
@click.option("--author", required=True, help="Who is speaking, e.g. codex-review.")
def comment(item_id: str, text: str, author: str) -> None:
    """Post a marked comment on an item's card (agent update or peer review)."""
    config = load_config()
    try:
        client = client_factory()
        layout = load_layout(client, config)
        card = remote.find_card(client, config, layout, item_id)
        BoardSync(client, config, layout).comment(card.task_id, text, author)
    except _FAILURES as error:
        raise click.ClickException(str(error)) from error
    click.echo(f"commented on {item_id}")


@board.command()
@click.option("--suggest", "task_id", help="Suggest this task (needs --how).")
@click.option("--how", default="", help="One sentence on how the agent would do it.")
@click.option("--done", "reviewed", multiple=True, help="Mark task ids as reviewed.")
@click.option("--prompt", "show_prompt", is_flag=True, help="Print the scan prompt.")
@click.option("--json", "as_json", is_flag=True)
def scan(
    task_id: str | None,
    how: str,
    reviewed: tuple[str, ...],
    show_prompt: bool,
    as_json: bool,
) -> None:
    """Suggest which of your own tasks an agent could finish (daily scan).

    With no options, lists tasks outside the board worth a look. An agent
    reviews them and runs --suggest for each it could finish; nothing is
    handed off until you swap the suggest label for the agent label.
    """
    config = load_config()
    if show_prompt:
        click.echo(scan_prompt(config))
        return
    try:
        client = client_factory()
        scanner = TaskScan(client, config, load_layout(client, config))
        if task_id:
            scanner.suggest(task_id, how)
            click.echo(f"suggested {task_id} ({config.scan.suggest_label})")
            return
        if reviewed:
            scanner.mark_scanned(list(reviewed))
            click.echo(f"marked {len(reviewed)} reviewed")
            return
        found = scanner.candidates()
    except _FAILURES as error:
        raise click.ClickException(str(error)) from error
    lines = [f"{row['task_id']}  [{row['project']}]  {row['content']}" for row in found]
    _emit({"tasks": found}, as_json, lines or ["nothing to review"])


@board.command()
@click.option("--json", "as_json", is_flag=True)
def status(as_json: bool) -> None:
    """Show this device's cards on Todoist, queued reports, and pending feedback.

    With no network it shows only what this device holds locally.
    """
    config = load_config()
    state = Ledger().read()
    rows: list[dict[str, Any]] = []
    note = ""
    try:
        client = client_factory()
        engine = BoardSync(client, config, load_layout(client, config))
        for card in engine.my_cards(state):
            item = card.item(config.default_workstream)
            rows.append(
                {
                    **item.to_dict(),
                    "card": card.task_id,
                    "column": card.column or None,
                    "queued": card.item_id in state.queue,
                }
            )
    except _FAILURES as error:
        note = f"Todoist not read ({error}); showing local state only"
    shown = {row["item_id"] for row in rows}
    for item_id, fields in state.queue.items():
        if item_id not in shown:
            link = state.live(item_id)
            rows.append(
                {
                    "item_id": item_id,
                    **{k: v for k, v in fields.items() if k != "workdir"},
                    "card": link.task_id if link else None,
                    "column": None,
                    "queued": True,
                }
            )
    for row in rows:
        row["pending"] = sum(d.item_id == row["item_id"] for d in state.inbox)
    lines = [
        f"{row['item_id']}  {row.get('workstream') or '?'}/{row.get('step') or '?'}  "
        f"{row.get('harness') or '?'}@{row.get('device') or config.device}  "
        f"{row.get('title') or ''}  ({row['pending']} pending"
        f"{', queued' if row['queued'] else ''})"
        for row in rows
    ] or ["no items"]
    if note:
        lines.append(f"note: {note}")
    _emit({"items": rows, "at": time.time(), "note": note}, as_json, lines)


def _register_agent_commands() -> None:
    from manifest_agent.board import cli_agents, cli_onboard

    cli_agents.register(board)
    cli_onboard.register(board)


_register_agent_commands()
