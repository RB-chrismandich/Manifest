"""``manifest board`` commands for agent integration: hooks, claims, and the
periodic sync schedule. Registered onto the board group by cli.py.
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from dataclasses import replace

import click

from manifest_agent.board import hookconfig, remote, schedule
from manifest_agent.board.config import BoardConfig, load_config
from manifest_agent.board.hookio import (
    CLIENTS,
    emit,
    handle,
    neutral_reply,
    unchecked_tool_reply,
)
from manifest_agent.board.ledger import HANDOFF_PREFIX, Ledger, LedgerState, Written
from manifest_agent.board.locking import LockBusy
from manifest_agent.board.model import Step
from manifest_agent.board.reports import locked
from manifest_agent.board.structure import load_layout
from manifest_agent.board.sync import card_payload, merge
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
    reply is printed. A tool call it could not check is refused while a stop
    may be pending.
    """
    try:
        if event not in CLIENTS[client].events:
            raise ValueError(f"{client} has no supported hook event {event!r}")
        deadline = time.monotonic() + 5.0
        payload = parse_event_object(read_bounded_stdin(sys.stdin.buffer, deadline))
        reply = handle(client, event, payload, Ledger(), load_config())
    except _HOOK_FAILURES as error:
        why = safe_reason(error)
        click.echo(f"manifest board hook: {why}", err=True)
        if CLIENTS[client].events.get(event) == "tool":
            reply = unchecked_tool_reply(client, Ledger(), load_config, why)
        else:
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
    state: LedgerState, config: BoardConfig, card, harness: str, session: str
) -> None:
    """Take a claimed card on here; the next sync rewrites its footer.

    Feedback already pulled for this card was addressed to whoever held it
    (often ``unassigned``); it goes to the claimant now. Feedback for an
    earlier card of the same item stays with that card's attempt.
    """
    state.written[card.item_id] = Written(card.task_id, harness, session or None)
    owner = {"harness": harness, "session": session or None}
    state.inbox = [
        replace(d, meta={**d.meta, **owner}) if _for_card(d, card) else d
        for d in state.inbox
    ]
    state.queue[card.item_id] = {
        **state.queue.get(card.item_id, {}),
        "workstream": card.workstream or config.default_workstream,
        "device": config.device,
        "harness": harness,
        "step": Step.PLANNING.value,
        "session": session or None,
    }


def _for_card(directive, card) -> bool:
    """The directive was pulled from this very card, not an earlier one."""
    task = str(directive.meta.get("task") or "")
    return directive.item_id == card.item_id and task in {"", card.task_id}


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
                _adopt_claim(state, config, card, harness, session)
    except (*_cli()._FAILURES, remote.RemoteScopeError) as error:
        raise click.ClickException(str(error)) from error
    if not won:
        who = f"{held.get('harness', '?')} on {held.get('device', '?')}"
        raise click.ClickException(f"{card.item_id} is already claimed by {who}")
    click.echo(f"claimed {card.item_id}; the next sync shows it as yours")


@click.command("release")
@click.argument("item_id")
def release(item_id: str) -> None:
    """Give a claimed card back to Up next as open work; stop syncing it here.

    The card's footer goes back to unassigned on the handoff device (or this
    one when none is set), so whichever device holds it next is on the card.
    """
    config = load_config()
    try:
        client, layout = _client_and_layout(config)
        card = remote.find_card(client, config, layout, item_id)
        comments = client.list_objects("comments", {"task_id": card.task_id})
        authors = remote.protocol_authors(client, config)
        held = remote.winner(comments, config.bot_marker, authors)
        if held and held.get("device") != config.device:
            who = f"{held.get('harness', '?')} on {held.get('device', '?')}"
            raise remote.RemoteScopeError(
                f"{card.item_id} is claimed by {who}; only that device can release it"
            )
        text = remote.release_text(config.bot_marker, config.device)
        remote.post_comment(client, layout, card.task_id, text)
        _reset_to_open(client, config, layout, card)
        with locked(Ledger(), config) as state:
            state.queue.pop(card.item_id, None)
            _forget_or_keep_link(state, config, card)
    except (*_cli()._FAILURES, remote.RemoteScopeError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(f"released {card.item_id}")


def _forget_or_keep_link(state: LedgerState, config: BoardConfig, card) -> None:
    """Stop syncing a released card here, but keep a handoff's link when the
    card goes back to this device: it is still this device's to settle, and
    without the link a card checked off in Done before the next sync would
    hand the task back instead of closing it."""
    back_here = (config.handoff.device or config.device) == config.device
    old = state.written.get(card.item_id)
    if not (card.item_id.startswith(HANDOFF_PREFIX) and back_here):
        state.written.pop(card.item_id, None)
        return
    closing = old.closing if old and old.task_id == card.task_id else ""
    state.written[card.item_id] = Written(card.task_id, at=time.time(), closing=closing)


def _reset_to_open(client, config: BoardConfig, layout, card) -> None:
    """Rewrite a released card as open work in Up next."""
    fields = {
        "device": config.handoff.device or config.device,
        "harness": remote.UNASSIGNED,
        "step": Step.QUEUED.value,
    }
    item = replace(merge(config, card.item_id, card, fields), session=None)
    head = layout.step_of(layout.section_id(item.workstream, Step.QUEUED))
    head = head or Step.QUEUED
    count = card.seen.count if card.seen else 0
    if card.step != head.value:
        remote.move_card(client, config, layout, card.task_id, config.columns[head])
    payload = card_payload(config, item, remote.Seen(head, count, time.time()))
    remote.live_task(client, layout, card.task_id)
    client.update_task(card.task_id, payload)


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

    Uses a new top-level project, labels that all start with
    manifest-smoke-<run id>, a temporary ledger, and no GTD handoff. Your own
    projects and the real board are not touched. Labels are account-wide in
    Todoist, so they are the one thing made outside the project; cleanup
    deletes them and lists anything it could not delete.
    """
    from manifest_agent.board.smoke import PREFIX, run_smoke

    if not apply:
        click.echo(
            "Would create the project 'Manifest smoke <run id>' and labels "
            f"starting {PREFIX}-<run id>, run report/sync/comment, "
            "inbox/ack round trip, hook, move and claim checks, then delete "
            "them. Re-run with --apply."
        )
        return
    try:
        result = run_smoke()
    except _cli()._FAILURES as error:
        raise click.ClickException(str(error)) from error
    click.echo(json.dumps(result, indent=2))
    if not result["passed"] or result["left_behind"]:
        raise SystemExit(1)


def register(group: click.Group) -> None:
    for command in (hook, hooks, claim, release, queue, smoke):
        group.add_command(command)
    group.add_command(schedule_cmd, "schedule")
