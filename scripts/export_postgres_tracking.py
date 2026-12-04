"""Stream tracking state and signal archives from offline DuckDB into PostgreSQL."""

from __future__ import annotations

import argparse
import csv
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TextIO

from aquest.market_data.legacy_duckdb import duckdb

# Preserve JSON text, timestamp representations, and compressed checkpoint bytes verbatim.
TABLES = {
    "strategy_jobs": (
        "job_id text PRIMARY KEY",
        "operation text NOT NULL",
        "request_json text NOT NULL",
        "state_json text NOT NULL",
        "result_json text",
        "has_result boolean DEFAULT false",
        "status text NOT NULL",
        "cancel_requested boolean NOT NULL DEFAULT false",
        "worker_id text",
        "created_at double precision NOT NULL",
        "heartbeat_at double precision NOT NULL",
        "updated_at double precision NOT NULL",
    ),
    "strategy_pool_entries": (
        "market text NOT NULL",
        "code text NOT NULL",
        "name text NOT NULL DEFAULT ''",
        "annual_candidate_json text",
        "sharpe_candidate_json text",
        "manual_annual_json text",
        "manual_sharpe_json text",
        "status text NOT NULL DEFAULT 'pending'",
        "last_error text NOT NULL DEFAULT ''",
        "data_fingerprint text NOT NULL DEFAULT ''",
        "market_fingerprint text NOT NULL DEFAULT ''",
        "config_fingerprint text NOT NULL DEFAULT ''",
        "source_job_id text NOT NULL DEFAULT ''",
        "updated_at timestamp NOT NULL",
        "benchmark_json text",
    ),
    "strategy_pool_focus": (
        "market text NOT NULL",
        "code text NOT NULL",
        "name text NOT NULL DEFAULT ''",
        "created_at timestamp NOT NULL",
    ),
    "strategy_pool_focus_groups": (
        "group_id text PRIMARY KEY",
        "name text NOT NULL UNIQUE",
        "created_at timestamp NOT NULL",
    ),
    "strategy_pool_focus_members": (
        "group_id text NOT NULL",
        "market text NOT NULL",
        "code text NOT NULL",
        "name text NOT NULL DEFAULT ''",
        "created_at timestamp NOT NULL",
    ),
    "strategy_pool_research_settings": (
        "id integer PRIMARY KEY",
        "boards_json text NOT NULL",
        "exclude_st boolean NOT NULL DEFAULT false",
        "updated_at timestamp NOT NULL",
    ),
    "pool_tracking_versions": (
        "version_id text PRIMARY KEY",
        "market text NOT NULL",
        "code text NOT NULL",
        "objective text NOT NULL",
        "source text NOT NULL",
        "signature text NOT NULL",
        "candidate_json text NOT NULL",
        "created_at text NOT NULL",
        "launch_data_date text",
        "stopped_at text",
        "is_current boolean NOT NULL",
        "summary_json text",
        "snapshot bytea",
        "status text NOT NULL DEFAULT 'pending'",
        "last_error text NOT NULL DEFAULT ''",
        "updated_at text NOT NULL",
    ),
    "pool_simulation_signals": (
        "trade_date date NOT NULL",
        "objective text NOT NULL",
        "source_job text NOT NULL",
        "entries_json text NOT NULL",
        "archived_at timestamp NOT NULL",
    ),
    "pool_simulations": (
        "simulation_id text PRIMARY KEY",
        "config_json text NOT NULL",
        "state_json text NOT NULL",
    ),
}


COMPOSITE_PRIMARY_KEYS = {
    "strategy_pool_entries": "market, code",
    "strategy_pool_focus": "market, code",
    "strategy_pool_focus_members": "group_id, market, code",
    "pool_simulation_signals": "trade_date, objective",
}


def copy_tables(
    connection: duckdb.DuckDBPyConnection | None,
    output: TextIO,
    tables: Mapping[str, tuple[str, ...]],
    table_constraints: Mapping[str, tuple[str, ...]],
) -> None:
    if connection is not None:
        for table, definitions in tables.items():
            columns = ", ".join(definition.split()[0] for definition in definitions)
            connection.execute(f"SELECT {columns} FROM {table} LIMIT 0")

    writer = csv.writer(output, quoting=csv.QUOTE_NOTNULL, lineterminator="\r\n")
    for table, definitions in tables.items():
        columns = ", ".join(definition.split()[0] for definition in definitions)
        # Intentionally require an empty destination instead of updating existing rows.
        constraints = (*definitions, *table_constraints.get(table, ()))
        output.write(f"CREATE TABLE public.{table} ({', '.join(constraints)});\n")
        if connection is None:
            continue
        output.write(f"COPY public.{table} ({columns}) FROM STDIN WITH (FORMAT csv);\n")
        connection.execute(f"SELECT {columns} FROM {table}")
        row_count = 0
        while rows := connection.fetchmany(128):
            row_count += len(rows)
            for row in rows:
                writer.writerow(
                    "\\x" + value.hex() if isinstance(value, bytes) else value for value in row
                )
        output.write("\\.\n")
        output.write(
            "DO $$ BEGIN "
            f"IF (SELECT count(*) FROM public.{table}) <> {row_count} THEN "
            f"RAISE EXCEPTION 'Imported row count differs for {table}'; "
            "END IF; END $$;\n"
        )


def write_state_schema(connection: duckdb.DuckDBPyConnection | None, output: TextIO) -> None:
    copy_tables(
        connection,
        output,
        TABLES,
        {table: (f"PRIMARY KEY ({key})",) for table, key in COMPOSITE_PRIMARY_KEYS.items()},
    )
    output.write(
        "CREATE INDEX strategy_jobs_claim_idx "
        "ON public.strategy_jobs (created_at, job_id) WHERE status = 'queued';\n"
        "CREATE INDEX pool_tracking_current_idx "
        "ON public.pool_tracking_versions (market, code) WHERE is_current;\n"
    )
    schema_dir = Path(__file__).resolve().parents[1] / "aquest" / "strategy_discovery" / "sql"
    for schema in ("postgres_state_compat.sql", "postgres_queue.sql"):
        output.write((schema_dir / schema).read_text(encoding="utf-8"))


def export(source: Path, output: TextIO) -> None:
    with duckdb.connect(str(source), read_only=True) as connection:
        connection.execute("BEGIN TRANSACTION")
        output.write("\\set ON_ERROR_STOP on\nBEGIN;\n")
        write_state_schema(connection, output)
        output.write("COMMIT;\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Offline copy of state.duckdb")
    export(parser.parse_args().source, sys.stdout)


if __name__ == "__main__":
    main()
