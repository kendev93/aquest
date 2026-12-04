"""Create the application schema on a clean PostgreSQL database."""

from __future__ import annotations

import io
import os
from pathlib import Path
from urllib.parse import quote

import psycopg
from export_postgres_market import (
    MARKET_TABLES,
    OPERATION_TABLES,
    write_market_schema,
)
from export_postgres_tracking import TABLES, write_state_schema
from postgres_history_schema import HISTORY_TABLES


def main() -> None:
    dsn = os.getenv("AQUEST_POSTGRES_STATE_DSN")
    if not dsn:
        secret = Path("/run/aquest-db/password").read_text(encoding="utf-8").strip()
        dsn = f"postgresql://aquest:{quote(secret, safe='')}@postgres:5432/aquest"
    expected = {
        *TABLES,
        *MARKET_TABLES,
        *HISTORY_TABLES,
        *OPERATION_TABLES,
        "indicator_cache",
        "custom_indicator_cache",
    }
    with psycopg.connect(dsn) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(4120360)")
        rows = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        current = {row[0] for row in rows}
        if expected <= current:
            return
        data = Path(os.environ.get("AQUEST_DATA_DIR", "/data/market"))
        if current or any((data / file).exists() for file in ("market.duckdb", "state.duckdb")):
            raise SystemExit("检测到旧数据或部分迁移，请先运行 ./scripts/switch_postgres.sh --full")
        schema = io.StringIO()
        write_state_schema(None, schema)
        write_market_schema(None, schema, include_history=True, include_runtime=True)
        connection.execute(schema.getvalue())


if __name__ == "__main__":
    main()
