"""Cross-process gate around the file-level database swap during compaction.

``_WRITE_LOCK`` is a process-local ``RLock``. Compaction replaces the live
DuckDB file with ``os.replace``: a second writer (CLI import, another backend,
an external script) that already opened the old inode would keep writing to a
file that no longer has a directory entry, and its work disappears on restart.

All market-DB writers take a shared ``flock`` on a sidecar lock file; the swap
takes an exclusive one. A writer that starts during the swap waits for it to
finish, and the swap refuses to start while writers are active.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DEFAULT_LOCK_WAIT_SECONDS = 30.0
_LOCAL = threading.local()


class MaintenanceBusy(RuntimeError):
    """Another writer or another compaction currently owns the database."""


def _lock_path(database_path: str | Path) -> Path:
    path = Path(database_path).expanduser()
    return path.with_name(f"{path.name}.maintenance.lock")


def _marker_path(database_path: str | Path) -> Path:
    path = Path(database_path).expanduser()
    return path.with_name(f"{path.name}.maintenance")


def _key(database_path: str | Path) -> str:
    return str(_lock_path(database_path))


def _exclusive_held_here(database_path: str | Path) -> bool:
    return getattr(_LOCAL, "exclusive", None) == _key(database_path)


@contextmanager
def shared_write_lock(database_path: str | Path) -> Iterator[None]:
    """Hold a shared cross-process lock for the lifetime of one write session."""

    # flock 是「每个 open file description」一把锁：同一进程里已经持排他锁的
    # 维护线程若再取共享锁会自己等自己，必须短路。
    if _exclusive_held_here(database_path):
        yield
        return
    path = _lock_path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


@contextmanager
def exclusive_maintenance_lock(
    database_path: str | Path,
    *,
    wait_seconds: float = DEFAULT_LOCK_WAIT_SECONDS,
) -> Iterator[None]:
    """Take the exclusive lock for the swap; refuse instead of waiting forever."""

    path = _lock_path(database_path)
    marker = _marker_path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise MaintenanceBusy(
                        "行情库正被其它进程写入或另一次整理尚未结束，本次跳过文件级替换"
                    ) from None
                time.sleep(0.05)
        _LOCAL.exclusive = _key(database_path)
        marker.write_text(
            json.dumps({"pid": os.getpid(), "started_at": time.time()}),
            encoding="utf-8",
        )
        try:
            yield
        finally:
            _LOCAL.exclusive = None
            marker.unlink(missing_ok=True)
    finally:
        if acquired:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def maintenance_in_progress(database_path: str | Path) -> bool:
    """Whether a compaction swap is currently in its critical section."""

    return _marker_path(database_path).is_file()
