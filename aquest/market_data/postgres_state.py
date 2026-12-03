"""PostgreSQL sessions for the state repositories during the storage migration."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from psycopg import ClientCursor, Connection, Error
from psycopg import sql as pg_sql
from psycopg.pq import TransactionStatus
from psycopg_pool import ConnectionPool, PoolTimeout

_JSON_PATH = re.compile(r"(json_extract(?:_string)?)\(([^,]+), '\$\.([^']+)'\)")
_TRY_CAST = re.compile(
    r"TRY_CAST\(\s*(aquest_json_text\([^)]*\))\s+AS\s+(DATE|DOUBLE|BIGINT|INTEGER|BOOLEAN)\s*\)",
    re.IGNORECASE,
)
_TRY_JSON = re.compile(r"TRY_CAST\((\w+) AS JSON\)", re.IGNORECASE)


def _postgres_sql(sql: str, parameterized: bool) -> str:
    """Translate the finite set of DuckDB expressions used by state SQL."""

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
    """The execute/fetch surface consumed by the existing state repositories."""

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
        fields = pg_sql.SQL(", ").join(
            pg_sql.SQL("{} {}").format(
                pg_sql.Identifier(str(column)), pg_sql.SQL(_frame_type(frame[column]))
            )
            for column in frame.columns
        )
        table = pg_sql.Identifier(name)
        self._registered = True
        with self._connection.cursor() as cursor:
            cursor.execute(pg_sql.SQL("CREATE TEMP TABLE {} ({})").format(table, fields))
            with cursor.copy(pg_sql.SQL("COPY {} FROM STDIN").format(table)) as copy:
                for row in frame.itertuples(index=False, name=None):
                    copy.write_row(tuple(_frame_value(value) for value in row))

    def unregister(self, name: str) -> None:
        if self._connection.info.transaction_status != TransactionStatus.INERROR:
            self._connection.execute(
                pg_sql.SQL("DROP TABLE IF EXISTS pg_temp.{}").format(pg_sql.Identifier(name))
            )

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
    def __init__(self, dsn: str) -> None:
        self._pool = ConnectionPool(
            dsn,
            kwargs={"autocommit": True},
            min_size=0,
            max_size=8,
            timeout=5,
            open=False,
            name="aquest-state",
        )
        self._pool.open()

    @contextmanager
    def session(self, *, write: bool) -> Iterator[PostgresStateSession]:
        from .store_base import MarketDataStoreError

        try:
            with self._pool.connection() as connection:
                session = PostgresStateSession(connection)
                try:
                    if write:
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
