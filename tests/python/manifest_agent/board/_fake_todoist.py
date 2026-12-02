"""In-memory stand-in for the Todoist API v1 used by the board tests."""

from __future__ import annotations

import itertools
from collections.abc import Mapping
from typing import Any

OWNER_UID = "9001"  # the account that owns the fake token


def _owner() -> dict[str, Any]:
    """``current_user`` for the fake: the account that owns the token."""
    return {"id": OWNER_UID, "full_name": "Board Owner"}


class FakeTodoist:
    """Implements the TodoistClient protocol over plain dicts.

    ``calls`` logs every write so tests can assert that nothing outside the
    board was touched and that idempotent runs make no writes.
    """

    def __init__(self) -> None:
        self._ids = itertools.count(100)
        self.objects: dict[str, dict[str, dict[str, Any]]] = {
            kind: {}
            for kind in (
                "projects",
                "sections",
                "labels",
                "tasks",
                "comments",
                "filters",
            )
        }
        self.calls: list[tuple[str, str]] = []
        self.current_user = _owner

    # -- helpers for tests ----------------------------------------------------

    def seed(self, kind: str, **fields: Any) -> dict[str, Any]:
        obj = {"id": str(next(self._ids)), **fields}
        self.objects[kind][obj["id"]] = obj
        return obj

    def human_comment(
        self, task_id: str, content: str, uid: str = OWNER_UID
    ) -> dict[str, Any]:
        return self.seed("comments", task_id=task_id, content=content, posted_uid=uid)

    def human_move(self, task_id: str, section_id: str) -> None:
        self.objects["tasks"][task_id]["section_id"] = section_id

    def human_complete(self, task_id: str) -> None:
        self.objects["tasks"][task_id]["checked"] = True

    def find(self, kind: str, **fields: Any) -> list[dict[str, Any]]:
        return [
            obj
            for obj in self.objects[kind].values()
            if all(obj.get(key) == value for key, value in fields.items())
        ]

    # -- TodoistClient protocol -------------------------------------------------

    def list_objects(
        self, kind: str, params: Mapping[str, str] | None = None
    ) -> list[dict[str, Any]]:
        rows = list(self.objects[kind].values())
        if kind == "tasks":
            rows = [row for row in rows if not row.get("checked")]
        for key, value in (params or {}).items():
            if key == "label":
                rows = [row for row in rows if value in (row.get("labels") or [])]
                continue
            rows = [row for row in rows if str(row.get(key)) == str(value)]
        return [dict(row) for row in rows]

    def create_object(self, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append(("create", kind))
        fields = dict(payload)
        if kind == "comments":
            fields.setdefault("posted_uid", OWNER_UID)  # the token's own account
        obj = self.seed(kind, **fields)
        if kind == "tasks":
            obj.setdefault("checked", False)
            if obj.get("section_id"):
                section = self.objects["sections"][obj["section_id"]]
                assert section["project_id"] == obj["project_id"]
        return dict(obj)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        task = self.objects["tasks"].get(task_id)
        return dict(task) if task else None

    def update_task(self, task_id: str, payload: Mapping[str, Any]) -> None:
        self.calls.append(("update", task_id))
        self.objects["tasks"][task_id].update(payload)

    def move_task(self, task_id: str, section_id: str) -> None:
        self.calls.append(("move", task_id))
        section = self.objects["sections"][section_id]
        task = self.objects["tasks"][task_id]
        task["section_id"] = section_id
        task["project_id"] = section["project_id"]

    def set_task_completed(self, task_id: str, completed: bool) -> None:
        self.calls.append(("complete" if completed else "reopen", task_id))
        task = self.objects["tasks"][task_id]
        due = task.get("due") or {}
        if completed and due.get("is_recurring"):  # Todoist schedules the next one
            task["due"] = {**due, "date": f"{due['date']}+"}
            return
        task["checked"] = completed
