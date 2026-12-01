"""Shared fixtures: an isolated XDG home, a fixed device name, a fake Todoist."""

from __future__ import annotations

from pathlib import Path

import pytest

from manifest_agent.board.config import BoardConfig, load_config
from manifest_agent.board.structure import Layout, apply_layout
from tests.python.manifest_agent.board._fake_todoist import FakeTodoist


@pytest.fixture
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CONFIG", "STATE", "DATA", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / name.lower()))
    monkeypatch.setenv("MANIFEST_DELEGATIONS_DIR", str(tmp_path / "delegations"))
    monkeypatch.delenv("TODOIST_API_TOKEN", raising=False)
    config_dir = tmp_path / "config" / "manifest"
    config_dir.mkdir(parents=True)
    (config_dir / "board.yml").write_text(
        "device: Mac Studio\nhandoff:\n  device: Mac Studio\n", "utf-8"
    )
    return tmp_path


@pytest.fixture
def config(xdg: Path) -> BoardConfig:
    return load_config()


@pytest.fixture
def fake() -> FakeTodoist:
    todoist = FakeTodoist()
    # The user's existing GTD projects must never be touched.
    todoist.seed("projects", name="Home & Family", parent_id=None)
    todoist.seed("projects", name="Dev fleet", parent_id=None)  # decoy, not on board
    todoist.seed("labels", name="next")
    return todoist


@pytest.fixture
def layout(fake: FakeTodoist, config: BoardConfig) -> Layout:
    built = apply_layout(fake, config)
    fake.calls.clear()
    return built
