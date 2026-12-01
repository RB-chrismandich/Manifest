"""Adapters that turn existing agent ledgers into board work items.

Only the manifest-delegate job store is read today. It is read as plain JSON,
never imported, so the board does not depend on the delegate runtime being
installed, and it is never written.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from manifest_agent.board.config import BoardConfig
from manifest_agent.board.ledger import LedgerState
from manifest_agent.board.model import Step, WorkItem

DELEGATIONS_DIR_ENV = "MANIFEST_DELEGATIONS_DIR"
_TITLE_LIMIT = 80

# delegate job state -> board column
_DELEGATE_STEPS = {
    "queued": Step.QUEUED,
    "running": Step.WORKING,
    "fallback_pending": Step.REVIEW,  # waiting on a human recovery decision
    "fallback_prepared": Step.WORKING,
    "completed": Step.REVIEW,  # result is ready for the parent to verify
    "failed": Step.BLOCKED,
    "timeout": Step.BLOCKED,
    "dispatch_unknown": Step.BLOCKED,
    "fallback_rejected": Step.BLOCKED,
    "cancelled": Step.DONE,
}


def delegations_root() -> Path:
    override = os.environ.get(DELEGATIONS_DIR_ENV)
    if override:
        return Path(override)
    return Path.home() / ".claude/.agent_outputs/delegations"


def delegate_items(config: BoardConfig, root: Path | None = None) -> list[WorkItem]:
    base = root or delegations_root()
    if not base.is_dir():
        return []
    items = []
    for record_path in sorted(base.glob("*/*/record.json")):
        item = _delegate_item(config, record_path)
        if item is not None:
            items.append(item)
    return items


def import_delegate_jobs(
    state: LedgerState, config: BoardConfig, root: Path | None = None
) -> list[str]:
    """Upsert delegate jobs into the ledger; returns the item ids that changed."""
    changed = []
    for item in delegate_items(config, root):
        card = state.cards.get(item.item_id)
        if card is not None and card.completed:
            continue  # archived on the board; do not resurrect it
        if state.items.get(item.item_id) != item:
            state.items[item.item_id] = item
            changed.append(item.item_id)
    return changed


def _delegate_item(config: BoardConfig, record_path: Path) -> WorkItem | None:
    try:
        record = json.loads(record_path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    job_id = str(record.get("job_id") or record_path.parent.name)
    kind = str(record.get("kind") or "task")
    if kind == "gate":
        return None  # internal stop-hook gate runs are not agent work
    state = str(record.get("state") or "queued")
    step = _DELEGATE_STEPS.get(state, Step.WORKING)
    if kind == "review" and state == "completed":
        step = Step.DONE
    workspace = record_path.parent.parent.name.rsplit("-", 1)[0] or "workspace"
    return WorkItem(
        item_id=f"delegate-{job_id[:12]}",
        title=f"{workspace}: {_prompt_title(record_path.parent, kind)}",
        workstream=config.default_workstream,
        device=config.device,
        harness=str(record.get("backend") or "delegate"),
        step=step,
        summary=f"Delegate {kind} job, state {state}.",
        source="delegate",
        source_ref=job_id,
        url=record.get("session_url")
        if isinstance(record.get("session_url"), str)
        else None,
    )


def _prompt_title(job_dir: Path, kind: str) -> str:
    try:
        text = (job_dir / "prompt.txt").read_text("utf-8")
    except OSError:
        return f"delegate {kind}"
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line if len(line) <= _TITLE_LIMIT else line[: _TITLE_LIMIT - 1] + "…"
    return f"delegate {kind}"
