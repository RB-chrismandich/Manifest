"""Cursor MCP configuration persistence helpers."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from manifest_agent.capabilities import CapabilityConflict, load_mcp_catalog
from manifest_agent.models import HarnessReceipt, HarnessResult
from manifest_agent.ownership import OWNED_STATUS, owned_capability_entry

_OWNERSHIP_MARKER = "manifest"


def cursor_mcp_path(env: Mapping[str, str] | None) -> Path:
    """Resolve Cursor's MCP file against an injected or process home."""
    home = Path(env["HOME"]) if env and "HOME" in env else Path.home()
    return home / ".cursor" / "mcp.json"


def cursor_mcp_key(name: str) -> str:
    """Return the key reserved for Manifest's Cursor MCP registrations."""
    return f"manifest-{name}"


def read_cursor_document(path: Path) -> dict:
    """Read and validate Cursor's top-level MCP configuration object."""
    if not path.exists():
        return {}
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise CapabilityConflict("Cursor MCP configuration must be a JSON object")
    return document


def write_json_atomic(path: Path, document: dict) -> None:
    """Persist Cursor configuration atomically with user-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            # Dict insertion order keeps unrelated nested values byte-equivalent.
            json.dump(document, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def adopt_legacy_cursor_mcp(
    result: HarnessResult,
    *,
    env: Mapping[str, str] | None,
    key_path: Path | None = None,
) -> HarnessResult:
    """Recover ownership of exact catalog matches in the reserved namespace.

    Only explicit reconcile repair of a verified legacy Cursor receipt without
    plugin IDs or a marketplace ownership entry calls this, after confirming
    the canonical user marketplace at the desired ref.
    Consider only selected, verified MCPs and only the exact ``manifest-<name>``
    entry Manifest would have written. Never adopt custom or unprefixed entries.
    """
    names = tuple(
        identity.removeprefix("mcp:")
        for identity, status in result.capabilities.items()
        if identity.startswith("mcp:") and status == "verified"
    )
    if not names:
        return result
    path = cursor_mcp_path(env)
    servers = read_cursor_document(path).get("mcpServers", {})
    if not isinstance(servers, dict):
        raise CapabilityConflict("Cursor mcpServers must be a JSON object")
    catalog = load_mcp_catalog()
    entries = tuple(
        owned_capability_entry("mcp", name, str(path), env=env, key_path=key_path)
        for name in names
        if (definition := catalog.get(name)) is not None
        and definition.transport == "http"
        and servers.get(cursor_mcp_key(name)) == {"url": definition.url}
    )
    if not entries:
        return result
    return replace(
        result,
        capabilities={
            **result.capabilities,
            **dict.fromkeys(
                (f"mcp:{entry.identifier}" for entry in entries), OWNED_STATUS
            ),
        },
        owned_entries=(*result.owned_entries, *entries),
    )


def remove_owned_cursor_mcp(receipt: HarnessReceipt, path: Path) -> tuple[str, ...]:
    """Remove unchanged Cursor MCP entries authenticated by a receipt."""
    owned = {
        entry.identifier
        for entry in receipt.owned_entries
        if entry.kind == "mcp"
        and entry.ownership_marker == _OWNERSHIP_MARKER
        and entry.target_path == str(path)
    }
    if not owned:
        return ()
    document = read_cursor_document(path)
    servers = document.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise CapabilityConflict("Cursor mcpServers must be a JSON object")
    catalog = load_mcp_catalog()
    removed: list[str] = []
    for name in sorted(owned):
        key = cursor_mcp_key(name)
        expected = {"url": catalog[name].url} if name in catalog else None
        if key in servers and servers[key] != expected:
            raise CapabilityConflict(f"receipt-owned Cursor MCP entry {key} changed")
        if key in servers:
            del servers[key]
            removed.append(name)
    if removed:
        write_json_atomic(path, document)
    return tuple(removed)
