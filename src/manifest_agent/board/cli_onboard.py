"""``manifest board onboard`` and ``manifest board op-run``.

Opt-in Todoist onboarding for a host, reusable without rerunning bootstrap
(``./bootstrap.sh --setup-todoist`` is a thin wrapper around ``onboard``).
Registered onto the board group by cli.py.
"""

from __future__ import annotations

import os
import subprocess
import sys

import click

from manifest_agent.board import onboard
from manifest_agent.board.onboard import CredentialSetting, OnboardError
from manifest_agent.board.todoist import credential_path


def _cli():
    from manifest_agent.board import cli

    return cli


@click.command("onboard")
@click.option(
    "--op-ref",
    metavar="OP_REF",
    help="1Password secret reference for the token (op://vault/item/field).",
)
@click.option(
    "--apply",
    is_flag=True,
    help="Save the reference and create the board (default: check and preview).",
)
@click.option(
    "--forget",
    is_flag=True,
    help="Delete the saved 1Password reference and stop (no Todoist calls).",
)
@click.option("--json", "as_json", is_flag=True)
def onboard_cmd(op_ref: str | None, apply: bool, forget: bool, as_json: bool) -> None:
    """Check this host can read Todoist, then preview (or --apply) the board.

    With --op-ref, or a reference saved by an earlier --apply, the token is
    read from 1Password by `op run` for one child process and never written
    to disk; only the reference is saved. Without one, $TODOIST_API_TOKEN or
    the private token file is used as before. Never installs a sync schedule.
    """
    cli = _cli()
    if forget:
        if op_ref or apply:
            raise click.UsageError("--forget cannot be combined with other options")
        removed = onboard.forget_setting()
        lines = [
            f"removed {credential_path()}"
            if removed
            else "no saved 1Password reference"
        ]
        cli._emit({"forgotten": removed}, as_json, lines)
        return
    try:
        if op_ref:
            ref = onboard.validate_ref(op_ref)
            try:
                saved = onboard.load_setting()
            except OnboardError:
                saved = None  # a damaged saved reference is replaced on --apply
        else:
            saved = onboard.load_setting()
            ref = saved.op_ref if saved else ""
        if ref:
            payload = onboard.setup_via_op(ref, apply)
            payload["credential"] = onboard.SOURCE_1PASSWORD
            payload["reference"] = ref
            setting = CredentialSetting(onboard.SOURCE_1PASSWORD, ref)
            if apply:
                payload["saved"] = onboard.save_setting(setting)
            else:
                payload["saved"] = False
                payload["would_save"] = saved != setting
        else:
            payload = cli.setup_board(apply, check_access=True)
            payload["credential"] = onboard.credential_label()
            payload["reference"] = None
            payload["saved"] = False
    except OnboardError as error:
        raise click.ClickException(str(error)) from error
    except cli._FAILURES as error:
        raise click.ClickException(onboard.redact(str(error))) from error
    cli._emit(payload, as_json, _lines(payload))


def _lines(payload: dict) -> list[str]:
    source = payload["credential"]
    if source == onboard.SOURCE_1PASSWORD:
        where = f"1Password ({payload['reference']})"
    elif source == "environment":
        where = "$TODOIST_API_TOKEN"
    else:
        where = "the private token file"
    lines = [f"Todoist access ok, token from {where}"]
    if payload.get("would_save"):
        lines.append(f"would save the reference (not the token) to {credential_path()}")
    if payload.get("saved"):
        lines.append(f"saved the reference (not the token) to {credential_path()}")
    planned, applied = payload["changes"], payload["applied"]
    verb = "created" if applied else "would create"
    lines.extend([f"{verb}: {entry}" for entry in planned] or ["board is up to date"])
    if payload.get("warning"):
        lines.append(payload["warning"])
    if not applied and (planned or payload.get("would_save")):
        lines.append("re-run with --apply to make these changes")
    if source == onboard.SOURCE_1PASSWORD:
        lines.append("run board commands with: manifest board op-run -- sync")
    lines.append(
        "no sync schedule was installed; see docs/BOARD.md (Credentials) first"
    )
    return lines


@click.command(
    "op-run",
    context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
@click.argument("args", nargs=-1, type=click.UNPROCESSED, required=True)
def op_run(args: tuple[str, ...]) -> None:
    """Run `manifest board ARGS` with the token from the saved 1Password
    reference, e.g. `manifest board op-run -- sync`. The token exists only in
    that child's environment."""
    if args and args[0] == "op-run":
        raise click.UsageError("op-run cannot run itself")
    try:
        saved = onboard.load_setting()
        if not saved:
            raise OnboardError(
                "config",
                "no 1Password reference saved on this host; run: manifest board "
                "onboard --op-ref op://vault/item/field --apply",
            )
        env = dict(os.environ)
        op = onboard.find_op(env)
    except OnboardError as error:
        raise click.ClickException(str(error)) from error
    argv = [op, "run", "--", *onboard.board_argv(list(args))]
    code = subprocess.run(argv, env=onboard.op_env(saved.op_ref, env), check=False)
    sys.exit(code.returncode)


def register(group: click.Group) -> None:
    group.add_command(onboard_cmd)
    group.add_command(op_run)
