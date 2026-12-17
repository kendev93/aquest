"""Create the application schema on a clean PostgreSQL database."""

from __future__ import annotations

import io
import os
from pathlib import Path
from urllib.parse import quote

import psycopg

if __package__:
    from .export_postgres_market import (
        MARKET_TABLES,
        OPERATION_TABLES,
        write_market_schema,
    )
    from .export_postgres_tracking import TABLES, write_state_schema
    from .postgres_history_schema import HISTORY_TABLES
else:
    from export_postgres_market import (
        MARKET_TABLES,
        OPERATION_TABLES,
        write_market_schema,
    )
    from export_postgres_tracking import TABLES, write_state_schema
    from postgres_history_schema import HISTORY_TABLES


def initialize_postgres_runtime() -> None:
    """在已连接的 PostgreSQL 上创建或校验运行时表结构。

    已存在完整表集合时直接返回；检测到旧 DuckDB 文件或部分迁移时拒绝继续，
    避免把半初始化状态当成正常启动。桌面启动器、``aquest init-db`` 和容器
    启动命令都复用本函数。
    """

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


def main() -> None:
    """脚本入口：直接执行 ``python scripts/init_postgres_runtime.py`` 时使用。"""

    initialize_postgres_runtime()


if __name__ == "__main__":
    main()
