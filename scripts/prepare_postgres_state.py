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
from export_postgres_tracking import export

from aquest.market_data.pool_simulation_schema import ARCHIVE_DDL, SIMULATION_DDL
from aquest.market_data.store import DuckDbMarketDataStore
from aquest.strategy_discovery.duckdb_job_store import DuckDbStrategyJobStore
from aquest.strategy_pool.store import DuckDbStrategyPoolStore


def prepare(data: Path, backup: Path, work: Path) -> Path:
    split = data / "state.duckdb"
    source = split if split.is_file() else data / "market.duckdb"
    if source.is_file():
        backup_source = backup / source.name
        shutil.copy2(source, backup_source)
        wal = source.with_suffix(".duckdb.wal")
        if source == split and not wal.is_file():
            return backup_source
        target = work / source.name
        shutil.copy2(backup_source, target)
        if wal.is_file():
            shutil.copy2(wal, backup / wal.name)
            shutil.copy2(backup / wal.name, work / wal.name)
        with duckdb.connect(str(target)) as connection:
            connection.execute("CHECKPOINT")
        if source == split:
            return target

    store = DuckDbMarketDataStore(work / "market.duckdb")
    DuckDbStrategyPoolStore(store).initialize()
    DuckDbStrategyJobStore(store).initialize()
    with store.state_write_transaction() as connection:
        connection.execute(ARCHIVE_DDL)
        connection.execute(SIMULATION_DDL)
    store.ensure_state_database()
    return store.state_database_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    args = parser.parse_args()
    # The helper container uses PostgreSQL for networking and DuckDB only for its private copy.
    os.environ.pop("AQUEST_POSTGRES_STATE_DSN", None)
    output = sys.stdout
    with (
        tempfile.TemporaryDirectory(prefix="aquest-state-", dir=args.backup) as tmp,
        contextlib.redirect_stdout(sys.stderr),
    ):
        source = prepare(args.data, args.backup, Path(tmp))
        export(source, output)


if __name__ == "__main__":
    main()
