"""Board layout: packaged defaults merged with the user's override file."""

from __future__ import annotations

import socket
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

from manifest_agent.board.model import Step, slug
from manifest_agent.paths import xdg_paths


@dataclass(frozen=True)
class Workstream:
    key: str
    name: str


@dataclass(frozen=True)
class BoardConfig:
    """Resolved board layout. Every name here is a Todoist display name."""

    root_project: str
    workstreams: tuple[Workstream, ...]
    default_workstream: str
    columns: Mapping[Step, str]
    agent_label: str
    device_prefix: str
    harness_prefix: str
    bot_marker: str
    device: str

    def workstream(self, key: str | None) -> Workstream:
        wanted = key or self.default_workstream
        for stream in self.workstreams:
            if stream.key == wanted:
                return stream
        known = ", ".join(stream.key for stream in self.workstreams)
        raise ValueError(f"unknown workstream {wanted!r} (known: {known})")

    def step_for_section(self, section_name: str) -> Step | None:
        for step, name in self.columns.items():
            if name == section_name:
                return step
        return None

    def labels_for(self, device: str, harness: str) -> list[str]:
        return [
            self.agent_label,
            f"{self.device_prefix}{slug(device)}",
            f"{self.harness_prefix}{slug(harness)}",
        ]


def _default_mapping() -> dict[str, Any]:
    text = files("manifest_agent.data").joinpath("board.yml").read_text("utf-8")
    return yaml.safe_load(text)


def user_config_path(env: Mapping[str, str] | None = None) -> Path:
    return xdg_paths(env).config / "board.yml"


def load_config(
    path: Path | None = None, env: Mapping[str, str] | None = None
) -> BoardConfig:
    """Load defaults, then shallow-merge the user's board.yml over them."""
    data = _default_mapping()
    override = path or user_config_path(env)
    if override.is_file():
        user = yaml.safe_load(override.read_text("utf-8")) or {}
        if not isinstance(user, dict):
            raise ValueError(f"{override}: expected a mapping")
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(data.get(key), dict):
                data[key] = {**data[key], **value}
            else:
                data[key] = value
    return _build(data)


def _build(data: Mapping[str, Any]) -> BoardConfig:
    streams = tuple(
        Workstream(key=str(entry["key"]), name=str(entry["name"]))
        for entry in data["workstreams"]
    )
    if len({stream.key for stream in streams}) != len(streams):
        raise ValueError("workstream keys must be unique")
    columns = {Step(key): str(name) for key, name in data["columns"].items()}
    missing = set(Step) - set(columns)
    if missing:
        raise ValueError(f"columns missing steps: {sorted(missing)}")
    labels = data["labels"]
    config = BoardConfig(
        root_project=str(data["root_project"]),
        workstreams=streams,
        default_workstream=str(data["default_workstream"]),
        columns={step: columns[step] for step in Step},
        agent_label=str(labels["agent"]),
        device_prefix=str(labels["device_prefix"]),
        harness_prefix=str(labels["harness_prefix"]),
        bot_marker=str(data["bot_marker"]),
        device=str(data.get("device") or socket.gethostname().split(".")[0]),
    )
    config.workstream(config.default_workstream)
    return config
