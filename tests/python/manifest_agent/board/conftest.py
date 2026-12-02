"""Shared fixtures: an isolated XDG home, a fixed device name, a fake Todoist."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from manifest_agent.board.config import BoardConfig, HandoffConfig, load_config
from manifest_agent.board.handoff import GtdHandoff
from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.structure import Layout, apply_layout
from manifest_agent.board.sync import BoardSync
from tests.python.manifest_agent.board._fake_todoist import FakeTodoist


@pytest.fixture
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CONFIG", "STATE", "DATA", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / name.lower()))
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


@pytest.fixture
def gtd_config(config):
    handoff = HandoffConfig(
        enabled=True,
        waiting_label="waiting",
        device=config.device,
        projects={"Home & Family": "family", "Builds": "maker"},
    )
    return replace(config, handoff=handoff)


@pytest.fixture
def home(fake):
    return fake.find("projects", name="Home & Family")[0]["id"]


@pytest.fixture
def parts(fake, gtd_config, layout):
    handoff = GtdHandoff(fake, gtd_config, layout)
    engine = BoardSync(fake, gtd_config, layout)
    return handoff, engine, LedgerState()
