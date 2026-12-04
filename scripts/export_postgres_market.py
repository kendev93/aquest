"""Export an offline market.duckdb copy for a PostgreSQL 19 migration rehearsal."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TextIO

from aquest.market_data.legacy_duckdb import duckdb

if __package__:
    from .export_postgres_tracking import copy_tables
    from .postgres_history_schema import HISTORY_CONSTRAINTS, HISTORY_TABLES
else:
    from export_postgres_tracking import copy_tables
    from postgres_history_schema import HISTORY_CONSTRAINTS, HISTORY_TABLES

MARKET_TABLES = {
    "instruments": (
        "market text NOT NULL",
        "code text NOT NULL",
        "name text",
        "instrument_type text NOT NULL",
        "board text NOT NULL DEFAULT 'main'",
        "source_path text",
        "first_date date",
        "last_date date",
        "bar_count bigint NOT NULL DEFAULT 0",
        "source_state text NOT NULL DEFAULT 'active'",
        "last_provider text",
        "updated_at timestamp NOT NULL",
    ),
    "daily_bars": (
        "market text NOT NULL",
        "code text NOT NULL",
        "instrument_type text NOT NULL",
        "board text NOT NULL DEFAULT 'main'",
        "trade_date date NOT NULL",
        "open double precision NOT NULL",
        "high double precision NOT NULL",
        "low double precision NOT NULL",
        "close double precision NOT NULL",
        "volume double precision NOT NULL",
        "amount double precision NOT NULL",
        "source text NOT NULL",
        "provider text NOT NULL DEFAULT 'tdx'",
        "price_basis text NOT NULL",
        "bar_status text NOT NULL",
        "imported_at timestamp NOT NULL",
    ),
    "market_trading_calendar": (
        "trade_date date PRIMARY KEY",
        "source text NOT NULL",
        "fetched_at timestamp NOT NULL",
    ),
    "market_trading_calendar_coverage": (
        "source text NOT NULL",
        "coverage_start date NOT NULL",
        "coverage_end date NOT NULL",
        "fetched_at timestamp NOT NULL",
    ),
    "benchmark_daily": (
        "symbol text NOT NULL",
        "trade_date date NOT NULL",
        "close double precision NOT NULL",
        "fetched_at timestamp NOT NULL",
    ),
    "corporate_actions": (
        "market text NOT NULL",
        "code text NOT NULL",
        "ex_date date NOT NULL",
        "share_ratio double precision NOT NULL DEFAULT 0",
        "cash_per_share double precision NOT NULL DEFAULT 0",
        "factor_ratio double precision NOT NULL",
        "prev_close double precision",
        "action_type text NOT NULL",
        "source text NOT NULL",
        "provider text NOT NULL DEFAULT 'eastmoney'",
        "imported_at timestamp NOT NULL",
    ),
}

OPERATION_TABLES = {
    "data_meta": (
        "key text PRIMARY KEY",
        "value text NOT NULL",
        "updated_at timestamp NOT NULL",
    ),
}


MARKET_CONSTRAINTS = {
    "instruments": ("PRIMARY KEY (market, code)",),
    "daily_bars": ("UNIQUE (market, code, trade_date, price_basis)",),
    "market_trading_calendar_coverage": (
        "PRIMARY KEY (source, coverage_start, coverage_end)",
        "CHECK (coverage_start <= coverage_end)",
    ),
    "benchmark_daily": ("PRIMARY KEY (symbol, trade_date)",),
    "corporate_actions": ("PRIMARY KEY (market, code, ex_date)",),
}


def write_market_schema(
    connection: duckdb.DuckDBPyConnection | None,
    output: TextIO,
    *,
    include_history: bool = False,
    include_runtime: bool = False,
) -> None:
    tables = {**MARKET_TABLES, **HISTORY_TABLES} if include_history else MARKET_TABLES
    constraints = (
        {**MARKET_CONSTRAINTS, **HISTORY_CONSTRAINTS} if include_history else (MARKET_CONSTRAINTS)
    )
    if include_runtime:
        tables = {**tables, **OPERATION_TABLES}
    copy_tables(connection, output, tables, constraints)
    if include_runtime:
        schema = (
            Path(__file__).resolve().parents[1] / "aquest/market_data/postgres_indicator_schema.sql"
        )
        output.write(schema.read_text(encoding="utf-8"))
        output.write(
            "CREATE INDEX daily_bars_completed_symbol_date_idx "
            "ON public.daily_bars (market, code, trade_date DESC) "
            "INCLUDE (close) WHERE price_basis = 'raw' AND bar_status = 'completed';\n"
            "CREATE INDEX daily_bars_completed_date_idx ON public.daily_bars (trade_date) "
            "WHERE bar_status = 'completed';\n"
        )


def export_market(
    source: Path, output: TextIO, *, include_history: bool = False, include_runtime: bool = False
) -> None:
    with duckdb.connect(str(source), read_only=True) as connection:
        connection.execute("BEGIN TRANSACTION")
        output.write("\\set ON_ERROR_STOP on\nBEGIN;\n")
        write_market_schema(
            connection, output, include_history=include_history, include_runtime=include_runtime
        )
        output.write("COMMIT;\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Offline copy of market.duckdb")
    parser.add_argument(
        "--include-history", action="store_true", help="Include saved assets and history"
    )
    parser.add_argument("--include-runtime", action="store_true", help="Include operational tables")
    args = parser.parse_args()
    export_market(
        args.source,
        sys.stdout,
        include_history=args.include_history,
        include_runtime=args.include_runtime,
    )


if __name__ == "__main__":
    main()
