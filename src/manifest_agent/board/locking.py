"""Exclusive file locks for the board ledger, with a wait limit.

POSIX uses ``fcntl.flock``. Windows uses ``msvcrt.locking`` on the first byte
of the lock file; that branch is written to the documented API but has not
been run on Windows (see docs/BOARD.md, "Windows").
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows only
    fcntl = None  # type: ignore[assignment]
    import msvcrt

_POLL_SECONDS = 0.05


class LockBusy(RuntimeError):
    """Another process held the lock for longer than the caller would wait."""


def _try_lock(descriptor: int) -> bool:
    if fcntl is not None:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
    try:  # pragma: no cover - Windows only
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


def _unlock(descriptor: int) -> None:
    if fcntl is not None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return
    os.lseek(descriptor, 0, os.SEEK_SET)  # pragma: no cover - Windows only
    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)  # pragma: no cover


@contextmanager
def exclusive(path: Path, timeout: float | None = None) -> Iterator[None]:
    """Hold an exclusive lock on ``path``; wait at most ``timeout`` seconds.

    ``timeout=None`` waits as long as it takes; ``0`` tries once.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not _try_lock(descriptor):
            if deadline is not None and time.monotonic() >= deadline:
                raise LockBusy(f"{path.name} is held by another manifest process")
            time.sleep(_POLL_SECONDS)
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        os.close(descriptor)
