"""Board layout: packaged defaults merged with the user's override file."""

from __future__ import annotations

import socket
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

from manifest_agent.board.model import Step, slug
from manifest_agent.paths import xdg_paths

# When several steps share a column, a human drag into that column reads as the
# first of these steps that maps to it (Working -> working, Needs you -> review).
_HEAD_PREFERENCE = (
    Step.QUEUED,
    Step.WORKING,
    Step.REVIEW,
    Step.DONE,
    Step.PLANNING,
    Step.BLOCKED,
)


@dataclass(frozen=True)
class Workstream:
    key: str
    name: str


@dataclass(frozen=True)
class HandoffConfig:
    enabled: bool = False
    waiting_label: str = ""
    device: str = ""
    projects: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ScanConfig:
    suggest_label: str = ""
    rescan_days: float = 30.0
    max_tasks: int = 40


@dataclass(frozen=True)
class ControlConfig:
    authorized_users: tuple[str, ...] = ()  # empty: the token's own account
    receipts: bool = True


@dataclass(frozen=True)
class DispatchConfig:
    delegate: str = ""  # path to manifest-delegate's scripts/delegate.py
    sync_interval_minutes: int = 10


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
    blocked_label: str = ""
    needs_you_filter: str = ""
    done_archive_hours: float = 0.0
    handoff: HandoffConfig = field(default_factory=HandoffConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    dispatch: DispatchConfig = field(default_factory=DispatchConfig)

    def workstream(self, key: str | None) -> Workstream:
        wanted = key or self.default_workstream
        for stream in self.workstreams:
            if stream.key == wanted:
                return stream
        known = ", ".join(stream.key for stream in self.workstreams)
        raise ValueError(f"unknown workstream {wanted!r} (known: {known})")

    def column_names(self) -> list[str]:
        """Distinct column names in board order."""
        return list(dict.fromkeys(self.columns.values()))

    def head_step(self, column: str) -> Step | None:
        """The step a card in ``column`` is read as after a human drag."""
        for step in _HEAD_PREFERENCE:
            if self.columns[step] == column:
                return step
        return None

    def needs_you_query(self) -> str:
        board = f"##{self.root_project} & /{self.columns[Step.REVIEW]}"
        if self.scan.suggest_label:
            return f"({board}) | @{self.scan.suggest_label}"
        return board

    def labels_for(
        self, device: str, harness: str, step: Step | None = None
    ) -> list[str]:
        labels = [
            self.agent_label,
            f"{self.device_prefix}{slug(device)}",
            f"{self.harness_prefix}{slug(harness)}",
        ]
        if step is Step.BLOCKED and self.blocked_label:
            labels.append(self.blocked_label)
        return labels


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
        blocked_label=str(labels.get("blocked") or ""),
        needs_you_filter=str(data.get("needs_you_filter") or ""),
        done_archive_hours=float(data.get("done_archive_hours") or 0),
        handoff=_build_handoff(data.get("handoff") or {}),
        scan=_build_scan(data.get("scan") or {}),
        control=_build_control(data.get("control") or {}),
        dispatch=_build_dispatch(data.get("dispatch") or {}),
    )
    config.workstream(config.default_workstream)
    for key in config.handoff.projects.values():
        config.workstream(key)
    return config


def _build_handoff(data: Mapping[str, Any]) -> HandoffConfig:
    projects = data.get("projects") or {}
    if not isinstance(projects, dict):
        raise ValueError("handoff.projects must map project names to workstreams")
    return HandoffConfig(
        enabled=bool(data.get("enabled")),
        waiting_label=str(data.get("waiting_label") or ""),
        device=str(data.get("device") or ""),
        projects={str(name): str(key) for name, key in projects.items()},
    )


def _build_scan(data: Mapping[str, Any]) -> ScanConfig:
    return ScanConfig(
        suggest_label=str(data.get("suggest_label") or ""),
        rescan_days=float(data.get("rescan_days") or 30),
        max_tasks=int(data.get("max_tasks") or 40),
    )


def _build_control(data: Mapping[str, Any]) -> ControlConfig:
    users = data.get("authorized_users") or []
    if not isinstance(users, list):
        raise ValueError("control.authorized_users must be a list of user ids")
    return ControlConfig(
        authorized_users=tuple(str(user) for user in users),
        receipts=bool(data.get("receipts", True)),
    )


def _build_dispatch(data: Mapping[str, Any]) -> DispatchConfig:
    interval = int(data.get("sync_interval_minutes") or 10)
    if interval < 1:
        raise ValueError("dispatch.sync_interval_minutes must be at least 1")
    return DispatchConfig(
        delegate=str(data.get("delegate") or ""), sync_interval_minutes=interval
    )
