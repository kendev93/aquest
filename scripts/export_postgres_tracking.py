"""Stream tracking state and signal archives from offline DuckDB into PostgreSQL."""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path
from typing import TextIO

import duckdb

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


def export(source: Path, output: TextIO) -> None:
    with duckdb.connect(str(source), read_only=True) as connection:
        connection.execute("BEGIN TRANSACTION")
        for table, definitions in TABLES.items():
            columns = ", ".join(definition.split()[0] for definition in definitions)
            connection.execute(f"SELECT {columns} FROM {table} LIMIT 0")

        output.write("\\set ON_ERROR_STOP on\nBEGIN;\n")
        writer = csv.writer(output, quoting=csv.QUOTE_NOTNULL, lineterminator="\r\n")
        for table, definitions in TABLES.items():
            columns = ", ".join(definition.split()[0] for definition in definitions)
            # Intentionally require an empty destination instead of updating existing rows.
            constraints = (
                (*definitions, "PRIMARY KEY (trade_date, objective)")
                if table == "pool_simulation_signals"
                else definitions
            )
            output.write(f"CREATE TABLE public.{table} ({', '.join(constraints)});\n")
            output.write(f"COPY public.{table} ({columns}) FROM STDIN WITH (FORMAT csv);\n")
            connection.execute(f"SELECT {columns} FROM {table}")
            while rows := connection.fetchmany(128):
                for row in rows:
                    writer.writerow(
                        "\\x" + value.hex() if isinstance(value, bytes) else value for value in row
                    )
            output.write("\\.\n")
        output.write(
            "CREATE INDEX strategy_jobs_claim_idx "
            "ON public.strategy_jobs (created_at, job_id) WHERE status = 'queued';\n"
            "CREATE INDEX pool_tracking_current_idx "
            "ON public.pool_tracking_versions (market, code) WHERE is_current;\n"
            "COMMIT;\n"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Offline copy of state.duckdb")
    export(parser.parse_args().source, sys.stdout)


if __name__ == "__main__":
    main()
