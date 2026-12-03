"""Prepare a private DuckDB state copy and stream the PostgreSQL import."""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

import duckdb
from export_postgres_market import export_market
from export_postgres_tracking import export

from aquest.market_data.pool_simulation_schema import ARCHIVE_DDL, SIMULATION_DDL
from aquest.market_data.store import DuckDbMarketDataStore
from aquest.strategy_discovery.duckdb_job_store import DuckDbStrategyJobStore
from aquest.strategy_pool.store import DuckDbStrategyPoolStore


def copy_database(source: Path, backup: Path, work: Path, *, writable: bool) -> Path:
    backup_source = backup / source.name
    shutil.copy2(source, backup_source)
    wal = source.with_suffix(".duckdb.wal")
    if wal.is_file():
        shutil.copy2(wal, backup / wal.name)
    elif not writable:
        return backup_source
    target = work / source.name
    shutil.copy2(backup_source, target)
    if wal.is_file():
        shutil.copy2(backup / wal.name, work / wal.name)
        with duckdb.connect(str(target)) as connection:
            connection.execute("CHECKPOINT")
    return target


def prepare(data: Path, backup: Path, work: Path) -> Path:
    split = data / "state.duckdb"
    if split.is_file():
        return copy_database(split, backup, work, writable=False)
    source = data / "market.duckdb"
    if source.is_file():
        copy_database(source, backup, work, writable=True)

    store = DuckDbMarketDataStore(work / "market.duckdb")
    DuckDbStrategyPoolStore(store).initialize()
    DuckDbStrategyJobStore(store).initialize()
    with store.state_write_transaction() as connection:
        connection.execute(ARCHIVE_DDL)
        connection.execute(SIMULATION_DDL)
    store.ensure_state_database()
    return store.state_database_path


def prepare_market(data: Path, backup: Path, work: Path) -> Path:
    source = data / "market.duckdb"
    if source.is_file():
        return copy_database(source, backup, work, writable=False)
    target = work / source.name
    DuckDbMarketDataStore(target).status()
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--market", action="store_true")
    args = parser.parse_args()
    # The helper container uses PostgreSQL for networking and DuckDB only for its private copy.
    for flag in (
        "AQUEST_POSTGRES_STATE_DSN",
        "AQUEST_POSTGRES_HISTORY_ENABLED",
        "AQUEST_POSTGRES_MARKET_ENABLED",
    ):
        os.environ.pop(flag, None)
    output = sys.stdout
    with (
        tempfile.TemporaryDirectory(prefix="aquest-state-", dir=args.backup) as tmp,
        contextlib.redirect_stdout(sys.stderr),
    ):
        if args.market:
            source = prepare_market(args.data, args.backup, Path(tmp))
            export_market(source, output, include_history=True, include_runtime=True)
        else:
            source = prepare(args.data, args.backup, Path(tmp))
            export(source, output)


if __name__ == "__main__":
    main()
