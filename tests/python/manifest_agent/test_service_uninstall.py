"""Receipt-authorized uninstall orchestration tests."""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

import manifest_agent.service as service_module
import manifest_agent.service_state as service_state_module
from manifest_agent.adapters.cursor import CursorAdapter
from manifest_agent.models import HarnessResult, OwnedEntry, ResultState
from manifest_agent.service import ManifestService
from manifest_agent.service_state import build_receipt
from manifest_agent.state import StateError, read_receipt, write_receipt_atomic
from tests.python.manifest_agent.test_adapter_cursor import (
    QueueRunner,
    command,
    marketplace_json,
    plugin_help,
)
from tests.python.manifest_agent.test_mcp_configuration import _cursor_desired
from tests.python.manifest_agent.test_service_install import (
    FakeAdapter,
    harness_result,
    make_service_factory,
)


@pytest.fixture
def service_factory(tmp_path):
    return make_service_factory(tmp_path)


@pytest.fixture
def cursor_service(tmp_path, monkeypatch):
    desired = _cursor_desired(tmp_path)
    runner = QueueRunner([])
    adapter = CursorAdapter(
        runner=runner,
        which=lambda name: name,
        env={"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")},
        repository_url=desired.repository_url,
    )
    service = ManifestService(
        adapters={"cursor": adapter},
        harnesses=("all",),
        receipt_path=tmp_path / "state/manifest/installation.json",
    )
    monkeypatch.setattr(service, "_desired_state", lambda *_args: (desired, None))
    return service, desired, runner


def test_cursor_install_persists_owned_capabilities_across_reconcile(
    cursor_service, tmp_path
):
    service, desired, runner = cursor_service
    version = command(stdout="cursor-fixture")
    inspect = (command(stdout=marketplace_json(desired)), command(stdout=plugin_help()))
    runner.results.extend((version, command(), *inspect, *inspect))

    assert service.install().state is ResultState.DEGRADED
    receipt = read_receipt(service.receipt_path)
    assert receipt is not None
    owned = receipt.harnesses["cursor"]
    assert owned.verified
    assert owned.plugin_ids == ()
    assert owned.capabilities["mcp:context7"] == "installed-by-manifest"
    assert {(entry.kind, entry.identifier) for entry in owned.owned_entries} == {
        ("marketplace", desired.repository_url),
        ("mcp", "context7"),
    }

    runner.results.extend((version, *inspect, command(), *inspect, *inspect))
    assert service.reconcile(apply=True).state is ResultState.DEGRADED
    assert read_receipt(service.receipt_path).harnesses["cursor"] == owned

    runner.results.extend((version, command()))
    assert service.uninstall().state is ResultState.READY
    assert read_receipt(service.receipt_path) is None
    path = tmp_path / ".cursor/mcp.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {}}


@pytest.mark.parametrize("matches_catalog", [True, False])
def test_cursor_legacy_reconcile_refreshes_receipt_and_uninstall(
    cursor_service, tmp_path, matches_catalog
):
    service, desired, runner = cursor_service
    version = command(stdout="cursor-fixture")
    inspect = (command(stdout=marketplace_json(desired)), command(stdout=plugin_help()))
    original = {"mcpServers": {"context7": {"url": "https://mcp.context7.com/mcp"}}}
    legacy_entry = (
        original["mcpServers"]["context7"]
        if matches_catalog
        else {"url": "https://user.example/mcp"}
    )
    path = tmp_path / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    **original["mcpServers"],
                    "manifest-context7": legacy_entry,
                }
            }
        ),
        encoding="utf-8",
    )
    legacy = HarnessResult(
        "cursor", ResultState.DEGRADED, (), {"marketplace:manifest": "verified"}
    )
    receipt = build_receipt(
        desired, {"cursor": legacy}, {}, service.adapters, ("cursor",)
    )
    write_receipt_atomic(service.receipt_path, receipt)

    runner.results.append(version)
    assert service.uninstall().state is ResultState.BLOCKED
    assert len(runner.log) == 1  # Only detection, never native mutation.
    assert read_receipt(service.receipt_path) == receipt

    runner.results.extend((version, *inspect))
    assert service.reconcile().state is ResultState.DEGRADED
    assert read_receipt(service.receipt_path) == receipt

    runner.results.extend((version, *inspect, command(), *inspect, *inspect))
    assert service.reconcile(apply=True).state is ResultState.DEGRADED
    repaired = read_receipt(service.receipt_path)
    assert repaired is not None
    owned = repaired.harnesses["cursor"]
    assert owned.verified and owned.plugin_ids == ()
    expected_kinds = {"marketplace", "mcp"} if matches_catalog else {"marketplace"}
    assert {entry.kind for entry in owned.owned_entries} == expected_kinds

    runner.results.extend((version, command()))
    assert service.uninstall().state is ResultState.READY
    assert read_receipt(service.receipt_path) is None
    assert runner.log[-1][:-1] == ["cursor-agent", "plugin", "marketplace", "remove"]
    assert runner.log[-1][-1] == desired.repository_url
    if not matches_catalog:
        original["mcpServers"]["manifest-context7"] = legacy_entry
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_uninstall_uses_receipt_not_directory_globs(service_factory):
    owned = OwnedEntry("plugin", "manifest-owned", "manifest")
    claude = FakeAdapter("claude", harness_result("claude", owned_entries=(owned,)))
    service = service_factory({"claude": claude}, harnesses=("claude",))
    service.install()
    claude.calls.clear()

    report = service.uninstall()

    assert report.state is ResultState.READY
    assert claude.uninstall_receipts[0].owned_entries == (owned,)
    assert all(
        entry.identifier != "foreign-plugin"
        for entry in claude.uninstall_receipts[0].owned_entries
    )
    assert read_receipt(service.receipt_path) is None


def test_uninstall_runs_in_reverse_harness_order(service_factory):
    events: list[str] = []

    class OrderedAdapter(FakeAdapter):
        def uninstall(self, receipt):
            events.append(self.name)
            return super().uninstall(receipt)

    adapters = {
        name: OrderedAdapter(name, harness_result(name)) for name in ("claude", "codex")
    }
    service = service_factory(adapters)
    service.install()
    service.uninstall()

    assert events == ["codex", "claude"]


def test_uninstall_retains_failed_harness_receipt(service_factory):
    claude = FakeAdapter("claude", harness_result("claude"))
    codex = FakeAdapter("codex", harness_result("codex"))
    service = service_factory({"claude": claude, "codex": codex})
    service.install()
    codex.result = harness_result(
        "codex", ResultState.BLOCKED, errors=("native removal failed",)
    )

    report = service.uninstall()

    assert report.state is ResultState.BLOCKED
    receipt = read_receipt(service.receipt_path)
    assert receipt is not None
    assert tuple(receipt.harnesses) == ("codex",)


def test_uninstall_only_selected_harness_preserves_other_receipts(service_factory):
    claude = FakeAdapter("claude", harness_result("claude"))
    codex = FakeAdapter("codex", harness_result("codex"))
    service = service_factory({"claude": claude, "codex": codex})
    service.install()
    service.harnesses = ("claude",)

    report = service.uninstall()

    assert report.state is ResultState.READY
    receipt = read_receipt(service.receipt_path)
    assert receipt is not None
    assert tuple(receipt.harnesses) == ("codex",)
    assert "uninstall" not in codex.calls


def test_uninstall_harness_all_blocks_for_missing_cli(service_factory):
    claude = FakeAdapter("claude", harness_result("claude"))
    codex = FakeAdapter("codex", harness_result("codex"))
    service = service_factory({"claude": claude, "codex": codex})
    service.install()
    service.harnesses = ("all",)
    codex.detection.present = False
    codex.detection.executable = None
    codex.detection.version = None
    codex.detection.reason = "codex CLI not present"

    report = service.uninstall()

    assert report.state is ResultState.BLOCKED
    receipt = read_receipt(service.receipt_path)
    assert receipt is not None
    assert tuple(receipt.harnesses) == ("codex",)


def test_uninstall_locks_before_reading_receipt(service_factory, monkeypatch):
    claude = FakeAdapter("claude", harness_result("claude"))
    service = service_factory({"claude": claude}, harnesses=("claude",))
    service.install()
    events = []
    real_read = service_module.read_receipt

    @contextmanager
    def recording_lock(path=None):
        events.append("lock")
        yield path

    def recording_read(path=None):
        events.append("read")
        return real_read(path)

    service.lock_factory = recording_lock
    monkeypatch.setattr(service_module, "read_receipt", recording_read)

    service.uninstall()

    assert events[:2] == ["lock", "read"]


def test_uninstall_persists_each_success_before_later_adapter(service_factory):
    observed_receipt_keys = []
    codex = FakeAdapter("codex", harness_result("codex"))

    class FailingClaude(FakeAdapter):
        def uninstall(self, receipt):
            current = read_receipt(service.receipt_path)
            assert current is not None
            observed_receipt_keys.append(tuple(current.harnesses))
            return harness_result(
                "claude", ResultState.BLOCKED, errors=("removal failed",)
            )

    claude = FailingClaude("claude", harness_result("claude"))
    service = service_factory({"claude": claude, "codex": codex})
    service.install()

    report = service.uninstall()

    assert report.state is ResultState.BLOCKED
    assert observed_receipt_keys == [("claude",)]


def test_uninstall_retries_progress_write_before_next_removal(
    service_factory, monkeypatch
):
    writes = []
    real_write = service_state_module.write_receipt_atomic
    codex = FakeAdapter("codex", harness_result("codex"))

    class ObservingClaude(FakeAdapter):
        def uninstall(self, receipt):
            current = read_receipt(service.receipt_path)
            assert current is not None
            assert tuple(current.harnesses) == ("claude",)
            return harness_result(
                "claude", ResultState.BLOCKED, errors=("removal failed",)
            )

    claude = ObservingClaude("claude", harness_result("claude"))
    service = service_factory({"claude": claude, "codex": codex})
    service.install()

    def flaky_write(path, receipt):
        writes.append(tuple(receipt.harnesses))
        if len(writes) == 1:
            raise StateError("transient write failure")
        return real_write(path, receipt)

    monkeypatch.setattr(service_state_module, "write_receipt_atomic", flaky_write)

    report = service.uninstall()

    assert report.state is ResultState.BLOCKED
    assert writes[:2] == [("claude",), ("claude",)]
