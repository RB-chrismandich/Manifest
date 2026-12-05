"""The weekly health report verifies the scheduler artifacts it owns (#1012)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.python.plugin_runtime.health_test_helpers import (
    HealthyReportRunner,
    collect_report,
    file_row,
    load_runtime_module,
    workspace_bundle,
    write_report_fixture,
)


@pytest.fixture
def report_bundle() -> Path:
    """The manifest-workspace plugin directory that ships health_report.py."""
    return workspace_bundle()


def _report_script(bundle: Path) -> Path:
    return bundle / "skills/env-check/scripts/health_report.py"


def _scheduler_case(tmp_path: Path, bundle: Path, mutate) -> set[str]:
    """Collect a report after `mutate(document, env)` edits the installation."""
    module = load_runtime_module(
        _report_script(bundle), f"health_report_scheduler_{tmp_path.name}"
    )
    now = datetime(2026, 9, 20, 12, tzinfo=UTC)
    env, runtime_root, _receipt = write_report_fixture(tmp_path, now)
    installation = Path(env["XDG_STATE_HOME"]) / "manifest/health/installation.json"
    document = json.loads(installation.read_text(encoding="utf-8"))
    mutate(document, env)
    installation.write_text(json.dumps(document), encoding="utf-8")
    report = collect_report(module, env, runtime_root, now, HealthyReportRunner(module))
    return {finding["code"] for finding in report["findings"]}


def _plist(env: dict[str, str]) -> Path:
    return Path(env["HOME"]) / "Library/LaunchAgents/com.manifest.health-report.plist"


def _systemd_units(document: dict[str, Any], env: dict[str, str]) -> tuple[Path, Path]:
    units = Path(env["XDG_CONFIG_HOME"]) / "systemd/user"
    units.mkdir(parents=True)
    timer = units / "manifest-health-report.timer"
    service = units / "manifest-health-report.service"
    timer.write_text("[Timer]\n", encoding="utf-8")
    service.write_text("[Service]\n", encoding="utf-8")
    document.pop("launchd_plist")
    document["scheduler"] = {
        "kind": "systemd",
        "managed_by": "manifest-health-reporting",
        "unit": "manifest-health-report",
        "timer": "manifest-health-report.timer",
        "service": "manifest-health-report.service",
    }
    document["systemd_timer"] = file_row(timer)
    document["systemd_service"] = file_row(service)
    return timer, service


def test_health_report_accepts_intact_launchd_plist(
    report_bundle: Path, tmp_path: Path
) -> None:
    """An unchanged plist owned by the install adds no scheduler finding."""

    codes = _scheduler_case(tmp_path, report_bundle, lambda _doc, _env: None)
    assert not any(code.startswith("scheduler_") for code in codes)


@pytest.mark.parametrize("change", ("edited", "deleted"))
def test_health_report_flags_edited_or_deleted_launchd_plist(
    report_bundle: Path, tmp_path: Path, change: str
) -> None:
    """An edited or deleted plist is drift, though launchd still runs it until reload."""

    def mutate(_document: dict[str, Any], env: dict[str, str]) -> None:
        """Apply this case to the installation document."""
        if change == "edited":
            _plist(env).write_text("<plist>edited</plist>\n", encoding="utf-8")
        else:
            _plist(env).unlink()

    codes = _scheduler_case(tmp_path, report_bundle, mutate)
    assert "scheduler_artifact_drift" in codes


def test_health_report_checks_launchd_era_receipt_without_scheduler_block(
    report_bundle: Path, tmp_path: Path
) -> None:
    """Receipts older than the scheduler block are checked as launchd installs."""

    def mutate(document: dict[str, Any], env: dict[str, str]) -> None:
        """Apply this case to the installation document."""
        del document["scheduler"]
        _plist(env).write_text("<plist>edited</plist>\n", encoding="utf-8")

    codes = _scheduler_case(tmp_path, report_bundle, mutate)
    assert "scheduler_artifact_drift" in codes


def test_health_report_flags_missing_launchd_plist_row(
    report_bundle: Path, tmp_path: Path
) -> None:
    """A launchd install that records no plist row cannot be verified."""

    codes = _scheduler_case(
        tmp_path, report_bundle, lambda document, _env: document.pop("launchd_plist")
    )
    assert "scheduler_artifact_drift" in codes


def test_health_report_accepts_intact_systemd_units(
    report_bundle: Path, tmp_path: Path
) -> None:
    """Unchanged timer and service units add no scheduler finding."""

    def mutate(document: dict[str, Any], env: dict[str, str]) -> None:
        """Apply this case to the installation document."""
        _systemd_units(document, env)

    codes = _scheduler_case(tmp_path, report_bundle, mutate)
    assert not any(code.startswith("scheduler_") for code in codes)


@pytest.mark.parametrize(
    ("unit", "change"),
    (
        ("timer", "edited"),
        ("timer", "deleted"),
        ("service", "edited"),
        ("service", "deleted"),
    ),
)
def test_health_report_flags_edited_or_deleted_systemd_unit(
    report_bundle: Path, tmp_path: Path, unit: str, change: str
) -> None:
    """Each edited or deleted unit file is drift."""

    def mutate(document: dict[str, Any], env: dict[str, str]) -> None:
        """Apply this case to the installation document."""
        timer, service = _systemd_units(document, env)
        target = timer if unit == "timer" else service
        if change == "edited":
            target.write_text("[Unit]\nedited\n", encoding="utf-8")
        else:
            target.unlink()

    codes = _scheduler_case(tmp_path, report_bundle, mutate)
    assert "scheduler_artifact_drift" in codes


def test_health_report_flags_systemd_install_with_one_unit_row(
    report_bundle: Path, tmp_path: Path
) -> None:
    """A persistent systemd install must record both unit rows."""

    def mutate(document: dict[str, Any], env: dict[str, str]) -> None:
        """Apply this case to the installation document."""
        _systemd_units(document, env)
        del document["systemd_service"]

    codes = _scheduler_case(tmp_path, report_bundle, mutate)
    assert "scheduler_artifact_drift" in codes


def test_health_report_flags_transient_systemd_timer_as_not_persistent(
    report_bundle: Path, tmp_path: Path
) -> None:
    """A transient systemd-run timer owns no unit and does not survive a reboot."""

    def mutate(document: dict[str, Any], env: dict[str, str]) -> None:
        """Apply this case to the installation document."""
        _systemd_units(document, env)
        del document["systemd_timer"]
        del document["systemd_service"]

    codes = _scheduler_case(tmp_path, report_bundle, mutate)
    assert "scheduler_not_persistent" in codes
    assert "scheduler_artifact_drift" not in codes


def test_health_report_does_not_treat_unscheduled_install_as_healthy(
    report_bundle: Path, tmp_path: Path
) -> None:
    """No owned scheduler is reported, not read as healthy scheduling."""

    def mutate(document: dict[str, Any], _env: dict[str, str]) -> None:
        """Apply this case to the installation document."""
        document.pop("launchd_plist")
        document["scheduler"] = {
            "kind": "none",
            "managed_by": "manifest-health-reporting",
        }

    codes = _scheduler_case(tmp_path, report_bundle, mutate)
    assert "scheduler_not_installed" in codes


@pytest.mark.parametrize(
    "scheduler",
    (
        "launchd",
        {"kind": "cron", "managed_by": "manifest-health-reporting"},
        {"kind": "launchd", "managed_by": "someone-else"},
        {"kind": "launchd", "managed_by": "manifest-health-reporting", "label": "x"},
        {"kind": "systemd", "managed_by": "manifest-health-reporting", "unit": "x"},
        {
            "kind": "systemd",
            "managed_by": "manifest-health-reporting",
            "unit": "manifest-health-report",
        },
        {
            "kind": "systemd",
            "managed_by": "manifest-health-reporting",
            "unit": "manifest-health-report",
            "timer": "manifest-health-report.timer",
            "service": "other.service",
        },
        {"kind": [], "managed_by": "manifest-health-reporting"},
        {"kind": {}, "managed_by": "manifest-health-reporting"},
    ),
)
def test_health_report_flags_malformed_scheduler_metadata(
    report_bundle: Path, tmp_path: Path, scheduler: object
) -> None:
    """Unknown kinds, foreign markers and wrong identities are malformed."""

    def mutate(document: dict[str, Any], _env: dict[str, str]) -> None:
        """Apply this case to the installation document."""
        document["scheduler"] = scheduler

    codes = _scheduler_case(tmp_path, report_bundle, mutate)
    assert "scheduler_metadata_malformed" in codes


def test_health_report_scheduler_names_match_the_installer() -> None:
    """The report checks the same paths and identity the installer writes."""
    scripts = workspace_bundle() / "skills/env-check/scripts"
    sys.path.insert(0, str(scripts))
    try:
        import health_install_files as installer
        import health_report_inspect as inspect_module
    finally:
        sys.path.pop(0)
    env = {"HOME": "/h", "XDG_CONFIG_HOME": "/c"}
    paths = installer._paths(env)
    destinations = inspect_module._scheduler_destinations(env)
    assert destinations["launchd_plist"] == paths.plist
    assert destinations["systemd_timer"] == paths.systemd_timer
    assert destinations["systemd_service"] == paths.systemd_service
