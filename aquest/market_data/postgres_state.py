"""PostgreSQL 会话、连接池与测试 schema 隔离。"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Buffer, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from io import Writer
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import quote

import numpy as np
import pandas as pd
from psycopg import ClientCursor, Connection, Error
from psycopg import sql as pg_sql
from psycopg.pq import TransactionStatus
from psycopg_pool import ConnectionPool, PoolTimeout

from .postgres_schema import ensure_schema, validate_schema_name

#: 测试专用：设置后显式数据库路径会映射到带该前缀的独立 schema，避免用例互相干扰。
TEST_SCHEMA_PREFIX_ENV = "AQUEST_TEST_SCHEMA_PREFIX"
_SCHEMA_PREFIX_SAFE = re.compile(r"[^a-z0-9_]")

_JSON_PATH = re.compile(r"(json_extract(?:_string)?)\(([^,]+),\s*'\$\.([^']+)'\)")
_TRY_CAST = re.compile(
    r"TRY_CAST\(\s*(aquest_json_text\([^)]*\))\s+AS\s+(DATE|DOUBLE|BIGINT|INTEGER|BOOLEAN)\s*\)",
    re.IGNORECASE,
)
_TRY_JSON = re.compile(r"TRY_CAST\((\w+) AS JSON\)", re.IGNORECASE)


def resolve_postgres_dsn() -> str:
    """解析 PostgreSQL 连接串。

    优先读取 ``AQUEST_POSTGRES_STATE_DSN``；未配置时退回容器挂载的口令文件
    ``AQUEST_POSTGRES_PASSWORD_FILE``。

    Returns:
        可直接交给 psycopg 的连接串。

    Raises:
        MarketDataStoreError: 两类配置都不存在时抛出。
    """

    from .store_base import MarketDataStoreError

    dsn = os.getenv("AQUEST_POSTGRES_STATE_DSN")
    if dsn:
        return dsn
    password_file = os.getenv("AQUEST_POSTGRES_PASSWORD_FILE")
    if password_file:
        password = quote(Path(password_file).read_text(encoding="utf-8").strip(), safe="")
        return f"postgresql://aquest:{password}@postgres:5432/aquest"
    raise MarketDataStoreError(
        "缺少 PostgreSQL 连接配置：请设置 AQUEST_POSTGRES_STATE_DSN "
        "或 AQUEST_POSTGRES_PASSWORD_FILE"
    )


def schema_for_database(database_path: Path) -> str:
    """决定某个逻辑数据库路径对应的 PostgreSQL schema。

    生产环境固定使用 ``public``；测试会话通过 ``AQUEST_TEST_SCHEMA_PREFIX`` 给每个
    临时数据库路径分配独立 schema，复现原多文件数据库的隔离语义。

    Args:
        database_path: 存储实例的逻辑数据库标识路径。

    Returns:
        合法的小写 schema 名称。
    """

    prefix = _SCHEMA_PREFIX_SAFE.sub("_", (os.getenv(TEST_SCHEMA_PREFIX_ENV) or "").lower())
    if not prefix:
        return "public"
    resolved = str(database_path.expanduser().resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    return validate_schema_name(f"{prefix}{digest}")


def _postgres_sql(sql: str, parameterized: bool) -> str:
    """Translate the finite set of legacy SQL dialect expressions used by repositories."""

    sql = _TRY_JSON.sub(r"\1", sql)

    def json_path(match: re.Match[str]) -> str:
        function = "aquest_json_text" if match[1].endswith("_string") else "aquest_json_value"
        return f"{function}({match[2]}, '{{{match[3].replace('.', ',')}}}')"

    sql = _JSON_PATH.sub(json_path, sql)
    sql = _TRY_CAST.sub(lambda match: f"aquest_try_{match[2].lower()}({match[1]})", sql)
    sql = re.sub(r"\bisodow\((\w+)\)", r"EXTRACT(ISODOW FROM \1)", sql, flags=re.IGNORECASE)
    sql = sql.replace("snapshot BLOB", "snapshot BYTEA")
    if parameterized:
        sql = sql.replace("%", "%%").replace("?", "%s")
    return sql


class PostgresCursor(ClientCursor[Any]):
    """在客户端游标上补齐 pandas 结果转换与描述信息。"""

    def df(self) -> pd.DataFrame:
        assert self.description is not None
        return pd.DataFrame.from_records(
            self.fetchall(), columns=[column.name for column in self.description]
        )


def _frame_type(series: pd.Series) -> str:
    dtype = series.dtype
    if pd.api.types.is_bool_dtype(dtype):
        return "boolean"
    if pd.api.types.is_integer_dtype(dtype):
        return "bigint"
    if pd.api.types.is_float_dtype(dtype):
        return "double precision"
    if pd.api.types.is_datetime64_any_dtype(dtype):
        return "timestamp"
    first = next(iter(series.dropna()), None)
    if isinstance(first, datetime):
        return "timestamp"
    if isinstance(first, date):
        return "date"
    if isinstance(first, bytes):
        return "bytea"
    # Frames with all null date values need the declared SQL type for INSERT SELECT.
    if str(series.name) in {"trade_date", "ex_date", "data_start", "data_end"}:
        return "date"
    return "text"


def _frame_value(value: Any) -> object:
    if pd.isna(value):
        return None
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    if isinstance(value, np.generic):
        return value.item()
    return value


class PostgresStateSession:
    """仓储层使用的 execute/fetch 会话接口。"""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection
        self._registered = False

    def execute(self, sql: str, parameters: Sequence[object] | None = None) -> PostgresCursor:
        cursor = PostgresCursor(self._connection)
        cursor.execute(_postgres_sql(sql, parameters is not None), parameters)
        return cursor

    def executemany(self, sql: str, parameters: Sequence[Sequence[object]]) -> None:
        with ClientCursor(self._connection) as cursor:
            cursor.executemany(_postgres_sql(sql, True), parameters)

    def register(self, name: str, frame: pd.DataFrame) -> None:
        """把 DataFrame 通过临时表放进当前会话。

        先在同一个临时表上建列并 COPY 数据，替代旧驱动的连接级 register。
        """

        fields = pg_sql.SQL(", ").join(
            pg_sql.SQL("{} {}").format(
                pg_sql.Identifier(str(column)), pg_sql.SQL(_frame_type(frame[column]))
            )
            for column in frame.columns
        )
        table = pg_sql.Identifier(name)
        self._registered = True
        with self._connection.cursor() as cursor:
            cursor.execute(pg_sql.SQL("DROP TABLE IF EXISTS pg_temp.{}").format(table))
            cursor.execute(pg_sql.SQL("CREATE TEMP TABLE {} ({})").format(table, fields))
            with cursor.copy(pg_sql.SQL("COPY {} FROM STDIN").format(table)) as copy:
                for row in frame.itertuples(index=False, name=None):
                    copy.write_row(tuple(_frame_value(value) for value in row))

    def unregister(self, name: str) -> None:
        if self._connection.info.transaction_status != TransactionStatus.INERROR:
            self._connection.execute(
                pg_sql.SQL("DROP TABLE IF EXISTS pg_temp.{}").format(pg_sql.Identifier(name))
            )

    def copy_query_csv(
        self, query: str, parameters: Sequence[object], destination: Writer[Buffer]
    ) -> None:
        """Stream the repository's parameterized SELECT in a stable CSV format."""
        statement = f"COPY ({_postgres_sql(query, True)}) TO STDOUT (FORMAT CSV, ENCODING 'UTF8')"
        with self._connection.transaction(), ClientCursor(self._connection) as cursor:
            cursor.execute("SET LOCAL DateStyle TO 'ISO, YMD'")
            cursor.execute("SET LOCAL extra_float_digits TO 3")
            with cursor.copy(statement, parameters) as copy:
                for row in copy:
                    destination.write(row)

    def copy_csv(self, table: str, path: Path) -> None:
        with self._connection.cursor() as cursor, path.open("rb") as source:
            with cursor.copy(
                pg_sql.SQL("COPY {} FROM STDIN WITH (FORMAT csv)").format(pg_sql.Identifier(table))
            ) as copy:
                while block := source.read(1024 * 1024):
                    copy.write(block)

    def cleanup(self) -> None:
        if self._registered and self._connection.info.transaction_status == TransactionStatus.IDLE:
            self._connection.execute("DISCARD TEMP")


class PostgresStateStore:
    """按 schema 隔离的 PostgreSQL 连接池。"""

    def __init__(self, dsn: str, *, schema: str = "public", read_only: bool = False) -> None:
        self._schema = validate_schema_name(schema)
        self._read_only = read_only
        self._ready = False
        self._ready_lock = RLock()
        self._pool = ConnectionPool(
            dsn,
            kwargs={
                "autocommit": True,
                "options": f"-c search_path={self._schema}",
            },
            min_size=0,
            max_size=8,
            timeout=5,
            open=True,
            name=f"aquest-{self._schema}",
        )

    def _ensure_ready(self) -> None:
        """首次取连接前创建或校验目标 schema 的表结构。"""

        with self._ready_lock:
            if self._ready:
                return
            if self._read_only:
                with self._pool.connection() as connection:
                    row = connection.execute(
                        "SELECT to_regclass(%s) IS NOT NULL",
                        [f'"{self._schema}".daily_bars'],
                    ).fetchone()
                    if not row or not row[0]:
                        raise FileNotFoundError("行情数据库不存在: PostgreSQL schema 尚未初始化")
            else:
                with self._pool.connection() as connection, connection.transaction():
                    ensure_schema(connection, self._schema)
            self._ready = True

    @contextmanager
    def session(self, *, write: bool) -> Iterator[PostgresStateSession]:
        from .store_base import MarketDataStoreError

        try:
            self._ensure_ready()
            with self._pool.connection() as connection:
                session = PostgresStateSession(connection)
                try:
                    if write:
                        if self._read_only:
                            raise MarketDataStoreError("只读进程不能写入 PostgreSQL 状态库")
                        with connection.transaction():
                            yield session
                    else:
                        yield session
                finally:
                    session.cleanup()
        except (Error, PoolTimeout) as exc:
            raise MarketDataStoreError("PostgreSQL 状态库操作失败") from exc

    def close(self) -> None:
        self._pool.close()
