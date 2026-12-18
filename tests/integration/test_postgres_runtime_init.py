"""Regression coverage for recovering after initdb has created only the cluster."""

import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from scripts.init_postgres_runtime import initialize_postgres_runtime


def test_runtime_can_create_missing_database_and_reopen_it(
    postgres_test_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = f"desktop_init_{uuid.uuid4().hex}"
    dsn = make_conninfo(postgres_test_database, dbname=database)
    monkeypatch.setenv("AQUEST_POSTGRES_STATE_DSN", dsn)
    try:
        initialize_postgres_runtime(create_database=True)
        with psycopg.connect(dsn) as connection:
            connection.execute("CREATE TABLE desktop_init_sentinel (value integer)")
            connection.execute("INSERT INTO desktop_init_sentinel VALUES (42)")

        initialize_postgres_runtime(create_database=True)
        with psycopg.connect(dsn) as connection:
            row = connection.execute("SELECT value FROM desktop_init_sentinel").fetchone()
        assert row == (42,)
    finally:
        with psycopg.connect(postgres_test_database, autocommit=True) as connection:
            connection.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database))
            )
