"""Reports and acknowledgements that could not take the ledger lock in time.

A hook must never stall its harness behind a long ``board sync``. When the
ledger lock is busy (or a sync holds it across a slow network), ``report`` and
``ack`` write one small JSON file here instead; the next process that takes
the lock applies the spool in arrival order before doing its own work, and
deletes each file only after the ledger that includes it is written. Nothing
in the spool ever leaves the device.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any


class Spool:
    def __init__(self, root: Path) -> None:
        self.root = root

    def put(self, kind: str, payload: dict[str, Any]) -> Path:
        """Write one entry atomically (mode 0600); returns its path."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}.json"
        body = json.dumps({"kind": kind, "payload": payload, "at": time.time()})
        fd, temporary = tempfile.mkstemp(dir=self.root, prefix=".spool.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            target = self.root / name
            os.replace(temporary, target)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        return target

    def pending(self) -> list[tuple[Path, dict[str, Any]]]:
        """Entries in arrival order; unreadable files are skipped, not lost."""
        if not self.root.is_dir():
            return []
        entries = []
        for path in sorted(self.root.glob("*.json")):
            try:
                entries.append((path, json.loads(path.read_text("utf-8"))))
            except (OSError, ValueError):
                continue
        return entries

    @staticmethod
    def discard(paths: list[Path]) -> None:
        for path in paths:
            path.unlink(missing_ok=True)
