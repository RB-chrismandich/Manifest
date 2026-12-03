"""Local-source receipts resolve only to a registered checkout that still matches."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from manifest_agent import native_observation
from manifest_agent.models import CommandResult
from manifest_agent.release import deterministic_tree_sha256


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ("git", "-C", str(root), *args), check=True, capture_output=True, text=True
    ).stdout.strip()


def _checkout(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "checkout"
    (root / "plugins").mkdir(parents=True)
    (root / "plugins" / "README.md").write_text("bundle\n", encoding="utf-8")
    _git(root.parent, "init", "-q", str(root))
    _git(root, "add", ".")
    _git(
        root,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-qm",
        "init",
    )
    return root, _git(root, "rev-parse", "HEAD")


def _receipt(commit: str, checksum: str) -> SimpleNamespace:
    return SimpleNamespace(
        release_version=f"local-{commit[:12]}",
        source_commit=commit,
        archive_sha256=checksum,
        harnesses={"claude": object()},
    )


def test_registered_checkout_matching_the_receipt_is_used(tmp_path, monkeypatch):
    root, commit = _checkout(tmp_path)
    receipt = _receipt(commit, deterministic_tree_sha256(root))
    monkeypatch.setattr(
        native_observation, "_registered_local_sources", lambda *_: (root,)
    )

    assert native_observation._local_release_root(receipt) == root.resolve()


def test_changed_checkout_no_longer_matches_the_receipt(tmp_path, monkeypatch):
    root, commit = _checkout(tmp_path)
    receipt = _receipt(commit, deterministic_tree_sha256(root))
    (root / "plugins" / "README.md").write_text("edited\n", encoding="utf-8")
    monkeypatch.setattr(
        native_observation, "_registered_local_sources", lambda *_: (root,)
    )

    assert native_observation._local_release_root(receipt) is None


def test_published_or_mismatched_versions_are_not_local(tmp_path, monkeypatch):
    root, commit = _checkout(tmp_path)
    checksum = deterministic_tree_sha256(root)
    monkeypatch.setattr(
        native_observation, "_registered_local_sources", lambda *_: (root,)
    )
    published = _receipt(commit, checksum)
    published.release_version = "0.9.2"
    wrong_prefix = _receipt(commit, checksum)
    wrong_prefix.release_version = "local-000000000000"

    assert native_observation._local_release_root(published) is None
    assert native_observation._local_release_root(wrong_prefix) is None


class _Runner:
    def __init__(self, outputs: dict[str, object]) -> None:
        self.outputs = outputs

    def run(self, argv, **_kwargs):
        return CommandResult(tuple(argv), 0, json.dumps(self.outputs[argv[0]]), "")


def test_registered_sources_read_claude_and_codex_local_marketplaces(tmp_path):
    runner = _Runner(
        {
            "claude": [
                {"name": "other", "source": "directory", "path": "/elsewhere"},
                {"name": "manifest", "source": "directory", "path": str(tmp_path)},
            ],
            "codex": {
                "marketplaces": [
                    {
                        "name": "manifest",
                        "marketplaceSource": {
                            "sourceType": "local",
                            "source": str(tmp_path / "codex"),
                        },
                    }
                ]
            },
        }
    )

    found = native_observation._registered_local_sources(
        ("claude", "codex", "omp"), runner
    )

    assert found == (tmp_path, tmp_path / "codex")


def test_registered_git_marketplace_is_not_a_local_source(tmp_path):
    runner = _Runner(
        {
            "codex": {
                "marketplaces": [
                    {
                        "name": "manifest",
                        "marketplaceSource": {"sourceType": "git", "source": "x"},
                    }
                ]
            }
        }
    )

    assert native_observation._registered_local_sources(("codex",), runner) == ()
