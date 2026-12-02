"""The manifest-ops save-hook checks also run from pre-commit and CI.

Only Claude Code and Cursor have a file-save hook. Everywhere else (agy, Codex,
Devin, OMP) version-pin and compose-commandments run only when the skill is
invoked, so the same checks are published as pre-commit hooks and wired into
this repository's own pre-commit config, which the CI changed-files gate runs.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "tools/pre_commit/compose_commandments.py"
SAVE_CHECK_IDS = {"version-pin", "compose-commandments"}

BAD_COMPOSE = """services:
  db:
    image: postgres:latest
"""


def _run(*files: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(WRAPPER), *map(str, files)],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )


def test_wrapper_blocks_on_findings(tmp_path: Path) -> None:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(BAD_COMPOSE, encoding="utf-8")

    result = _run(compose)

    assert result.returncode == 1
    assert "DC-001" in result.stdout


def test_wrapper_reports_unreadable_compose_as_unaudited(tmp_path: Path) -> None:
    broken = tmp_path / "compose.yaml"
    broken.write_text("services: [\n", encoding="utf-8")
    bad = tmp_path / "docker-compose.yml"
    bad.write_text(BAD_COMPOSE, encoding="utf-8")

    assert _run(broken, bad).returncode == 2


def test_wrapper_ignores_files_the_registry_does_not_claim(tmp_path: Path) -> None:
    other = tmp_path / "values.yaml"
    other.write_text(BAD_COMPOSE, encoding="utf-8")

    assert _run(other).returncode == 0
    assert _run().returncode == 0


def test_wrapper_leaves_no_bytecode_in_the_plugin_bundle(tmp_path: Path) -> None:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(BAD_COMPOSE, encoding="utf-8")
    _run(compose)

    assert not list((ROOT / "plugins/manifest-ops").rglob("__pycache__"))


def _hooks(document: object) -> dict[str, dict]:
    if isinstance(document, list):
        return {hook["id"]: hook for hook in document}
    return {
        hook["id"]: hook
        for repo in document["repos"]
        if repo["repo"] == "local"
        for hook in repo["hooks"]
    }


@pytest.mark.parametrize(
    "config", [".pre-commit-hooks.yaml", ".pre-commit-config.yaml"]
)
def test_both_checks_are_wired_to_existing_executables(config: str) -> None:
    hooks = _hooks(yaml.safe_load((ROOT / config).read_text(encoding="utf-8")))

    assert set(hooks) >= SAVE_CHECK_IDS
    for hook_id in SAVE_CHECK_IDS:
        hook = hooks[hook_id]
        script = next(
            token.strip("'")
            for token in hook["entry"].split()
            if token.strip("'").startswith(("plugins/", "tools/"))
        )
        assert os.access(ROOT / script, os.X_OK), script


@pytest.mark.parametrize(
    ("hook_id", "path", "matches"),
    [
        ("compose-commandments", "docker-compose.yml", True),
        ("compose-commandments", "deploy/compose.prod.yaml", True),
        ("compose-commandments", "docker-compose.override.yml", True),
        ("compose-commandments", "values.yaml", False),
        ("version-pin", "requirements.txt", True),
        ("version-pin", "tests/requirements-ci.txt", True),
        ("version-pin", "app/Dockerfile", True),
        ("version-pin", "Dockerfile.dev", True),
        ("version-pin", "api.Dockerfile", True),
        ("version-pin", "compose.yaml", True),
        ("version-pin", "README.md", False),
    ],
)
def test_published_file_patterns_cover_the_save_hook_filenames(
    hook_id: str, path: str, matches: bool
) -> None:
    for config in (".pre-commit-hooks.yaml", ".pre-commit-config.yaml"):
        hooks = _hooks(yaml.safe_load((ROOT / config).read_text(encoding="utf-8")))
        assert bool(re.search(hooks[hook_id]["files"], path)) is matches, config


def test_published_version_pin_blocks_and_repo_copy_stays_warn_only() -> None:
    published = _hooks(
        yaml.safe_load((ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8"))
    )
    local = _hooks(
        yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    )

    assert "|| true" not in published["version-pin"]["entry"]
    assert "|| true" in local["version-pin"]["entry"]
    assert local["version-pin"]["verbose"] is True
