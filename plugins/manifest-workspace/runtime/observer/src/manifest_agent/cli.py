"""Bootstrap-free Manifest lifecycle command surface."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Any

import click

from manifest_agent.checks.cli import check, check_aggregate
from manifest_agent.checks.toolchain_cli import provision
from manifest_agent.hooks.cli import hook
from manifest_agent.models import ResultState
from manifest_agent.protection_cli import branch_protection
from manifest_agent.service import HARNESS_ORDER, ManifestService, ServiceReport
from manifest_agent.skill_run import SkillRunExecutionError, execute_skill_command

try:
    from manifest_agent.board.cli import board
except ModuleNotFoundError as err:
    # The observer runtime bundle ships without the Todoist board package.
    if err.name != "manifest_agent.board":
        raise
    board = None


@click.group()
def cli() -> None:
    """Install and manage Manifest plugin bundles."""


cli.add_command(check)
cli.add_command(check_aggregate)
cli.add_command(provision)
cli.add_command(hook)
cli.add_command(branch_protection)
if board is not None:
    cli.add_command(board)


def _lifecycle_options(command: Callable[..., Any]) -> Callable[..., Any]:
    options = (
        click.option(
            "--harness",
            "harnesses",
            multiple=True,
            type=click.Choice((*HARNESS_ORDER, "all"), case_sensitive=False),
            help="Target a harness; repeat or use 'all'.",
        ),
        click.option(
            "--source",
            type=click.Path(path_type=Path, exists=True, file_okay=False),
            help="Use a local verified checkout.",
        ),
        click.option("--release", help="Use an immutable published release."),
        click.option(
            "--with",
            "selected_optional",
            multiple=True,
            help="Select an optional capability; repeat as needed.",
        ),
        click.option(
            "--non-interactive",
            is_flag=True,
            help="Disable prompts and implicit optional capabilities.",
        ),
        click.option("--json", "as_json", is_flag=True, help="Emit stable JSON."),
    )
    for option in reversed(options):
        command = option(command)
    return command


def _service(**options: Any) -> ManifestService:
    source = options.get("source")
    release = options.get("release")
    if source is not None and release is not None:
        raise click.UsageError("--source and --release are mutually exclusive")
    try:
        return ManifestService(
            source=source,
            release=release,
            harnesses=options.get("harnesses", ()),
            selected_optional=options.get("selected_optional", ()),
            non_interactive=options.get("non_interactive", False),
        )
    except ValueError as error:
        raise click.UsageError(str(error)) from error


def _emit(context: click.Context, report: ServiceReport, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(report.to_dict(), sort_keys=True, separators=(",", ":")))
    else:
        click.echo(f"{report.operation}: {report.state.value}")
        for name, result in report.harnesses.items():
            click.echo(f"  {name}: {result.state.value}")
            for error in result.errors:
                click.echo(f"    error: {error}")
            for warning in result.warnings:
                click.echo(f"    warning: {warning}")
            for limitation in result.limitations:
                click.echo(f"    limitation: {limitation}")
        for note in report.notes:
            click.echo(f"  note: {note}")
        for error in report.errors:
            click.echo(f"  error: {error}")
    if report.state in {ResultState.BLOCKED, ResultState.DRIFTED}:
        context.exit(1)


@cli.command()
@_lifecycle_options
@click.pass_context
def install(context: click.Context, **options: Any) -> None:
    """Install the selected Manifest release."""
    service = _service(**options)
    _emit(context, service.install(), options["as_json"])


@cli.command("bootstrap-sync")
@_lifecycle_options
@click.pass_context
def bootstrap_sync(context: click.Context, **options: Any) -> None:
    """Converge native plugins and retire verified legacy skill sources."""
    service = _service(**options)
    _emit(context, service.bootstrap_sync(), options["as_json"])


@cli.command()
@_lifecycle_options
@click.pass_context
def migrate(context: click.Context, **options: Any) -> None:
    """Migrate a legacy Manifest installation."""
    service = _service(**options)
    _emit(context, service.migrate(), options["as_json"])


@cli.command()
@_lifecycle_options
@click.option("--apply", is_flag=True, help="Repair drift owned by Manifest.")
@click.pass_context
def reconcile(context: click.Context, apply: bool, **options: Any) -> None:
    """Inspect or repair the current installation."""
    service = _service(**options)
    _emit(context, service.reconcile(apply=apply), options["as_json"])


@cli.command("observe-native")
@click.option(
    "--source-root",
    type=click.Path(path_type=Path, exists=True, file_okay=False),
    help="Use local contracts from a repository checkout.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit stable JSON.")
@click.option(
    "--receipt",
    type=click.Path(path_type=Path),
    help="Exact installation receipt to observe.",
)
def observe_native(
    source_root: Path | None, as_json: bool, receipt: Path | None
) -> None:
    """Inspect installed native state without release acquisition or repair."""
    from manifest_agent.native_observation import observe_native_state

    result = observe_native_state(source_root=source_root, receipt_path=receipt)
    if as_json:
        click.echo(json.dumps(result, indent=2, sort_keys=True))
    else:
        click.echo(f"native observation: {result.get('state', 'BLOCKED')}")
    if result.get("errors"):
        raise click.exceptions.Exit(1)


@cli.command()
@_lifecycle_options
@click.pass_context
def update(context: click.Context, **options: Any) -> None:
    """Update every installed harness to the selected release.

    Uses reconcile's apply path to converge each harness, without adopting
    legacy ownership. Use `manifest reconcile --apply` for ownership repair.

    Harness-native auto-update stays off deliberately: six harnesses polling
    their own sources independently would land on different releases, which is
    the mixed-generation drift the release-identity rule exists to prevent. One
    coordinator-driven pass keeps every harness on a single pinned release.
    """
    service = _service(**options)
    _emit(
        context,
        service.reconcile(apply=True, adopt_legacy_ownership=False),
        options["as_json"],
    )


@cli.command()
@_lifecycle_options
@click.pass_context
def uninstall(context: click.Context, **options: Any) -> None:
    """Remove coordinator-owned Manifest installation state."""
    service = _service(**options)
    _emit(context, service.uninstall(), options["as_json"])


# constitution: exempt C-SIZE -- Click passes one value per declared command option.
@cli.command("skill-run")
@click.argument("skill_path")
@click.option("--harness", required=True, type=click.Choice((*HARNESS_ORDER, "agy")))
@click.option(
    "--task-file", type=click.Path(path_type=Path, exists=True, dir_okay=False)
)
@click.option("--model")
@click.option("--model-chain")
@click.option("--model-fallback", type=click.Choice(("auto", "confirm")))
@click.option("--recovery-id")
@click.option("--expected-version", type=int)
@click.option("--fallback-decision", type=click.Choice(("approve", "reject", "auto")))
@click.option("--replacement-tier")
@click.option("--replacement-mode", type=click.Choice(("auto", "confirm")))
@click.option("--non-interactive", is_flag=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def skill_run(
    context: click.Context,
    skill_path: str,
    harness: str,
    task_file: Path | None,
    model: str | None,
    model_chain: str | None,
    model_fallback: str | None,
    recovery_id: str | None,
    expected_version: int | None,
    fallback_decision: str | None,
    replacement_tier: str | None,
    replacement_mode: str | None,
    non_interactive: bool,
    as_json: bool,
) -> None:
    """Run one skill through an explicit model-aware native handoff."""
    try:
        config_path = files("manifest_agent.data").joinpath("model_policy.yml")
        if not config_path.is_file():
            config_path = (
                Path(__file__).parents[2] / "configs/claude/config/model_policy.yml"
            )
        outcome = execute_skill_command(
            skill=skill_path,
            harness=harness,
            task_stream=sys.stdin.buffer,
            config_path=config_path,
            task_file=task_file,
            model=model,
            model_chain=model_chain,
            model_fallback=model_fallback,
            recovery_id=recovery_id,
            expected_version=expected_version,
            fallback_decision=fallback_decision,
            replacement_tier=replacement_tier,
            replacement_mode=replacement_mode,
            non_interactive=non_interactive,
            as_json=as_json,
            confirm_callback=click.confirm,
        )
    except (OSError, SkillRunExecutionError, UnicodeError, ValueError) as error:
        raise click.UsageError(str(error)) from error
    click.echo(
        json.dumps(outcome.payload, sort_keys=True)
        if as_json
        else "\n".join(outcome.text)
    )
    if outcome.exit_code:
        context.exit(outcome.exit_code)


def main() -> None:
    """Run the console entry point."""
    cli()
