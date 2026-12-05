"""Opt-in Todoist onboarding: 1Password via a fake ``op``, Todoist via the fake.

The fake ``op run`` resolves a reference from an in-memory vault and runs the
real ``manifest board setup`` child in-process with the secret in its
environment only, so every test exercises the real child and token resolver
without the network, a real 1Password account, or the live board.
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import manifest_agent.board.cli as board_cli
import manifest_agent.board.cli_onboard as cli_onboard
from manifest_agent.board import onboard
from manifest_agent.board.onboard import Completed
from manifest_agent.board.todoist import (
    TOKEN_ENV,
    TodoistError,
    credential_path,
    resolve_token,
)
from manifest_agent.cli import cli

# 40 hex characters, shaped like a real token (built so scanners skip it).
RESOLVED = "0123456789abcdef" * 2 + "01234567"
REF = "op://Private/Todoist API/credential"
CONCEALED = "<concealed by 1Password>"


class _Refused:
    """A Todoist client for a token Todoist does not accept."""

    def __getattr__(self, name):
        def call(*args, **kwargs):
            raise TodoistError("POST /sync: HTTP 401")

        return call


class FakeOp:
    """``op run -- CHILD``: resolve $TODOIST_API_TOKEN, mask it, run CHILD."""

    def __init__(self, vault: dict[str, str]):
        self.vault = vault
        self.state = "unlocked"
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.extra_stderr = ""

    def __call__(self, argv, env):
        argv, env = list(argv), dict(env)
        self.calls.append((argv, env))
        assert argv[1:3] == ["run", "--"]
        if self.state == "locked":
            return Completed(
                1, "", "[ERROR] 2026/12/02 00:00:00 You are not currently signed in."
            )
        if self.state == "signed_out":
            # What a signed-out op printed on a real Mac (Dec 4 review).
            return Completed(1, "", "[ERROR] 2026/12/04 00:00:00 authorization timeout")
        if self.state == "denied":
            return Completed(
                1, "", "[ERROR] 2026/12/02 00:00:00 authorization prompt dismissed"
            )
        ref = env.get(TOKEN_ENV, "")
        if ref not in self.vault:
            return Completed(
                1,
                "",
                "[ERROR] 2026/12/02 00:00:00 could not resolve secret reference: "
                f"isn't an item in the vault {self.extra_stderr}",
            )
        secret = self.vault[ref]
        child = argv[3:]
        assert child[:4] == [sys.executable, "-m", "manifest_agent", "board"]
        result = CliRunner().invoke(cli, child[3:], env={**env, TOKEN_ENV: secret})
        mask = lambda text: text.replace(secret, CONCEALED)  # noqa: E731
        return Completed(result.exit_code, mask(result.stdout), mask(result.stderr))


@pytest.fixture
def op_path(tmp_path, monkeypatch):
    """Put an ``op`` executable on PATH (only its presence matters)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    op = bin_dir / "op"
    op.write_text("#!/bin/sh\nexit 99\n", "utf-8")
    op.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    return op


@pytest.fixture
def fake_op(op_path, fake, monkeypatch):
    vault = {REF: RESOLVED}
    op = FakeOp(vault)
    monkeypatch.setattr(onboard, "default_runner", op)
    tokens: list[str] = []

    def factory():
        token = resolve_token()
        tokens.append(token)
        return fake if token == RESOLVED else _Refused()

    monkeypatch.setattr(board_cli, "client_factory", factory)
    op.tokens = tokens
    return op


def onboard_cli(*args):
    return CliRunner().invoke(cli, ["board", "onboard", *args])


def writes(fake):
    return [call for call in fake.calls if call[0] != "read"]


# -- preview versus apply ------------------------------------------------------


def test_preview_checks_access_and_writes_nothing(xdg, fake, fake_op):
    result = onboard_cli("--op-ref", REF)

    assert result.exit_code == 0, result.output
    assert "Todoist access ok, token from 1Password" in result.output
    assert "would create: create project 'Agents'" in result.output
    assert "would save the reference" in result.output
    assert "re-run with --apply" in result.output
    assert "no sync schedule was installed" in result.output
    assert writes(fake) == []
    assert not credential_path().exists()
    assert fake_op.tokens == [RESOLVED]  # only the child saw the token
    argv, env = fake_op.calls[0]
    assert argv[0].endswith("/op")
    assert argv[3:] == [
        sys.executable,
        "-m",
        "manifest_agent",
        "board",
        "setup",
        "--check-access",
        "--json",
    ]
    assert env[TOKEN_ENV] == REF
    assert RESOLVED not in result.output


def test_apply_creates_the_board_and_saves_only_the_reference(xdg, fake, fake_op):
    result = onboard_cli("--op-ref", REF, "--apply")

    assert result.exit_code == 0, result.output
    assert "--apply" in fake_op.calls[0][0]
    assert ("create", "projects") in fake.calls
    assert "saved the reference (not the token)" in result.output
    path = credential_path()
    text = path.read_text("utf-8")
    assert REF in text and RESOLVED not in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not (path.parent / "todoist.token").exists()


def test_rerunning_apply_preserves_settings_and_creates_no_duplicates(
    xdg, fake, fake_op
):
    board_yml = credential_path().parent / "board.yml"
    before = board_yml.read_text("utf-8")
    assert onboard_cli("--op-ref", REF, "--apply").exit_code == 0
    path = credential_path()
    path.write_text(path.read_text("utf-8") + "note: keep me\n", "utf-8")
    projects = len(fake.objects["projects"])
    fake.calls.clear()

    again = onboard_cli("--apply")  # the saved reference is reused

    assert again.exit_code == 0, again.output
    assert "board is up to date" in again.output
    assert writes(fake) == []
    assert len(fake.objects["projects"]) == projects
    assert "note: keep me" in path.read_text("utf-8")
    assert board_yml.read_text("utf-8") == before
    assert "saved the reference" not in again.output


def test_a_new_reference_replaces_the_old_one_on_apply_only(xdg, fake, fake_op):
    other = "op://Work/Todoist/token"
    fake_op.vault[other] = RESOLVED
    assert onboard_cli("--op-ref", REF, "--apply").exit_code == 0

    preview = onboard_cli("--op-ref", other)
    assert "would save the reference" in preview.output
    assert REF in credential_path().read_text("utf-8")

    assert onboard_cli("--op-ref", other, "--apply").exit_code == 0
    assert other in credential_path().read_text("utf-8")


def test_forget_removes_the_reference_without_calling_op(xdg, fake, fake_op):
    assert onboard_cli("--op-ref", REF, "--apply").exit_code == 0
    calls = len(fake_op.calls)

    result = onboard_cli("--forget")

    assert result.exit_code == 0, result.output
    assert not credential_path().exists()
    assert len(fake_op.calls) == calls


# -- credential failures stop before any Todoist write -----------------------


def test_missing_op_stops_with_advice(xdg, fake, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)

    result = onboard_cli("--op-ref", REF, "--apply")

    assert result.exit_code != 0
    assert "1Password CLI (op) was not found" in result.output
    assert "Nothing was sent to Todoist" in result.output
    assert fake.calls == []
    assert not credential_path().exists()


@pytest.mark.parametrize(
    ("state", "ref", "expected"),
    [
        ("locked", REF, "1Password is locked, op is not signed in"),
        ("signed_out", REF, "approval prompt timed out"),
        ("denied", REF, "1Password denied access"),
        ("unlocked", "op://Private/No such item/credential", "could not resolve"),
    ],
)
def test_op_failures_stop_before_todoist(xdg, fake, fake_op, state, ref, expected):
    fake_op.state = state

    result = onboard_cli("--op-ref", ref, "--apply")

    assert result.exit_code != 0
    assert expected in result.output
    assert "Nothing was sent to Todoist" in result.output
    assert fake.calls == []
    assert fake_op.tokens == []
    assert not credential_path().exists()


@pytest.mark.parametrize("apply", [False, True])
def test_an_op_run_timeout_says_what_may_have_happened(
    xdg, fake, op_path, monkeypatch, apply
):
    monkeypatch.setattr(
        onboard,
        "default_runner",
        lambda argv, env: Completed(124, "", onboard._TIMED_OUT),
    )

    result = onboard_cli("--op-ref", REF, *(["--apply"] if apply else []))

    assert result.exit_code != 0
    assert "did not finish within 5 minutes" in result.output
    if apply:
        # The child may have been creating the board when it was stopped.
        assert "partly created" in result.output
        assert "Nothing was" not in result.output
        assert "reference was not saved" in result.output
    else:
        assert "nothing was written to Todoist" in result.output
    assert not credential_path().exists()


def test_a_damaged_saved_reference_is_replaced_by_a_new_one(xdg, fake, fake_op):
    path = credential_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("source: 1password\nop_ref: [not, a, reference\n", "utf-8")

    stuck = onboard_cli()
    assert stuck.exit_code != 0
    assert "is damaged" in stuck.output
    assert "--forget" in stuck.output
    assert fake_op.calls == []

    preview = onboard_cli("--op-ref", REF)
    assert preview.exit_code == 0, preview.output
    assert "would save the reference" in preview.output

    applied = onboard_cli("--op-ref", REF, "--apply")
    assert applied.exit_code == 0, applied.output
    assert onboard.load_setting() == onboard.CredentialSetting("1password", REF)


def test_a_malformed_reference_is_refused_without_echoing_it(xdg, fake, fake_op):
    result = onboard_cli("--op-ref", RESOLVED, "--apply")  # a pasted token

    assert result.exit_code != 0
    assert "not a 1Password secret reference" in result.output
    assert RESOLVED not in result.output
    assert fake_op.calls == []
    assert fake.calls == []


def test_a_token_todoist_rejects_stops_before_any_write(xdg, fake, fake_op):
    fake_op.vault[REF] = "f" * 40  # resolves, but Todoist refuses it

    result = onboard_cli("--op-ref", REF, "--apply")

    assert result.exit_code != 0
    assert "Todoist rejected the token from 1Password" in result.output
    assert fake.calls == []
    assert not credential_path().exists()
    assert "f" * 40 not in result.output


# -- secret redaction ------------------------------------------------------------


def test_secrets_in_op_errors_are_redacted(xdg, fake, fake_op):
    fake_op.extra_stderr = RESOLVED

    result = onboard_cli("--op-ref", "op://Private/Missing/credential")

    assert result.exit_code != 0
    assert RESOLVED not in result.output
    assert "[redacted]" in result.output


def test_redact_removes_known_and_token_like_values():
    text = f"token={RESOLVED} other=hunter2 ref={REF}"
    assert onboard.redact(text, ["hunter2"]) == (
        f"token=[redacted] other=[redacted] ref={REF}"
    )


# -- behaviour without 1Password is unchanged ---------------------------------------


def test_without_a_reference_the_environment_token_is_used(
    xdg, fake, monkeypatch, op_path
):
    calls = []
    monkeypatch.setattr(onboard, "default_runner", lambda *a: calls.append(a))
    monkeypatch.setenv(TOKEN_ENV, RESOLVED)
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)

    preview = onboard_cli()
    assert preview.exit_code == 0, preview.output
    assert "token from $TODOIST_API_TOKEN" in preview.output
    assert writes(fake) == []

    applied = onboard_cli("--apply")
    assert applied.exit_code == 0, applied.output
    assert ("create", "projects") in fake.calls
    assert calls == []  # op never ran
    assert not credential_path().exists()
    assert RESOLVED not in preview.output + applied.output


def test_without_a_reference_the_private_token_file_is_used(xdg, fake, monkeypatch):
    token = credential_path().parent / "todoist.token"
    token.write_text(RESOLVED, "utf-8")
    token.chmod(0o600)
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)

    result = onboard_cli()

    assert result.exit_code == 0, result.output
    assert "token from the private token file" in result.output
    assert resolve_token() == RESOLVED


def test_resolve_token_is_unchanged_until_1password_is_selected(xdg, monkeypatch):
    with pytest.raises(TodoistError, match="set \\$TODOIST_API_TOKEN or create"):
        resolve_token()
    monkeypatch.setenv(TOKEN_ENV, RESOLVED)
    assert resolve_token() == RESOLVED


def test_resolve_token_points_a_1password_host_at_op_run(xdg, monkeypatch):
    onboard.save_setting(onboard.CredentialSetting("1password", REF))
    with pytest.raises(TodoistError, match="op-run"):
        resolve_token()
    monkeypatch.setenv(TOKEN_ENV, REF)  # a reference is never sent as a token
    with pytest.raises(TodoistError, match="1Password reference, not a token"):
        resolve_token()
    monkeypatch.setenv(TOKEN_ENV, RESOLVED)
    assert resolve_token() == RESOLVED


def test_setup_still_works_without_check_access(xdg, fake, monkeypatch):
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    result = CliRunner().invoke(cli, ["board", "setup"])
    assert result.exit_code == 0, result.output
    assert "would create" in result.output
    assert "access" not in result.output


# -- op-run --------------------------------------------------------------------


def test_op_run_needs_a_saved_reference(xdg, op_path):
    result = CliRunner().invoke(cli, ["board", "op-run", "--", "sync"])
    assert result.exit_code != 0
    assert "no 1Password reference saved" in result.output


def test_op_run_wraps_the_board_command_in_op_run(xdg, op_path, monkeypatch):
    onboard.save_setting(onboard.CredentialSetting("1password", REF))
    monkeypatch.setenv(TOKEN_ENV, "stale-value")
    seen = {}

    class Done:
        returncode = 3

    def fake_run(argv, env, check):
        seen.update(argv=argv, env=env)
        return Done()

    monkeypatch.setattr(cli_onboard.subprocess, "run", fake_run)
    result = CliRunner().invoke(cli, ["board", "op-run", "--", "sync", "--quiet"])

    assert result.exit_code == 3
    assert seen["argv"] == [
        str(op_path),
        "run",
        "--",
        sys.executable,
        "-m",
        "manifest_agent",
        "board",
        "sync",
        "--quiet",
    ]
    assert seen["env"][TOKEN_ENV] == REF


# -- default installs never reach onboarding ------------------------------------------


def test_only_the_board_commands_reach_onboarding():
    """Bootstrap, install, update and the schedule never import onboarding."""
    root = Path(onboard.__file__).resolve().parents[1]
    allowed = {"board/onboard.py", "board/cli_onboard.py", "board/cli.py"}
    offenders = []
    for path in root.rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        text = path.read_text("utf-8")
        if rel not in allowed and (
            "board.onboard" in text or "cli_onboard" in text or '"op"' in text
        ):
            offenders.append(rel)
    assert offenders == []
    schedule = (root / "board" / "schedule.py").read_text("utf-8")
    assert "op-run" not in schedule and "onboard" not in schedule
