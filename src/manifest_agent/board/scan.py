"""Daily scan: suggest which of the user's own tasks an agent could finish.

The judgement is made by an agent, not by this module. ``TaskScan.candidates`` lists
the tasks worth a look and ``scan_prompt`` tells the agent how to judge them;
the agent then calls ``TaskScan.suggest`` for each task it thinks it can finish, which
adds the suggest label (``could-agent``) and one bot-marked comment saying how
it would do it. Nothing is handed off here: the user swaps the suggest label
for the agent label, and the GTD handoff takes it from there.

Like the handoff, this reaches outside the board tree, so it is narrow: it
only reads active tasks outside the board, and the only writes are that one
label and that one comment on a task the agent named.

Which tasks were reviewed lately is kept on Todoist too: one task named
``Manifest scan log`` in the board's root project, whose comments each list
the task ids one review covered. It is made the first time a review is
recorded, and any device reads it.
"""

from __future__ import annotations

import time
from importlib.resources import files

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.structure import Layout
from manifest_agent.board.todoist import TodoistClient

_DAY = 24 * 3600
LOG_TITLE = "Manifest scan log"
LOG_KEY = "manifest-log: scan"


class ScanError(ValueError):
    """The named task cannot be suggested (missing, on the board, or held)."""


class TaskScan:
    """Reads the user's own tasks and writes the suggest label and comment."""

    def __init__(
        self, client: TodoistClient, config: BoardConfig, layout: Layout
    ) -> None:
        self.client = client
        self.config = config
        self.layout = layout

    def candidates(self, now: float | None = None) -> list[dict]:
        """Active tasks outside the board that have not been looked at lately."""
        return _candidates(self, now)

    def suggest(self, task_id: str, how: str) -> None:
        """Add the suggest label and a short how-I'd-do-it comment to one task."""
        _suggest(self, task_id, how)

    def mark_scanned(self, task_ids: list[str], now: float | None = None) -> None:
        """Record that these tasks were reviewed, suggested or not."""
        ids = [str(task_id) for task_id in task_ids if str(task_id).strip()]
        if not ids:
            return
        stamp = int(now if now is not None else time.time())
        body = f"{self.config.bot_marker} scanned {stamp}: {' '.join(ids)}"
        task_id = self._log(create=True)
        self.client.create_object("comments", {"task_id": task_id, "content": body})

    def reviewed(self, now: float | None = None) -> set[str]:
        """Task ids reviewed within the rescan window."""
        task_id = self._log(create=False)
        if task_id is None:
            return set()
        stamp = now if now is not None else time.time()
        window = self.config.scan.rescan_days * _DAY
        prefix = f"{self.config.bot_marker} scanned "
        found: set[str] = set()
        for comment in self.client.list_objects("comments", {"task_id": task_id}):
            content = str(comment.get("content") or "")
            if not content.startswith(prefix):
                continue
            when, _, ids = content[len(prefix) :].partition(": ")
            try:
                if stamp - float(when) < window:
                    found.update(ids.split())
            except ValueError:
                continue
        return found

    def _log(self, create: bool) -> str | None:
        """The scan log task's id (made on first use when ``create``)."""
        for task in self.client.list_objects(
            "tasks", {"project_id": self.layout.root_id}
        ):
            if LOG_KEY in str(task.get("description") or "").splitlines():
                return str(task["id"])
        if not create:
            return None
        task = self.client.create_object(
            "tasks",
            {
                "content": LOG_TITLE,
                "description": "Manifest records which of your tasks its daily "
                "scan has looked at in this task's comments. Leave it open; "
                "deleting it only means tasks get looked at again.\n\n"
                f"---\n{LOG_KEY}",
                "project_id": self.layout.root_id,
            },
        )
        return str(task["id"])


def _candidates(scan: TaskScan, now: float | None = None) -> list[dict]:
    client, config, layout = scan.client, scan.config, scan.layout
    reviewed = scan.reviewed(now)
    names = {str(row["id"]): str(row.get("name") or "") for row in _projects(client)}
    found = []
    for task in client.list_objects("tasks"):
        task_id = str(task["id"])
        if not _eligible(config, layout, task) or task_id in reviewed:
            continue
        found.append(
            {
                "task_id": task_id,
                "content": str(task.get("content") or ""),
                "description": str(task.get("description") or ""),
                "project": names.get(str(task.get("project_id")), ""),
                "labels": list(task.get("labels") or []),
                "due": (task.get("due") or {}).get("date"),
            }
        )
        if len(found) >= config.scan.max_tasks:
            break
    return found


def _suggest(scan: TaskScan, task_id: str, how: str) -> None:
    client, config, layout = scan.client, scan.config, scan.layout
    label = config.scan.suggest_label
    if not label:
        raise ScanError("scan.suggest_label is empty; suggestions are turned off")
    text = " ".join(how.split())
    if not text:
        raise ScanError("say briefly how the agent would do it (--how)")
    task = client.get_task(task_id)
    if task is None or task.get("checked") or task.get("is_deleted"):
        raise ScanError(f"task {task_id} is not an active task")
    if not _eligible(config, layout, task):
        raise ScanError(f"task {task_id} is on the board, handed off, or held")
    labels = [str(name) for name in task.get("labels") or []]
    client.update_task(task_id, {"labels": [*labels, label]})
    client.create_object(
        "comments",
        {"task_id": task_id, "content": f"{config.bot_marker} {label}: {text}"},
    )
    scan.mark_scanned([task_id])


def scan_prompt(config: BoardConfig) -> str:
    text = files("manifest_agent.data").joinpath("board_scan.md").read_text("utf-8")
    return text.replace("{label}", config.scan.suggest_label).replace(
        "{agent}", config.agent_label
    )


def _eligible(config: BoardConfig, layout: Layout, task: dict) -> bool:
    board = layout.project_ids() | {layout.root_id}
    held = {
        config.agent_label,
        config.scan.suggest_label,
        config.handoff.waiting_label,
    } - {""}
    labels = set(task.get("labels") or [])
    return (
        str(task.get("project_id")) not in board
        and not task.get("checked")
        and not task.get("parent_id")
        and not labels & held
    )


def _projects(client: TodoistClient) -> list[dict]:
    return client.list_objects("projects")
