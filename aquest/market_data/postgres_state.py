"""PostgreSQL sessions for the state repositories during the storage migration."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from psycopg import ClientCursor, Connection, Error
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


class PostgresStateSession:
    """The execute/fetch surface consumed by the existing state repositories."""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def execute(self, sql: str, parameters: Sequence[object] | None = None) -> ClientCursor[Any]:
        return ClientCursor(self._connection).execute(
            _postgres_sql(sql, parameters is not None), parameters
        )

    def executemany(self, sql: str, parameters: Sequence[Sequence[object]]) -> None:
        with ClientCursor(self._connection) as cursor:
            cursor.executemany(_postgres_sql(sql, True), parameters)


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
                if write:
                    with connection.transaction():
                        yield session
                else:
                    yield session
        except (Error, PoolTimeout) as exc:
            raise MarketDataStoreError("PostgreSQL 状态库操作失败") from exc

    def close(self) -> None:
        self._pool.close()
