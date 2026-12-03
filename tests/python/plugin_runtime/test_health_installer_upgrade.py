"""Upgrade and retirement isolation tests for the install_health_reporting.py installer."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.python.plugin_runtime.health_test_helpers import (
    isolated_env,
    run_script,
)
from tests.python.plugin_runtime.health_test_helpers import (
    repo_root as _repo_root,
)
from tests.python.plugin_runtime.test_health_installer import (
    _copy_health_source,
    _install,
    _installer,
    _seed_claude_settings,
    _write_health_tool_fakes,
)


@pytest.fixture
def repo_root() -> Path:
    return _repo_root()


def _installed_health(
    repo_root: Path, tmp_path: Path
) -> tuple[Path, dict[str, str], Path, Path]:
    source_root = _copy_health_source(repo_root, tmp_path / "source")
    env = isolated_env(tmp_path)
    _write_health_tool_fakes(tmp_path, env)
    _seed_claude_settings(env)
    _install(source_root, env, tmp_path)
    runtime_root = Path(env["XDG_DATA_HOME"]) / "manifest/health"
    receipt_path = Path(env["XDG_STATE_HOME"]) / "manifest/health/installation.json"
    return source_root, env, runtime_root, receipt_path


def test_health_installer_cleans_up_owned_retired_file_on_upgrade(
    repo_root: Path, tmp_path: Path
) -> None:
    source_root, env, runtime_root, receipt_path = _installed_health(
        repo_root, tmp_path
    )

    retired_file = runtime_root / "plugin_reconcile.py"
    retired_content = b"# retired reconcile script\n"
    retired_file.write_bytes(retired_content)
    digest = hashlib.sha256(retired_content).hexdigest()

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["files"]["plugin_reconcile.py"] = {
        "source": str(retired_file.resolve()),
        "destination": str(retired_file.resolve()),
        "source_sha256": digest,
        "destination_sha256": digest,
    }
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    _install(source_root, env, tmp_path)
    assert not retired_file.exists()


def test_health_installer_upgrades_a_receipt_from_before_delegate_retirement(
    repo_root: Path, tmp_path: Path
) -> None:
    """A receipt that still owns the Stop-hook smoke upgrades cleanly.

    manifest-delegate's retirement removed hook_smoke*.py from the runtime and
    the hook_hashes block from receipts; an older install must not be refused
    and must lose its now-orphaned copies.
    """
    source_root, env, runtime_root, receipt_path = _installed_health(
        repo_root, tmp_path
    )

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    retired_files = []
    for name in ("hook_smoke.py", "hook_smoke_support.py"):
        retired_file = runtime_root / name
        content = f"# {name}\n".encode()
        retired_file.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        receipt["files"][name] = {
            "source": str(retired_file.resolve()),
            "destination": str(retired_file.resolve()),
            "source_sha256": digest,
            "destination_sha256": digest,
        }
        retired_files.append(retired_file)
    receipt["hook_hashes"] = {"hooks.json": "a" * 64}
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    _install(source_root, env, tmp_path)

    assert not any(path.exists() for path in retired_files)
    upgraded = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert "hook_hashes" not in upgraded
    assert not {"hook_smoke.py", "hook_smoke_support.py"} & set(upgraded["files"])


def test_health_installer_refuses_to_clean_up_modified_retired_file_on_upgrade(
    repo_root: Path, tmp_path: Path
) -> None:
    source_root, env, runtime_root, receipt_path = _installed_health(
        repo_root, tmp_path
    )

    retired_file = runtime_root / "plugin_reconcile.py"
    retired_file.write_bytes(b"# modified locally\n")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["files"]["plugin_reconcile.py"] = {
        "source": str(retired_file.resolve()),
        "destination": str(retired_file.resolve()),
        "source_sha256": "0" * 64,
        "destination_sha256": "0" * 64,
    }
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    result = run_script(
        _installer(source_root),
        "--source-root",
        str(source_root),
        "--install",
        env=env,
        cwd=tmp_path,
    )
    assert result.returncode != 0
    assert (
        "refusing to replace" in result.stderr
        or "refusing" in result.stderr
        or "destination" in result.stderr
    )
    assert retired_file.exists()


@pytest.mark.parametrize(
    "runtime_name",
    [
        "env_check_native.py",
        "health_install_scheduler.py",
        "health_install_scheduler_systemd.py",
    ],
)
def test_health_installer_upgrades_receipt_missing_split_runtime_file(
    repo_root: Path, tmp_path: Path, runtime_name: str
) -> None:
    """Older receipts omit newly split runtime files; upgrade must pass."""
    source_root, env, runtime_root, receipt_path = _installed_health(
        repo_root, tmp_path
    )

    (runtime_root / runtime_name).unlink()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["files"].pop(runtime_name)
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    _install(source_root, env, tmp_path)
    assert (runtime_root / runtime_name).exists()


@pytest.mark.parametrize(
    "runtime_name",
    [
        "env_check_native.py",
        "health_install_scheduler.py",
        "health_install_scheduler_systemd.py",
    ],
)
def test_health_installer_uninstalls_receipt_missing_split_runtime_file(
    repo_root: Path, tmp_path: Path, runtime_name: str
) -> None:
    """Uninstall accepts receipts predating these runtime file splits."""
    source_root, env, _runtime_root, receipt_path = _installed_health(
        repo_root, tmp_path
    )

    runtime_root = Path(env["XDG_DATA_HOME"]) / "manifest/health"
    (runtime_root / runtime_name).unlink()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["files"].pop(runtime_name)
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    result = run_script(
        _installer(source_root),
        "--source-root",
        str(source_root),
        "--uninstall",
        env=env,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert not receipt_path.exists()


def test_health_installer_rejects_an_unknown_runtime_file_in_the_receipt(
    repo_root: Path, tmp_path: Path
) -> None:
    """Retired rows are tolerated; any other unknown runtime row is refused."""
    source_root, env, runtime_root, receipt_path = _installed_health(
        repo_root, tmp_path
    )

    stray = runtime_root / "not_a_runtime_source.py"
    content = b"# stray\n"
    stray.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["files"]["not_a_runtime_source.py"] = {
        "source": str(stray.resolve()),
        "destination": str(stray.resolve()),
        "source_sha256": digest,
        "destination_sha256": digest,
    }
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    result = run_script(
        _installer(source_root),
        "--source-root",
        str(source_root),
        "--install",
        env=env,
        cwd=tmp_path,
    )
    assert result.returncode != 0
    assert "invalid runtime inventory" in result.stderr
    assert stray.exists()
