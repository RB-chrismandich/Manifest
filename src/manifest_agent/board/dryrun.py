"""A client wrapper that reads through to Todoist but only records writes."""

from __future__ import annotations

import itertools
from collections.abc import Mapping
from typing import Any

from manifest_agent.board.todoist import TodoistClient


class DryRunClient:
    """Pass reads to ``inner``; describe every write in :attr:`writes` instead."""

    def __init__(self, inner: TodoistClient) -> None:
        self._inner = inner
        self._ids = itertools.count(1)
        self.writes: list[str] = []

    def list_objects(
        self, kind: str, params: Mapping[str, str] | None = None
    ) -> list[dict[str, Any]]:
        return self._inner.list_objects(kind, params)

    def create_object(self, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        label = payload.get("name") or payload.get("content") or kind
        self.writes.append(f"create {kind[:-1]} {label!r}")
        return {"id": f"dry-{next(self._ids)}", **payload}

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self._inner.get_task(task_id)

    def update_task(self, task_id: str, payload: Mapping[str, Any]) -> None:
        self.writes.append(f"update task {task_id} ({', '.join(sorted(payload))})")

    def move_task(self, task_id: str, section_id: str) -> None:
        self.writes.append(f"move task {task_id} to section {section_id}")

    def set_task_completed(self, task_id: str, completed: bool) -> None:
        verb = "complete" if completed else "reopen"
        self.writes.append(f"{verb} task {task_id}")

    def current_user(self) -> dict[str, Any]:
        return self._inner.current_user()
