"""在 PostgreSQL 上创建或校验运行期表结构。"""

from __future__ import annotations

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from aquest.market_data.postgres_schema import ensure_schema
from aquest.market_data.postgres_state import resolve_postgres_dsn


def initialize_postgres_runtime(*, create_database: bool = False) -> None:
    """创建或校验全部运行期表、索引与函数。

    桌面启动器、``aquest init-db`` 和容器启动命令都复用本函数；重复执行幂等。
    """

    dsn = resolve_postgres_dsn()
    if create_database:
        database = conninfo_to_dict(dsn).get("dbname")
        if not isinstance(database, str) or not database:
            raise ValueError("初始化 PostgreSQL 前必须指定数据库名")
        maintenance_dsn = make_conninfo(dsn, dbname="postgres")
        with psycopg.connect(maintenance_dsn, autocommit=True) as maintenance:
            row = maintenance.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (database,)
            ).fetchone()
            if row is None:
                maintenance.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))

    with psycopg.connect(dsn) as connection, connection.transaction():
        ensure_schema(connection, "public")


def main() -> None:
    """脚本入口：直接执行 ``python scripts/init_postgres_runtime.py`` 时使用。"""

    initialize_postgres_runtime()


if __name__ == "__main__":
    main()
