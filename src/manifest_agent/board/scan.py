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
"""

from __future__ import annotations

import time
from importlib.resources import files

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.structure import Layout
from manifest_agent.board.todoist import TodoistClient

_DAY = 24 * 3600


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

    def candidates(self, state: LedgerState, now: float | None = None) -> list[dict]:
        """Active tasks outside the board that have not been looked at lately."""
        return _candidates(self, state, now)

    def suggest(self, state: LedgerState, task_id: str, how: str) -> None:
        """Add the suggest label and a short how-I'd-do-it comment to one task."""
        _suggest(self, state, task_id, how)


def _candidates(
    scan: TaskScan, state: LedgerState, now: float | None = None
) -> list[dict]:
    client, config, layout = scan.client, scan.config, scan.layout
    stamp = now if now is not None else time.time()
    forget_old(state, config, stamp)
    names = {str(row["id"]): str(row.get("name") or "") for row in _projects(client)}
    found = []
    for task in client.list_objects("tasks"):
        task_id = str(task["id"])
        if not _eligible(config, layout, task):
            continue
        if task_id in state.scanned:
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


def mark_scanned(
    state: LedgerState, task_ids: list[str], now: float | None = None
) -> None:
    """Record that these tasks were reviewed, suggested or not."""
    stamp = now if now is not None else time.time()
    for task_id in task_ids:
        state.scanned[str(task_id)] = stamp


def forget_old(state: LedgerState, config: BoardConfig, now: float) -> None:
    """Drop review marks past the rescan window so the ledger stays small."""
    window = config.scan.rescan_days * _DAY
    state.scanned = {
        task_id: stamp
        for task_id, stamp in state.scanned.items()
        if now - stamp < window
    }


def _suggest(scan: TaskScan, state: LedgerState, task_id: str, how: str) -> None:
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
    state.scanned[str(task_id)] = time.time()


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
