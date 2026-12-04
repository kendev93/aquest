"""Keep DuckDB available to legacy tools without requiring it in the app image."""

from __future__ import annotations

from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import duckdb as duckdb
else:
    try:
        import duckdb as duckdb
    except ModuleNotFoundError as exc:
        if exc.name != "duckdb":
            raise

        class LegacyDatabaseUnavailable(RuntimeError):
            pass

        class LegacyConnection:
            pass

        duckdb = ModuleType("duckdb")
        duckdb.Error = LegacyDatabaseUnavailable
        duckdb.CatalogException = LegacyDatabaseUnavailable
        duckdb.DuckDBPyConnection = LegacyConnection

        def connect(*args: object, **kwargs: object) -> LegacyConnection:
            raise LegacyDatabaseUnavailable("旧 DuckDB 数据库只能通过独立迁移镜像访问")

        duckdb.connect = connect
