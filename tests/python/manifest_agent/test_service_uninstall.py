"""Receipt-authorized uninstall orchestration tests."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

import manifest_agent.adapters.cursor as cursor_module
import manifest_agent.cli as cli_module
import manifest_agent.service as service_module
import manifest_agent.service_state as service_state_module
from manifest_agent.adapters.cursor import CursorAdapter
from manifest_agent.models import HarnessResult, OwnedEntry, ResultState
from manifest_agent.ownership import (
    ensure_bootstrap_journal_authority,
    owned_capability_entry,
)
from manifest_agent.service import ManifestService
from manifest_agent.service_state import build_receipt, with_source_fingerprints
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

_CURSOR_VERSION = command(stdout="cursor-fixture")
_CURSOR_MCP = {"url": "https://mcp.context7.com/mcp"}
_CURSOR_OWNERSHIP = "marketplace.ownership"


@pytest.fixture
def service_factory(tmp_path):
    return make_service_factory(tmp_path)


@pytest.fixture(params=("state/manifest", "custom"), ids=("xdg", "custom"))
def cursor_service(tmp_path, monkeypatch, request):
    # Keep the fingerprinted release separate from mutable receipt and MCP state.
    release_root = tmp_path / "release"
    release_root.mkdir()
    desired = with_source_fingerprints(_cursor_desired(release_root))
    state_home = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    runner = QueueRunner([])
    adapter = CursorAdapter(
        runner=runner,
        which=lambda name: name,
        env={"HOME": str(tmp_path), "XDG_STATE_HOME": str(state_home)},
        repository_url=desired.repository_url,
    )
    service = ManifestService(
        adapters={"cursor": adapter},
        harnesses=("all",),
        receipt_path=tmp_path / request.param / "installation.json",
    )
    monkeypatch.setattr(service, "_desired_state", lambda *_args: (desired, None))
    yield service, desired, runner
    if request.param == "custom":
        assert not (state_home / "manifest/ownership.key").exists()


@pytest.fixture
def legacy_cursor(cursor_service, tmp_path: Path):
    service, desired, runner = cursor_service
    ensure_bootstrap_journal_authority(
        service.receipt_path.parent / "ownership.key",
        receipt_exists=False,
        journal_exists=False,
    )
    legacy = HarnessResult(
        "cursor", ResultState.DEGRADED, (), {"marketplace:manifest": "verified"}
    )
    receipt = build_receipt(
        desired, {"cursor": legacy}, {}, service.adapters, ("cursor",)
    )
    write_receipt_atomic(service.receipt_path, receipt)
    path = tmp_path / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps({"mcpServers": {"manifest-context7": _CURSOR_MCP}}),
        encoding="utf-8",
    )
    return service, desired, runner, path


def _cursor_inspection(desired):
    return (command(stdout=marketplace_json(desired)), command(stdout=plugin_help()))


def _queue_reconcile(runner, desired):
    inspect = _cursor_inspection(desired)
    runner.results[:] = [_CURSOR_VERSION, *inspect, command(), *inspect, *inspect]


def _assert_cursor_uninstall_waits_for_reconcile(service, runner, path):
    original = path.read_bytes()
    offset = len(runner.log)
    runner.results[:] = [_CURSOR_VERSION, command()]
    blocked = service.uninstall().harnesses["cursor"]
    assert blocked.state is ResultState.BLOCKED
    assert "manifest reconcile --harness all --apply" in " ".join(blocked.errors)
    assert runner.log[offset:] == [["cursor-agent", "--version"]]
    assert path.read_bytes() == original
    receipt = read_receipt(service.receipt_path)
    assert receipt is not None
    assert all(
        entry.kind != "marketplace"
        for entry in receipt.harnesses["cursor"].owned_entries
    )


def _assert_cursor_uninstalls_after_reconcile(service, runner, path):
    receipt = read_receipt(service.receipt_path)
    assert receipt is not None
    owned = receipt.harnesses["cursor"]
    assert owned.capabilities["mcp:context7"] == "installed-by-manifest"
    assert owned.capabilities[_CURSOR_OWNERSHIP] == "installed-by-manifest"
    assert {entry.kind for entry in owned.owned_entries} == {"marketplace", "mcp"}
    runner.results[:] = [_CURSOR_VERSION, command()]
    assert service.uninstall().state is ResultState.READY
    assert read_receipt(service.receipt_path) is None
    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {}}


@pytest.mark.parametrize("operation", ["install", "update"])
def test_cursor_ordinary_mutations_keep_legacy_ownership_pending(
    legacy_cursor, monkeypatch, operation
):
    service, desired, runner, path = legacy_cursor
    monkeypatch.setattr(cli_module, "_service", lambda **_options: service)
    if operation == "install":
        inspect = _cursor_inspection(desired)
        runner.results[:] = [_CURSOR_VERSION, command(), *inspect, *inspect]
    else:
        _queue_reconcile(runner, desired)
    cli = CliRunner()
    report = cli.invoke(cli_module.cli, [operation, "--harness", "all"])
    assert report.exit_code == 0, report.output
    _assert_cursor_uninstall_waits_for_reconcile(service, runner, path)

    _queue_reconcile(runner, desired)
    applied = cli.invoke(cli_module.cli, ["reconcile", "--harness", "all", "--apply"])
    assert applied.exit_code == 0, applied.output
    _assert_cursor_uninstalls_after_reconcile(service, runner, path)


def test_cursor_bootstrap_sync_keeps_legacy_ownership_pending(
    legacy_cursor, monkeypatch, tmp_path
):
    service, desired, runner, path = legacy_cursor
    service.adapters["codex"] = FakeAdapter("codex", harness_result("codex"))
    service.harnesses = ("codex",)
    monkeypatch.setenv("CODEX_CONFIG_PATH", str(tmp_path / "codex.toml"))
    monkeypatch.setenv("MANIFEST_SKILLS_DIR", str(tmp_path / ".manifest/skills"))
    monkeypatch.setenv("HOME", str(tmp_path))
    previous = read_receipt(service.receipt_path)
    assert previous is not None
    write_receipt_atomic(
        service.receipt_path,
        replace(previous, release_version="local-bbbbbbbbbbbb", source_commit="b" * 40),
    )
    prior_index = command(stdout=marketplace_json(desired, git_ref="b" * 40))
    inspect = _cursor_inspection(desired)
    runner.results[:] = [_CURSOR_VERSION, prior_index, command(), *inspect, *inspect]

    synced = service.bootstrap_sync()

    assert synced.harnesses["cursor"].state is ResultState.DEGRADED
    receipt = read_receipt(service.receipt_path)
    assert receipt is not None and receipt.source_commit == desired.source_commit
    service.harnesses = ("cursor",)
    _assert_cursor_uninstall_waits_for_reconcile(service, runner, path)


def test_cursor_failed_legacy_adoption_keeps_receipt_retryable(
    legacy_cursor, monkeypatch
):
    service, desired, runner, path = legacy_cursor

    def fail_adoption(_result, *, env, key_path):
        raise OSError("Authorization: Bearer fixture-private")

    with monkeypatch.context() as patch:
        patch.setattr(cursor_module, "adopt_legacy_cursor_mcp", fail_adoption)
        _queue_reconcile(runner, desired)
        failure = service.reconcile(apply=True)

    receipt = read_receipt(service.receipt_path)
    assert receipt is not None
    assert receipt.harnesses["cursor"].owned_entries == ()
    assert receipt.harnesses["cursor"].verified
    assert receipt.harnesses["cursor"].capabilities[_CURSOR_OWNERSHIP] == "failed"
    failed = failure.to_dict()["harnesses"]["cursor"]
    assert failed["state"] == "DEGRADED" and failed["converged"] is False
    assert "fixture-private" not in " ".join(failed["errors"])
    assert "[REDACTED]" in " ".join(failed["errors"])
    _assert_cursor_uninstall_waits_for_reconcile(service, runner, path)

    runner.results[:] = [_CURSOR_VERSION, *_cursor_inspection(desired)]
    inspected = service.reconcile().to_dict()["harnesses"]["cursor"]
    assert inspected["capabilities"][_CURSOR_OWNERSHIP] == "failed"
    assert inspected["converged"] is False
    assert "manifest reconcile --harness all --apply" in " ".join(inspected["errors"])

    _queue_reconcile(runner, desired)
    assert service.reconcile(apply=True).state is ResultState.DEGRADED
    _assert_cursor_uninstalls_after_reconcile(service, runner, path)


def test_cursor_legacy_repair_still_adopts_after_mcp_ownership_was_recorded(
    legacy_cursor,
):
    service, desired, runner, path = legacy_cursor
    prior = read_receipt(service.receipt_path)
    assert prior is not None
    existing = owned_capability_entry(
        "mcp",
        "github",
        str(path),
        key_path=service.receipt_path.parent / "ownership.key",
    )
    partial = replace(
        prior.harnesses["cursor"],
        owned_entries=(existing,),
        capabilities={"mcp:github": "installed-by-manifest"},
    )
    write_receipt_atomic(
        service.receipt_path, replace(prior, harnesses={"cursor": partial})
    )

    _queue_reconcile(runner, desired)
    assert service.reconcile(apply=True).state is ResultState.DEGRADED
    _assert_cursor_uninstalls_after_reconcile(service, runner, path)


def test_cursor_install_persists_owned_capabilities_across_reconcile(
    cursor_service, tmp_path
):
    service, desired, runner = cursor_service
    inspect = _cursor_inspection(desired)
    runner.results.extend((_CURSOR_VERSION, command(), *inspect, *inspect))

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

    _queue_reconcile(runner, desired)
    assert service.reconcile(apply=True).state is ResultState.DEGRADED
    assert read_receipt(service.receipt_path).harnesses["cursor"] == owned

    runner.results.extend((_CURSOR_VERSION, command()))
    assert service.uninstall().state is ResultState.READY
    assert read_receipt(service.receipt_path) is None
    path = tmp_path / ".cursor/mcp.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {}}


@pytest.mark.parametrize("matches_catalog", [True, False])
def test_cursor_legacy_reconcile_refreshes_receipt_and_uninstall(
    cursor_service, tmp_path, matches_catalog
):
    service, desired, runner = cursor_service
    inspect = _cursor_inspection(desired)
    original = {"mcpServers": {"context7": _CURSOR_MCP}}
    legacy_entry = (
        original["mcpServers"]["context7"]
        if matches_catalog
        else {"url": "https://user.example/mcp"}
    )
    path = tmp_path / ".cursor/mcp.json"
    path.parent.mkdir()
    legacy_servers = {
        **original["mcpServers"],
        "manifest-context7": legacy_entry,
    }
    path.write_text(json.dumps({"mcpServers": legacy_servers}), encoding="utf-8")
    legacy = HarnessResult(
        "cursor", ResultState.DEGRADED, (), {"marketplace:manifest": "verified"}
    )
    receipt = build_receipt(
        desired, {"cursor": legacy}, {}, service.adapters, ("cursor",)
    )
    write_receipt_atomic(service.receipt_path, receipt)

    runner.results.append(_CURSOR_VERSION)
    assert service.uninstall().state is ResultState.BLOCKED
    assert len(runner.log) == 1  # Only detection, never native mutation.
    assert read_receipt(service.receipt_path) == receipt

    runner.results.extend((_CURSOR_VERSION, *inspect))
    assert service.reconcile().state is ResultState.DEGRADED
    assert read_receipt(service.receipt_path) == receipt

    _queue_reconcile(runner, desired)
    assert service.reconcile(apply=True).state is ResultState.DEGRADED
    repaired = read_receipt(service.receipt_path)
    assert repaired is not None
    owned = repaired.harnesses["cursor"]
    assert owned.verified and owned.plugin_ids == ()
    expected_kinds = {"marketplace", "mcp"} if matches_catalog else {"marketplace"}
    assert {entry.kind for entry in owned.owned_entries} == expected_kinds

    runner.results.extend((_CURSOR_VERSION, command()))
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
