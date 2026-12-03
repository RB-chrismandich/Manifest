"""Retiring a generation must not depend on its external provider staying put."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pytest

from manifest_agent.observer_runtime_identity import (
    ObserverBinding,
    canonical,
    digest,
    environment_inventory,
    validate_record,
    validate_retirement_record,
)


def _generation(tmp_path: Path) -> tuple[dict, ObserverBinding, Path, Path]:
    provider_exe = tmp_path / "host" / "python3.13"
    provider_exe.parent.mkdir()
    provider_exe.write_bytes(b"interpreter v1")
    root = tmp_path / "generation"
    (root / "bin").mkdir(parents=True)
    (root / "lib").mkdir()
    (root / "lib" / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "bin" / "python").symlink_to(provider_exe)
    provider = {
        "path": str(provider_exe),
        "implementation": "cpython",
        "version": "3.13.0",
        "build": "test",
        "exe_sha256": digest(provider_exe.read_bytes()),
    }
    binding = ObserverBinding("a" * 40, "b" * 64, "c" * 64, "d" * 64, "linux-x64")
    files = environment_inventory(root, provider)
    record = {
        "schema_version": 1,
        "binding": asdict(binding),
        "provider": provider,
        "environment_sha256": digest(canonical(files)),
        "files": files,
        "proof": "signed elsewhere",
    }
    return record, binding, root, provider_exe


def test_upgraded_provider_still_allows_retirement(tmp_path):
    record, binding, root, provider_exe = _generation(tmp_path)
    provider_exe.write_bytes(b"interpreter v2")

    with pytest.raises(ValueError, match="observer provider changed"):
        validate_record(record, binding, root)
    validate_retirement_record(record, binding, root)


def test_removed_provider_still_allows_retirement(tmp_path):
    record, binding, root, provider_exe = _generation(tmp_path)
    provider_exe.unlink()

    validate_retirement_record(record, binding, root)


def test_retirement_still_rejects_a_changed_generation_tree(tmp_path):
    record, binding, root, provider_exe = _generation(tmp_path)
    provider_exe.unlink()
    (root / "lib" / "module.py").write_text("VALUE = 2\n", encoding="utf-8")

    with pytest.raises(ValueError, match="attestation changed"):
        validate_retirement_record(record, binding, root)


def test_retirement_still_rejects_another_binding(tmp_path):
    record, _binding, root, _provider_exe = _generation(tmp_path)
    other = ObserverBinding("e" * 40, "b" * 64, "c" * 64, "d" * 64, "linux-x64")

    with pytest.raises(ValueError, match="binding mismatch"):
        validate_retirement_record(record, other, root)
