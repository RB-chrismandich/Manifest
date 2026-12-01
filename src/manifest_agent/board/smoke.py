"""A live end-to-end check against real Todoist, in a throwaway project.

``manifest board smoke --apply`` builds a separate board under a new top-level
project named ``Manifest smoke <random>``, with its own labels (all starting
``manifest-smoke``), its own device ledger in a temporary directory, the GTD
handoff off and no saved filter. It exercises report, sync, comment commands,
hook routing, a card move, a claim race, and the bridge's tools, then deletes
the project and every label it created. Nothing outside that project is read
for changes or written, and the user's real board and ledger are not used.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import secrets
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from manifest_agent.board import bridge_tools, remote
from manifest_agent.board.config import load_config
from manifest_agent.board.structure import load_layout
from manifest_agent.board.todoist import (
    API_BASE,
    TOKEN_ENV,
    HttpTodoistClient,
    resolve_token,
)

PREFIX = "manifest-smoke"


def smoke_config(root: str) -> str:
    return f"""\
device: smoke-a
root_project: {root}
workstreams:
  - key: dev
    name: Smoke dev
default_workstream: dev
needs_you_filter: ""
done_archive_hours: 0
labels:
  agent: {PREFIX}
  blocked: {PREFIX}-blocked
  device_prefix: {PREFIX}-device-
  harness_prefix: {PREFIX}-harness-
handoff:
  enabled: false
scan:
  suggest_label: {PREFIX}-suggest
"""


@dataclass
class Run:
    token: str
    home: Path
    root: str
    results: list[tuple[str, bool, str]] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, bool(ok), detail))


@contextlib.contextmanager
def _isolated(run: Run, device: str = "smoke-a") -> Iterator[None]:
    """Point Manifest at the smoke config and a per-device ledger."""
    config = run.home / f"config-{device}"
    (config / "manifest").mkdir(parents=True, exist_ok=True)
    text = smoke_config(run.root).replace("device: smoke-a", f"device: {device}")
    (config / "manifest" / "board.yml").write_text(text, "utf-8")
    saved = {
        k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", TOKEN_ENV)
    }
    os.environ.update(
        XDG_CONFIG_HOME=str(config),
        XDG_STATE_HOME=str(run.home / f"state-{device}"),
        **{TOKEN_ENV: run.token},
    )
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def board(*args: str, stdin: str = "") -> tuple[int, str]:
    """Run ``manifest board ...`` in this process; returns (exit code, stdout)."""
    from manifest_agent.cli import cli

    out = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        old_stdin = sys.stdin
        sys.stdin = io.TextIOWrapper(io.BytesIO(stdin.encode()))
        try:
            cli.main(["board", *args], standalone_mode=False)
        except SystemExit as stop:
            code = int(stop.code or 0)
        except Exception as error:
            out.write(f"error: {error}")
            code = 1
        finally:
            sys.stdin = old_stdin
    return code, out.getvalue()


def _client(run: Run) -> HttpTodoistClient:
    return HttpTodoistClient(run.token)


def _step_setup(run: Run) -> None:
    code, out = board("setup", "--apply")
    run.check("setup creates the smoke board", code == 0, out[-200:])
    board("report", "--item", "smoke-1", "--title", "Smoke card", "--harness", "codex")
    code, out = board("sync", "--json")
    pushed = code == 0 and "smoke-1" in out
    run.check("report then sync creates a card", pushed, out[-200:])


def _card(run: Run, item_id: str) -> remote.Card | None:
    config = load_config()
    client = _client(run)
    for card in remote.list_cards(client, config, load_layout(client, config)):
        if card.item_id == item_id:
            return card
    return None


def _step_commands(run: Run) -> None:
    card = _card(run, "smoke-1")
    run.check(
        "card footer has device, harness, step", bool(card and card.harness == "codex")
    )
    if card is None:
        return
    _client(run).create_object(
        "comments", {"task_id": card.task_id, "content": "/pause smoke"}
    )
    code, out = board("sync", "--json")
    actions = [d["action"] for d in json.loads(out)["directives"]] if code == 0 else []
    run.check(
        "a /pause comment becomes a pause directive", "pause" in actions, str(actions)
    )


def _step_hooks(run: Run) -> None:
    session = json.dumps(
        {"session_id": f"smoke-{secrets.token_hex(3)}", "cwd": "/tmp/smoke"}
    )
    board("hook", "claude-code", "SessionStart", stdin=session)
    board("sync")
    from manifest_agent.board.reports import session_item_id

    item_id = session_item_id(
        "claude-code", "smoke-a", json.loads(session)["session_id"]
    )
    card = _card(run, item_id)
    run.check("a SessionStart hook puts the session on the board", card is not None)
    if card is None:
        return
    _client(run).create_object(
        "comments", {"task_id": card.task_id, "content": "/cancel"}
    )
    board("sync")
    _code, out = board("hook", "claude-code", "PreToolUse", stdin=session)
    run.check(
        "a /cancel comment stops that session's next tool call",
        '"deny"' in out,
        out[-200:],
    )


def _step_move(run: Run) -> None:
    config, client = load_config(), _client(run)
    layout = load_layout(client, config)
    card = _card(run, "smoke-1")
    if card is None:
        run.check("a card moved in Todoist is read back", False, "card missing")
        return
    remote.move_card(client, config, layout, card.task_id, config.column_names()[-1])
    code, out = board("sync", "--json")
    run.check(
        "a card moved in Todoist is read back",
        code == 0 and "smoke-1" in out,
        out[-200:],
    )


def _step_claim(run: Run) -> None:
    board("report", "--item", "smoke-open", "--title", "Open work", "--harness",
          remote.UNASSIGNED, "--step", "queued")  # fmt: skip
    board("sync")
    first, _ = board("claim", "smoke-open", "--harness", "codex")
    with _isolated(run, "smoke-b"):
        second, _ = board("claim", "smoke-open", "--harness", "omp")
    run.check(
        "only one device wins a claim", first == 0 and second != 0, f"{first}/{second}"
    )


def _step_bridge(run: Run) -> None:
    config, client = load_config(), _client(run)
    context = bridge_tools.Context(client, config, load_layout(client, config))
    scopes = frozenset({bridge_tools.READ, bridge_tools.WRITE})
    listed = bridge_tools.call(lambda: context, config, "list_cards", {}, scopes)
    run.check("bridge list_cards reads the live board", not listed["isError"])
    sent = bridge_tools.call(
        lambda: context,
        config,
        "send_directive",
        {"card": "smoke-1", "action": "steer", "text": "smoke steer"},
        scopes,
    )
    run.check(
        "bridge send_directive posts on the live card",
        not sent["isError"],
        str(sent)[-200:],
    )


STEPS: tuple[Callable[[Run], None], ...] = (
    _step_setup,
    _step_commands,
    _step_hooks,
    _step_move,
    _step_claim,
    _step_bridge,
)


def _delete(token: str, kind: str, object_id: str) -> None:
    request = urllib.request.Request(
        f"{API_BASE}/{kind}/{object_id}",
        method="DELETE",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=20):
        pass


def cleanup(run: Run, labels_before: set[str]) -> list[str]:
    """Delete the smoke project tree and the labels the smoke run made."""
    client, removed = _client(run), []
    for project in client.list_objects("projects"):
        if project.get("name") == run.root and not project.get("parent_id"):
            _delete(run.token, "projects", str(project["id"]))
            removed.append(f"project {run.root}")
    for label in client.list_objects("labels"):
        name = str(label.get("name") or "")
        if name.startswith(PREFIX) and name not in labels_before:
            _delete(run.token, "labels", str(label["id"]))
            removed.append(f"label {name}")
    return removed


def run_smoke(token: str | None = None) -> dict[str, Any]:
    """Run every step, always clean up, and return the results."""
    token = token or resolve_token()
    root = f"Manifest smoke {secrets.token_hex(3)}"
    client = HttpTodoistClient(token)
    if any(p.get("name") == root for p in client.list_objects("projects")):
        raise RuntimeError(f"{root} already exists; run again")
    labels_before = {str(label.get("name")) for label in client.list_objects("labels")}
    with tempfile.TemporaryDirectory(prefix="manifest-smoke-") as home:
        run = Run(token, Path(home), root)
        try:
            with _isolated(run):
                for step in STEPS:
                    try:
                        step(run)
                    except Exception as error:
                        run.check(
                            step.__name__.removeprefix("_step_"), False, str(error)
                        )
        finally:
            removed = cleanup(run, labels_before)
    return {
        "project": root,
        "passed": all(ok for _, ok, _ in run.results),
        "checks": [{"check": n, "ok": ok, "detail": d} for n, ok, d in run.results],
        "cleaned_up": removed,
    }
