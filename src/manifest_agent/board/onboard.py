"""Opt-in Todoist onboarding that keeps the token in 1Password.

``manifest board onboard`` (and ``./bootstrap.sh --setup-todoist``, which
calls it) confirms that this host can read Todoist, then previews the board
that ``manifest board setup`` would create. Only ``--apply`` creates anything.

With a 1Password secret reference (``op://vault/item/field``) the token never
reaches this process or the disk: ``op run`` resolves the reference into
``$TODOIST_API_TOKEN`` for one child process, ``manifest board setup
--check-access``, and only the reference is saved, in
``$XDG_CONFIG_HOME/manifest/todoist-credential.yml``. Without a reference the
existing ``$TODOIST_API_TOKEN`` / private token file lookup is used unchanged.

Nothing here runs unless asked: bootstrap, ``manifest install``/``update`` and
the sync schedule never call ``op`` or Todoist through this module.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from manifest_agent.board.todoist import TOKEN_ENV, credential_path

SOURCE_1PASSWORD = "1password"
# op://vault/item/field or op://vault/item/section/field. Names may contain
# spaces; slashes, control characters and query strings are not accepted.
_REF = re.compile(r"^op://[^/\x00-\x1f?]+/[^/\x00-\x1f?]+(?:/[^/\x00-\x1f?]+){1,2}$")
# Long opaque strings that look like credentials (a Todoist token is 40 hex).
_TOKEN_LIKE = re.compile(r"[A-Za-z0-9_\-]{32,}")
_OP_TIMEOUT = 300.0  # op may wait on a biometric or password prompt
# What default_runner returns as stderr when op run is stopped at _OP_TIMEOUT.
_TIMED_OUT = "\x00manifest: op run timed out\x00"

Runner = Callable[[Sequence[str], Mapping[str, str]], "Completed"]


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: str
    stderr: str


class OnboardError(RuntimeError):
    """Onboarding stopped. ``kind`` names the cause; the text has no secrets."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class CredentialSetting:
    source: str
    op_ref: str


# -- the saved reference ---------------------------------------------------------


def validate_ref(value: str) -> str:
    """Return a well-formed ``op://`` reference. Never echoes a bad value,
    because a pasted token is the likeliest mistake."""
    ref = value.strip()
    if not _REF.match(ref):
        raise OnboardError(
            "invalid_ref",
            "not a 1Password secret reference (expected op://vault/item/field; "
            "in 1Password use Copy Secret Reference on the field). The value "
            "you gave was not printed.",
        )
    return ref


def _damaged(path: Path) -> OnboardError:
    return OnboardError(
        "config",
        f"the saved 1Password reference in {path} is damaged. Replace it with "
        "`manifest board onboard --op-ref op://vault/item/field --apply`, or "
        "remove it with `manifest board onboard --forget`.",
    )


def load_setting(env: Mapping[str, str] | None = None) -> CredentialSetting | None:
    path = credential_path(env)
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise _damaged(path) from error
    if not isinstance(data, dict) or data.get("source") != SOURCE_1PASSWORD:
        raise _damaged(path)
    try:
        ref = validate_ref(str(data.get("op_ref") or ""))
    except OnboardError as error:
        raise _damaged(path) from error
    return CredentialSetting(SOURCE_1PASSWORD, ref)


def save_setting(
    setting: CredentialSetting, env: Mapping[str, str] | None = None
) -> bool:
    """Write the reference (never a token), mode 600. Keys this module does
    not own are kept. Returns False when the file already says the same."""
    path = credential_path(env)
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = yaml.safe_load(path.read_text("utf-8")) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            loaded = {}  # a damaged file is replaced, not merged
        if isinstance(loaded, dict):
            data = loaded
    if data.get("source") == setting.source and data.get("op_ref") == setting.op_ref:
        return False
    data.update(source=setting.source, op_ref=setting.op_ref)
    body = (
        "# Written by `manifest board onboard`. Holds a 1Password secret\n"
        "# reference, never the Todoist token itself.\n"
        + yaml.safe_dump(data, sort_keys=True)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".todoist-credential.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(body)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return True


def forget_setting(env: Mapping[str, str] | None = None) -> bool:
    path = credential_path(env)
    if not path.is_file():
        return False
    path.unlink()
    return True


# -- redaction and op errors -----------------------------------------------------


def redact(text: str, secrets: Sequence[str] = ()) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return _TOKEN_LIKE.sub("[redacted]", text)


_NO_WRITES = "Nothing was sent to Todoist."
_OP_CAUSES = (
    (
        "op_locked",
        (
            "not currently signed in",
            # A signed-out op waits for the app's approval and then gives up.
            "authorization timeout",
            "timed out waiting",
            "not signed in",
            "session expired",
            "no accounts configured",
            "locked",
            "unlock",
            "cannot connect to 1password",
            "connecting to desktop app",
        ),
        "1Password is locked, op is not signed in, or its approval prompt timed "
        "out. Unlock the 1Password app (or run `op signin`), approve the prompt "
        "when it appears, and re-run.",
    ),
    (
        "op_denied",
        (
            "dismissed",
            "denied",
            "not authorized",
            "unauthorized",
            "forbidden",
            "permission",
        ),
        "1Password denied access to the reference. Approve the prompt, or "
        "use an account that can read that vault, and re-run.",
    ),
    (
        "invalid_ref",
        (
            "secret reference",
            "isn't an item",
            "isn't a vault",
            "isn't a field",
            "could not find",
            "no item",
            "not found",
            "invalid",
        ),
        "1Password could not resolve the reference. Copy it again with Copy "
        "Secret Reference on the token's field, and re-run.",
    ),
)


def _first_line(text: str, prefix: str) -> str:
    for line in text.splitlines():
        if prefix in line:
            return line.strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def classify_op_failure(stderr: str) -> OnboardError:
    detail = redact(_first_line(stderr, "[ERROR]"))[:300]
    lowered = stderr.lower()
    kind, advice = next(
        (
            (cause, text)
            for cause, needles, text in _OP_CAUSES
            if any(needle in lowered for needle in needles)
        ),
        ("op_failed", "op run failed."),
    )
    suffix = f" (op said: {detail})" if detail else ""
    return OnboardError(kind, f"{advice} {_NO_WRITES}{suffix}")


def _child_failure(stderr: str) -> OnboardError:
    detail = redact(_first_line(stderr, "Error:"))
    detail = detail.removeprefix("Error:").strip() or "manifest board setup failed"
    if "HTTP 401" in detail or "HTTP 403" in detail:
        return OnboardError(
            "todoist_auth",
            "Todoist rejected the token from 1Password. Put a current API token "
            "(Todoist Settings > Integrations > Developer) in that field and "
            f"re-run. Nothing was written to Todoist. ({detail})",
        )
    return OnboardError("todoist", detail)


# -- running the setup child under op run --------------------------------------


def find_op(env: Mapping[str, str]) -> str:
    found = shutil.which("op", path=env.get("PATH"))
    if not found:
        raise OnboardError(
            "op_missing",
            "1Password CLI (op) was not found on PATH. Install it and turn on "
            "Settings > Developer > Integrate with 1Password CLI in the app, "
            f"then re-run. {_NO_WRITES}",
        )
    return found


def default_runner(argv: Sequence[str], env: Mapping[str, str]) -> Completed:
    try:
        done = subprocess.run(
            list(argv),
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=_OP_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Completed(124, "", _TIMED_OUT)
    return Completed(done.returncode, done.stdout, done.stderr)


def board_argv(args: Sequence[str]) -> list[str]:
    """This interpreter's ``manifest board ARGS`` (same install, same code)."""
    return [sys.executable, "-m", "manifest_agent", "board", *args]


def op_env(ref: str, base: Mapping[str, str]) -> dict[str, str]:
    """The child's environment: the reference stands in for the token, and
    ``op run`` swaps in the secret for that one process only."""
    env = {key: value for key, value in base.items() if key != TOKEN_ENV}
    env[TOKEN_ENV] = ref
    return env


def _timed_out(apply: bool) -> OnboardError:
    minutes = int(_OP_TIMEOUT // 60)
    if not apply:
        return OnboardError(
            "timeout",
            f"op run did not finish within {minutes} minutes and was stopped. "
            "1Password may have been waiting for you to unlock or approve. "
            "This was a preview, so nothing was written to Todoist.",
        )
    return OnboardError(
        "timeout",
        f"op run did not finish within {minutes} minutes and was stopped. "
        "1Password may have been waiting for you to unlock or approve, or the "
        "board may have been partly created. The reference was not saved. "
        "Re-run without --apply to see what is left; setup never creates "
        "duplicates.",
    )


def setup_via_op(
    ref: str,
    apply: bool,
    *,
    env: Mapping[str, str] | None = None,
    runner: Runner | None = None,
) -> dict[str, Any]:
    """Run ``board setup --check-access`` under ``op run``.

    The child confirms access with a read-only call before it plans, and
    writes only with ``apply``. Any op failure stops before the child runs.
    """
    base = dict(os.environ if env is None else env)
    op = find_op(base)
    child = board_argv(
        ["setup", "--check-access", "--json", *(["--apply"] if apply else [])]
    )
    run = runner or default_runner
    done = run([op, "run", "--", *child], op_env(ref, base))
    if done.stderr == _TIMED_OUT:
        raise _timed_out(apply)
    if done.returncode != 0:
        if "[ERROR]" in done.stderr or "Error:" not in done.stderr:
            raise classify_op_failure(done.stderr)
        raise _child_failure(done.stderr)
    for line in reversed(done.stdout.splitlines()):
        if line.startswith("{"):
            try:
                payload = json.loads(line)
            except ValueError:
                break
            if isinstance(payload, dict) and payload.get("access") == "ok":
                return payload
    raise OnboardError("op_failed", f"op run gave no setup result. {_NO_WRITES}")


def credential_label(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    if source.get(TOKEN_ENV, "").strip():
        return "environment"
    return "file"
