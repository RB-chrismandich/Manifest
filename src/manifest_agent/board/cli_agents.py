"""``manifest board`` commands for agent integration: hooks, claims, dispatch,
and the periodic sync schedule. Registered onto the board group by cli.py.
"""

from __future__ import annotations

import json
import shutil
import sys
import time

import click

from manifest_agent.board import hookconfig, remote, schedule
from manifest_agent.board.actions import dispatch as run_dispatch
from manifest_agent.board.config import BoardConfig, load_config
from manifest_agent.board.hookio import CLIENTS, emit, handle, neutral_reply
from manifest_agent.board.ledger import Ledger, LedgerState
from manifest_agent.board.locking import LockBusy
from manifest_agent.board.model import Step, WorkItem
from manifest_agent.board.reports import locked
from manifest_agent.board.structure import load_layout
from manifest_agent.board.sync import adopted_link
from manifest_agent.hooks.core import (
    ProtocolError,
    parse_event_object,
    read_bounded_stdin,
    safe_reason,
)

_HOOK_FAILURES = (ProtocolError, ValueError, OSError, KeyError, TypeError, LockBusy)


def _cli():
    from manifest_agent.board import cli

    return cli


def _client_and_layout(config: BoardConfig):
    client = _cli().client_factory()
    return client, load_layout(client, config)


@click.command("hook")
@click.argument("client", type=click.Choice(sorted(CLIENTS)))
@click.argument("event")
def hook(client: str, event: str) -> None:
    """Run as a lifecycle hook for CLIENT (reads the event JSON on stdin).

    Never fails its harness: errors go to stderr and the client's neutral
    reply is printed.
    """
    try:
        if event not in CLIENTS[client].events:
            raise ValueError(f"{client} has no supported hook event {event!r}")
        deadline = time.monotonic() + 5.0
        payload = parse_event_object(read_bounded_stdin(sys.stdin.buffer, deadline))
        reply = handle(client, event, payload, Ledger(), load_config())
    except _HOOK_FAILURES as error:
        click.echo(f"manifest board hook: {safe_reason(error)}", err=True)
        reply = neutral_reply(client, event)
    emit(reply)


@click.group("hooks")
def hooks() -> None:
    """Print the hook config that wires a client to the board."""


@hooks.command("show")
@click.argument("client", type=click.Choice([*sorted(CLIENTS), "omp"]))
@click.option("--manifest", "manifest_bin", help="Path to the manifest command.")
def hooks_show(client: str, manifest_bin: str | None) -> None:
    """Print CLIENT's snippet and where it goes; installs nothing."""
    binary = manifest_bin or shutil.which("manifest") or "manifest"
    click.echo(f"# Put this in {hookconfig.WHERE[client]}")
    click.echo(f"# Shape from {hookconfig.DOCS[client]} (unverified on a live client)")
    click.echo(hookconfig.snippet(client, binary))


def _adopt_claim(
    state: LedgerState, config: BoardConfig, layout, card, harness: str, session: str
) -> WorkItem:
    """Take a claimed card into this device's ledger; the next sync rewrites it."""
    kind, _, ref = card.source.partition(" ")
    item = WorkItem(
        item_id=card.item_id,
        title=card.title,
        workstream=card.workstream or config.default_workstream,
        device=config.device,
        harness=harness,
        step=Step.PLANNING,
        summary=card.summary,
        source=kind or "report",
        source_ref=ref or None,
        session=session or None,
    )
    state.items[item.item_id] = item
    task = {
        "id": card.task_id,
        "project_id": layout.projects[item.workstream],
        "section_id": layout.section_id(item.workstream, Step.QUEUED),
    }
    link = state.cards.get(item.item_id) or adopted_link(layout, task, time.time())
    link.owner, link.pushed_step, link.pushed_digest = "", "", ""
    state.cards[item.item_id] = link
    return item


@click.command("claim")
@click.argument("ref")
@click.option("--harness", required=True, help="The harness that will do it.")
@click.option("--session", default="", help="The session that will do it.")
def claim(ref: str, harness: str, session: str) -> None:
    """Claim open work (a card in Up next) so only one agent starts it.

    REF is the card's item id or Todoist task id. Exits non-zero when
    another device or session already holds the card.
    """
    config = load_config()
    try:
        client, layout = _client_and_layout(config)
        card = remote.find_card(client, config, layout, ref)
        won, held = remote.claim(client, config, layout, card, harness, session)
        if won:
            with locked(Ledger(), config) as state:
                _adopt_claim(state, config, layout, card, harness, session)
    except (*_cli()._FAILURES, remote.RemoteScopeError) as error:
        raise click.ClickException(str(error)) from error
    if not won:
        who = f"{held.get('harness', '?')} on {held.get('device', '?')}"
        raise click.ClickException(f"{card.item_id} is already claimed by {who}")
    click.echo(f"claimed {card.item_id}; the next sync shows it as yours")


@click.command("release")
@click.argument("item_id")
def release(item_id: str) -> None:
    """Give a claimed card back to the queue and stop syncing it here."""
    config = load_config()
    try:
        client, layout = _client_and_layout(config)
        card = remote.find_card(client, config, layout, item_id)
        text = remote.release_text(config.bot_marker, config.device)
        remote.post_comment(client, layout, card.task_id, text)
        with locked(Ledger(), config) as state:
            state.items.pop(card.item_id, None)
            state.cards.pop(card.item_id, None)
    except (*_cli()._FAILURES, remote.RemoteScopeError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(f"released {card.item_id}")


@click.command("queue")
@click.option("--json", "as_json", is_flag=True)
def queue(as_json: bool) -> None:
    """List open work on the board that no agent has claimed."""
    config = load_config()
    try:
        client, layout = _client_and_layout(config)
        cards = remote.open_work(client, config, layout)
    except _cli()._FAILURES as error:
        raise click.ClickException(str(error)) from error
    lines = [f"{c.item_id}  [{c.workstream}]  {c.title}" for c in cards]
    _cli()._emit([c.to_dict() for c in cards], as_json, lines or ["queue empty"])


@click.command("dispatch")
@click.option("--run", is_flag=True, help="Launch (default: show the plan).")
@click.option("--json", "as_json", is_flag=True)
def dispatch(run: bool, as_json: bool) -> None:
    """Launch pending /review requests as read-only delegate reviews.

    Without --run, only prints what would launch and why anything cannot.
    """
    config = load_config()
    with locked(Ledger(), config) as state:
        results = run_dispatch(state, config, run)
    lines = [
        f"{r.status}: {r.directive_id} ({r.item_id}) {r.detail}" for r in results
    ] or ["no pending reviews"]
    _cli()._emit([r.to_dict() for r in results], as_json, lines)


@click.command("schedule")
@click.argument("action", type=click.Choice(["show", "install", "remove"]))
@click.option("--apply", is_flag=True, help="Write and load (or unload) for real.")
@click.option("--minutes", type=int, help="Override dispatch.sync_interval_minutes.")
@click.option("--manifest", "manifest_bin", help="Path to the manifest command.")
def schedule_cmd(
    action: str, apply: bool, minutes: int | None, manifest_bin: str | None
) -> None:
    """Show, install, or remove the periodic board sync for this user."""
    config = load_config()
    binary = manifest_bin or shutil.which("manifest") or "manifest"
    target = schedule.plan(binary, minutes or config.dispatch.sync_interval_minutes)
    if action == "show" or not apply:
        for path, content in target.files.items():
            click.echo(f"# {path}\n{content}")
        commands = target.load if action != "remove" else target.unload
        verb = "unload" if action == "remove" else "load"
        click.echo(f"# commands to {verb} ({target.system}):")
        for command in commands:
            click.echo("  " + " ".join(command))
        if action != "show":
            click.echo(f"re-run with --apply to {action} it")
        return
    try:
        failed = (schedule.install if action == "install" else schedule.remove)(target)
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    if failed:
        raise click.ClickException("failed: " + "; ".join(failed))
    click.echo(json.dumps({"action": action, "system": target.system}))


@click.command("smoke")
@click.option("--apply", is_flag=True, help="Run it for real against Todoist.")
def smoke(apply: bool) -> None:
    """Live end-to-end check in a throwaway Todoist project, then delete it.

    Uses a new top-level project and labels that all start with
    manifest-smoke, a temporary ledger, and no GTD handoff. Your own
    projects and the real board are not touched.
    """
    from manifest_agent.board.smoke import PREFIX, run_smoke

    if not apply:
        click.echo(
            "Would create 'Manifest smoke <random>' and labels starting "
            f"{PREFIX}, run report/sync/comment/hook/move/claim/bridge checks, "
            "then delete them. Re-run with --apply."
        )
        return
    try:
        result = run_smoke()
    except _cli()._FAILURES as error:
        raise click.ClickException(str(error)) from error
    click.echo(json.dumps(result, indent=2))
    if not result["passed"]:
        raise SystemExit(1)


def register(group: click.Group) -> None:
    for command in (hook, hooks, claim, release, queue, dispatch, smoke):
        group.add_command(command)
    group.add_command(schedule_cmd, "schedule")
