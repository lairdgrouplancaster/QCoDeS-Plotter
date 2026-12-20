"""Per-process temporary log directories for pytest processes.

Each directory is named after its owner process (PID and start time), under one
fixed parent. A pytest process killed by a timeout or by its controller cannot
remove its own directory, so each new process prunes directories whose owner
has exited. A directory whose owner cannot be identified is pruned only once it
is old enough that no test process can still be using it.
"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

import psutil

PARENT_NAME = "qplot-test-logs"
STALE_AFTER_SECONDS = 24 * 60 * 60


def default_parent() -> Path:
    return Path(tempfile.gettempdir()) / PARENT_NAME


def owner_tag(process: psutil.Process | None = None) -> str:
    process = process or psutil.Process()
    return f"{process.pid}-{round(process.create_time() * 1000)}"


def owner_alive(name: str) -> bool | None:
    """Return whether the directory's owner runs, or None if that is unknown."""
    try:
        pid_text, started_text, _ = name.split("-", 2)
        pid, started = int(pid_text), int(started_text)
    except ValueError:
        return None
    try:
        return owner_tag(psutil.Process(pid)) == f"{pid}-{started}"
    except psutil.NoSuchProcess:
        return False
    except psutil.Error:
        return None


def prune_stale(parent: Path, *, stale_after: float = STALE_AFTER_SECONDS) -> None:
    now = time.time()
    for entry in parent.iterdir():
        if not entry.is_dir():
            continue
        alive = owner_alive(entry.name)
        if alive is True:
            continue
        if alive is None:
            try:
                if now - entry.stat().st_mtime < stale_after:
                    continue
            except OSError:
                continue
        shutil.rmtree(entry, ignore_errors=True)


def create(parent: Path | None = None) -> Path:
    """Create this process's log directory after pruning abandoned ones."""
    parent = parent or default_parent()
    parent.mkdir(exist_ok=True)
    prune_stale(parent)
    return Path(tempfile.mkdtemp(prefix=f"{owner_tag()}-", dir=parent))
