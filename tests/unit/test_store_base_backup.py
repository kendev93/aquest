from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import duckdb
import pytest

from aquest.market_data.maintenance import cleanup_database_backups, create_database_backup
from aquest.market_data.store_base import _DuckDbStoreBase


def test_store_base_retains_recent_backups_and_cleans_expired_ones(tmp_path) -> None:
    database = tmp_path / "market.duckdb"
    with duckdb.connect(str(database)) as connection:
        connection.execute("CREATE TABLE sample (value INTEGER)")
        connection.execute("INSERT INTO sample VALUES (1)")

    store = _DuckDbStoreBase(database)
    first = store._backup_file()
    second = store._backup_file()

    backups = list(tmp_path.glob("market.bak-*.duckdb"))
    assert first != second
    assert not first.exists()
    assert backups == [second]
    assert second.read_bytes() == database.read_bytes()

    old_timestamp = (datetime.now(timezone.utc) - timedelta(days=4)).timestamp()
    os.utime(second, (old_timestamp, old_timestamp))
    assert cleanup_database_backups(database, now=datetime.now(timezone.utc)) == (second,)
    assert not second.exists()


def test_backup_includes_state_database_and_cleans_the_pair(tmp_path) -> None:
    market = tmp_path / "market.duckdb"
    state = tmp_path / "state.duckdb"
    for path, table in ((market, "bars"), (state, "pool")):
        with duckdb.connect(str(path)) as connection:
            connection.execute(f"CREATE TABLE {table} (value INTEGER)")
            connection.execute(f"INSERT INTO {table} VALUES (1)")

    store = _DuckDbStoreBase(market)
    first = store._backup_file()
    second = store._backup_file()

    market_backups = list(tmp_path.glob("market.bak-*.duckdb"))
    state_backups = list(tmp_path.glob("state.bak-*.duckdb"))
    assert not first.exists()
    assert market_backups == [second]
    assert len(state_backups) == 1
    assert state_backups[0].read_bytes() == state.read_bytes()


def test_backup_refuses_when_disk_is_full(tmp_path, monkeypatch) -> None:
    market = tmp_path / "market.duckdb"
    with duckdb.connect(str(market)) as connection:
        connection.execute("CREATE TABLE sample (value INTEGER)")

    monkeypatch.setattr(
        "aquest.market_data.maintenance.shutil.disk_usage",
        lambda _path: SimpleNamespace(free=0),
    )

    with pytest.raises(RuntimeError, match="空间不足"):
        create_database_backup(market)

    assert not list(tmp_path.glob("market.bak-*"))


def test_backup_rejects_an_unreadable_copy(tmp_path, monkeypatch) -> None:
    market = tmp_path / "market.duckdb"
    with duckdb.connect(str(market)) as connection:
        connection.execute("CREATE TABLE sample (value INTEGER)")

    def broken_copy(source, target, *args, **kwargs) -> None:
        del source, args, kwargs
        with open(target, "wb") as handle:
            handle.write(b"not a duckdb file")

    monkeypatch.setattr("aquest.market_data.maintenance.shutil.copy2", broken_copy)

    with pytest.raises(RuntimeError, match="备份校验失败"):
        create_database_backup(market)

    assert not list(tmp_path.glob("market.bak-*"))
