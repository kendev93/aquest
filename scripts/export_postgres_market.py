"""Export an offline market.duckdb copy for a PostgreSQL 19 migration rehearsal."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TextIO

import duckdb

if __package__:
    from .export_postgres_tracking import copy_tables
else:
    from export_postgres_tracking import copy_tables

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


def export_market(source: Path, output: TextIO) -> None:
    with duckdb.connect(str(source), read_only=True) as connection:
        connection.execute("BEGIN TRANSACTION")
        output.write("\\set ON_ERROR_STOP on\nBEGIN;\n")
        copy_tables(connection, output, MARKET_TABLES, MARKET_CONSTRAINTS)
        output.write("COMMIT;\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Offline copy of market.duckdb")
    export_market(parser.parse_args().source, sys.stdout)


if __name__ == "__main__":
    main()
