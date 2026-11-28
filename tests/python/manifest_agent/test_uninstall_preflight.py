"""Destructive uninstall preflight regression tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from manifest_agent.adapters.cursor import CursorAdapter
from manifest_agent.capabilities import load_mcp_catalog
from manifest_agent.contracts import DOMAIN_BUNDLES
from manifest_agent.models import HarnessReceipt, OwnedEntry, ResultState
from manifest_agent.ownership import owned_capability_entry
from tests.python.manifest_agent.test_mcp_configuration import RecordingRunner


def _public_receipt_checksum(
    kind: str, identifier: str, target_path: str | None
) -> str:
    payload = json.dumps(
        {
            "capability": f"{kind}:{identifier}",
            "identifier": identifier,
            "kind": kind,
            "ownership_marker": "manifest",
            "status": "installed-by-manifest",
            "target_path": target_path,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("plugin_ids", [(), DOMAIN_BUNDLES])
def test_cursor_incomplete_receipt_cannot_remove_owned_mcp(
    tmp_path: Path, plugin_ids: tuple[str, ...]
) -> None:
    repository_url = "https://example.invalid/Manifest.git"
    path = tmp_path / ".cursor" / "mcp.json"
    path.parent.mkdir(parents=True)
    original = {
        "mcpServers": {
            "manifest-context7": {"url": load_mcp_catalog()["context7"].url},
            "unrelated": {"command": "other"},
        }
    }
    path.write_text(json.dumps(original), encoding="utf-8")
    runner = RecordingRunner()
    env = {"HOME": str(tmp_path)}
    marketplace = owned_capability_entry("marketplace", repository_url, env=env)
    entries = (marketplace,)
    if plugin_ids:
        entries += (owned_capability_entry("mcp", "context7", str(path), env=env),)
    receipt = HarnessReceipt(
        "cursor",
        "1",
        "1",
        plugin_ids,
        entries,
        {"mcp:context7": "installed-by-manifest"},
        True,
    )

    result = CursorAdapter(
        runner=runner,
        env=env,
        repository_url=repository_url,
    ).uninstall(receipt)

    assert (
        "complete canonical plugin inventory"
        if plugin_ids
        else "lacks ownership metadata for mcp:context7"
    ) in " ".join(result.errors)
    assert result.state is ResultState.BLOCKED
    assert runner.calls == []
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_cursor_forged_mcp_ownership_is_non_mutating(tmp_path: Path) -> None:
    repository_url = "https://example.invalid/Manifest.git"
    path = tmp_path / ".cursor" / "mcp.json"
    path.parent.mkdir(parents=True)
    original = {
        "mcpServers": {"manifest-context7": {"url": load_mcp_catalog()["context7"].url}}
    }
    path.write_text(json.dumps(original), encoding="utf-8")
    runner = RecordingRunner()
    env = {"HOME": str(tmp_path)}
    marketplace = owned_capability_entry("marketplace", repository_url, env=env)
    forged_mcp = OwnedEntry(
        "mcp",
        "context7",
        "manifest",
        str(path),
        _public_receipt_checksum("mcp", "context7", str(path)),
    )
    receipt = HarnessReceipt(
        "cursor",
        "1",
        "1",
        (),
        (forged_mcp, marketplace),
        {"mcp:context7": "installed-by-manifest"},
        True,
    )

    result = CursorAdapter(
        runner=runner,
        env=env,
        repository_url=repository_url,
    ).uninstall(receipt)

    assert result.state is ResultState.BLOCKED
    assert "ownership proof does not match mcp:context7" in " ".join(result.errors)
    assert runner.calls == []
    assert json.loads(path.read_text(encoding="utf-8")) == original
