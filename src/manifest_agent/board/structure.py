"""Find or create the board's Todoist projects, sections, and labels.

``plan_layout`` only reads and returns the list of things that would be
created; ``apply_layout`` creates them. Both match existing objects by name so
re-running is idempotent, and both refuse to treat any project outside the
configured root as part of the board.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.model import Step
from manifest_agent.board.todoist import TodoistClient


class LayoutMissing(RuntimeError):
    """The board does not exist yet; run ``manifest board setup --apply``."""


@dataclass
class Layout:
    root_id: str
    projects: dict[str, str] = field(default_factory=dict)  # workstream -> id
    sections: dict[tuple[str, Step], str] = field(default_factory=dict)
    heads: dict[str, Step] = field(default_factory=dict)  # section id -> step
    labels: set[str] = field(default_factory=set)

    def project_ids(self) -> set[str]:
        return set(self.projects.values())

    def section_id(self, workstream: str, step: Step) -> str:
        return self.sections[(workstream, step)]

    def step_of(self, section_id: str | None) -> Step | None:
        """The step a card in this column is read as (None: not a board column)."""
        return self.heads.get(section_id or "")

    def record_column(
        self, config: BoardConfig, key: str, column: str, section_id: str
    ) -> None:
        for step, name in config.columns.items():
            if name == column:
                self.sections[(key, step)] = section_id
        head = config.head_step(column)
        if head is not None:
            self.heads[section_id] = head


def plan_layout(client: TodoistClient, config: BoardConfig) -> list[str]:
    """Describe what ``apply_layout`` would create, creating nothing."""
    planned: list[str] = []
    _walk(client, config, planned, create=False)
    return planned


def apply_layout(client: TodoistClient, config: BoardConfig) -> Layout:
    layout = _walk(client, config, [], create=True)
    if layout is None:  # pragma: no cover - create=True always yields a layout
        raise LayoutMissing("board layout could not be created")
    return layout


def load_layout(client: TodoistClient, config: BoardConfig) -> Layout:
    """Resolve the existing board, failing if any piece is missing."""
    planned: list[str] = []
    layout = _walk(client, config, planned, create=False)
    if planned or layout is None:
        raise LayoutMissing(
            "board is incomplete in Todoist ("
            + "; ".join(planned)
            + "); run: manifest board setup --apply"
        )
    return layout


def ensure_labels(
    client: TodoistClient, layout: Layout, names: Iterable[str]
) -> list[str]:
    """Create any label the board needs that the account does not have yet."""
    created = []
    for name in names:
        if name not in layout.labels:
            client.create_object("labels", {"name": name})
            layout.labels.add(name)
            created.append(name)
    return created


def _walk(
    client: TodoistClient, config: BoardConfig, planned: list[str], create: bool
) -> Layout | None:
    projects = client.list_objects("projects")
    root = _find(projects, config.root_project, parent_id=None)
    if root is None:
        planned.append(f"create project {config.root_project!r}")
        if not create:
            planned.extend(_plan_children(config))
            return None
        root = client.create_object("projects", {"name": config.root_project})
    layout = Layout(root_id=str(root["id"]))
    layout.labels = {str(label["name"]) for label in client.list_objects("labels")}
    for stream in config.workstreams:
        project = _find(projects, stream.name, parent_id=layout.root_id)
        if project is None:
            planned.append(f"create project {config.root_project}/{stream.name}")
            if not create:
                planned.extend(
                    f"create section {stream.name}/{name}"
                    for name in config.column_names()
                )
                continue
            project = client.create_object(
                "projects",
                {
                    "name": stream.name,
                    "parent_id": layout.root_id,
                    "view_style": "board",
                },
            )
        layout.projects[stream.key] = str(project["id"])
        _walk_sections(client, config, layout, (stream.key, stream.name), planned)
        if create:
            _create_sections(client, config, layout, stream.key)
    for label in (config.agent_label, config.scan.suggest_label):
        if label and label not in layout.labels:
            planned.append(f"create label {label!r}")
            if create:
                ensure_labels(client, layout, [label])
    return layout


def _walk_sections(
    client: TodoistClient,
    config: BoardConfig,
    layout: Layout,
    stream: tuple[str, str],
    planned: list[str],
) -> None:
    """Record existing columns; note missing ones in ``planned``."""
    key, name = stream
    existing = {
        str(section["name"]): str(section["id"])
        for section in client.list_objects(
            "sections", {"project_id": layout.projects[key]}
        )
    }
    for column in config.column_names():
        if column in existing:
            layout.record_column(config, key, column, existing[column])
        else:
            planned.append(f"create section {name}/{column}")


def _create_sections(
    client: TodoistClient, config: BoardConfig, layout: Layout, key: str
) -> None:
    for column in config.column_names():
        step = config.head_step(column)
        if step is None or (key, step) in layout.sections:
            continue
        section = client.create_object(
            "sections", {"name": column, "project_id": layout.projects[key]}
        )
        layout.record_column(config, key, column, str(section["id"]))


def _plan_children(config: BoardConfig) -> list[str]:
    planned = []
    for stream in config.workstreams:
        planned.append(f"create project {config.root_project}/{stream.name}")
        planned.extend(
            f"create section {stream.name}/{name}" for name in config.column_names()
        )
    planned.extend(
        f"create label {label!r}"
        for label in (config.agent_label, config.scan.suggest_label)
        if label
    )
    return planned


def plan_filter(client: TodoistClient, config: BoardConfig) -> list[str]:
    """The saved "Needs you" filter, if configured and not there yet."""
    if not config.needs_you_filter:
        return []
    names = {str(item.get("name")) for item in client.list_objects("filters")}
    if config.needs_you_filter in names:
        return []
    return [f"create filter {config.needs_you_filter!r} ({config.needs_you_query()})"]


def ensure_filter(client: TodoistClient, config: BoardConfig) -> bool:
    """Create the "Needs you" filter when missing; True if it was created.

    Kept apart from the layout so a missing filter (deleted, or over the free
    plan's filter limit) never stops ``sync``.
    """
    if not plan_filter(client, config):
        return False
    client.create_object(
        "filters",
        {"name": config.needs_you_filter, "query": config.needs_you_query()},
    )
    return True


def _find(projects: list[dict], name: str, parent_id: str | None) -> dict | None:
    for project in projects:
        if project.get("name") != name or project.get("is_archived"):
            continue
        parent = project.get("parent_id")
        if (str(parent) if parent is not None else None) == parent_id:
            return project
    return None
