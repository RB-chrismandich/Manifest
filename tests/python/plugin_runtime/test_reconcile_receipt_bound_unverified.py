"""Receipt-bound reconcile: missing or malformed native evidence is unverified."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "plugins/manifest-workspace/skills/deploy-reconcile/scripts/plugin_reconcile.py"
)
spec = importlib.util.spec_from_file_location("reconciler_bound", SCRIPT)
reconciler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reconciler)


def _receipt() -> dict:
    plugins = sorted(f"{name}@1.0.0" for name in reconciler.EXPECTED_BUNDLES)
    return {
        "path": "/state/manifest/installation.json",
        "valid": True,
        "problems": [],
        "selected": ["claude"],
        "claims": {
            "claude": {
                "verified": True,
                "native_version": "2.0.0",
                "plugin_ids": plugins,
                "errors": [],
            }
        },
    }


def _patch_assess(monkeypatch, native: dict | None) -> None:
    env_check = reconciler.shared_env_check()

    def assess(_native_source=None, _receipt_path=None):
        receipt = _receipt()
        comparison = env_check["compare"](receipt, native)
        if comparison["drift"]:
            status = "degraded"
        elif not comparison["native_observed"]:
            status = "unverified"
        else:
            status = "ok"
        return {
            "receipt": receipt,
            "comparison": comparison,
            "problems": [],
            "status": status,
        }

    monkeypatch.setattr(
        reconciler, "shared_env_check", lambda: {**env_check, "assess": assess}
    )


def test_selected_harness_missing_from_native_report_is_unverified(monkeypatch):
    _patch_assess(
        monkeypatch, {"operation": "reconcile", "harnesses": {}, "errors": []}
    )
    report = reconciler.reconcile_receipt_bound("native.json")
    assert report["verified"] is False
    assert report["unverified"] == [{"harness": "claude", "reason": reconciler._ABSENT}]
    assert all(item["reason"] != reconciler._ABSENT for item in report["drift"])
    assert report["status"] in {"degraded", "unverified"}


def test_no_native_evidence_is_never_verified(monkeypatch):
    _patch_assess(monkeypatch, None)
    report = reconciler.reconcile_receipt_bound()
    assert report["verified"] is False
    assert [item["harness"] for item in report["unverified"]] == ["claude"]


def test_malformed_native_record_is_never_verified(monkeypatch):
    """A record failing the producer contract can never read as verified."""
    _patch_assess(
        monkeypatch,
        {
            "operation": "reconcile",
            "harnesses": {"claude": {"verified": True}},
            "errors": [],
        },
    )
    report = reconciler.reconcile_receipt_bound("native.json")
    assert report["verified"] is False
    reasons = [item["reason"] for item in report["unverified"]]
    assert any(reason.startswith("invalid native record: ") for reason in reasons)
    assert report["repair_required"] is True
