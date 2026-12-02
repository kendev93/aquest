"""整理换库的跨进程门禁：写者与换文件不能同时持有数据库。"""

from __future__ import annotations

import shutil
import threading
from pathlib import Path

import pytest

from aquest.market_data.maintenance import swap_in_compacted_database
from aquest.market_data.maintenance_lock import (
    MaintenanceBusy,
    exclusive_maintenance_lock,
    maintenance_in_progress,
    shared_write_lock,
)
from aquest.market_data.store import DuckDbMarketDataStore


def _holding_writer(path: Path):
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def run() -> None:
        try:
            with shared_write_lock(path):
                entered.set()
                release.wait(timeout=5)
        except BaseException as exc:  # pragma: no cover - 只用于把子线程错误带回主线程
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert entered.wait(timeout=2)
    return release, errors, thread


def test_a_live_writer_blocks_the_file_swap(tmp_path: Path) -> None:
    path = tmp_path / "market.duckdb"
    release, errors, thread = _holding_writer(path)
    try:
        with pytest.raises(MaintenanceBusy):
            with exclusive_maintenance_lock(path, wait_seconds=0):
                pass
    finally:
        release.set()
        thread.join(timeout=2)
    assert not errors


def test_swap_never_replaces_the_file_while_a_writer_is_active(tmp_path: Path) -> None:
    path = tmp_path / "market.duckdb"
    store = DuckDbMarketDataStore(path)
    store.status()
    before = path.read_bytes()
    compacted = tmp_path / "compacted.duckdb"
    shutil.copy2(path, compacted)

    release, errors, thread = _holding_writer(path)
    try:
        with pytest.raises(MaintenanceBusy):
            swap_in_compacted_database(
                path,
                compacted,
                validate=lambda _path: None,
                retention_days=0,
                lock_wait_seconds=0,
            )
    finally:
        release.set()
        thread.join(timeout=2)
    assert not errors
    assert path.read_bytes() == before


def test_only_one_exclusive_swap_can_run(tmp_path: Path) -> None:
    path = tmp_path / "market.duckdb"
    with exclusive_maintenance_lock(path):
        with pytest.raises(MaintenanceBusy):
            with exclusive_maintenance_lock(path, wait_seconds=0):
                pass


def test_the_exclusive_holder_can_still_take_a_shared_write_lock(tmp_path: Path) -> None:
    """维护线程内部的写会话不能自己等自己（flock 按 fd 计锁）。"""

    path = tmp_path / "market.duckdb"
    with exclusive_maintenance_lock(path):
        with shared_write_lock(path):
            pass


def test_marker_only_exists_during_the_critical_section(tmp_path: Path) -> None:
    path = tmp_path / "market.duckdb"
    assert maintenance_in_progress(path) is False
    with exclusive_maintenance_lock(path):
        assert maintenance_in_progress(path) is True
    assert maintenance_in_progress(path) is False
