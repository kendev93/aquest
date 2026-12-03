"""Run against a disposable empty PostgreSQL database selected by the test DSN."""

from __future__ import annotations

import os

import psycopg
import pytest
from fastapi.testclient import TestClient
from test_pool_tracking_replay import bars, candidate

from aquest.market_data.pool_simulation_schema import ARCHIVE_DDL, SIMULATION_DDL
from aquest.market_data.store import DuckDbMarketDataStore
from aquest.strategy_discovery.duckdb_job_store import DuckDbStrategyJobStore
from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
from aquest.strategy_pool.store import DuckDbStrategyPoolStore
from aquest.strategy_pool.tracking_runner import PoolTrackingRunner
from aquest.strategy_pool.tracking_store import PoolTrackingStore
from aquest.web.app import create_app
from scripts.export_postgres_tracking import TABLES
from scripts.postgres_history_schema import HISTORY_CONSTRAINTS, HISTORY_TABLES


@pytest.mark.skipif(
    not os.getenv("AQUEST_TEST_POSTGRES_STATE_DSN"),
    reason="requires an empty disposable PostgreSQL database",
)
def test_postgres_state_tracking_matches_duckdb(tmp_path, monkeypatch) -> None:
    dsn = os.environ["AQUEST_TEST_POSTGRES_STATE_DSN"]
    monkeypatch.delenv("AQUEST_POSTGRES_STATE_DSN", raising=False)
    monkeypatch.delenv("AQUEST_POSTGRES_HISTORY_ENABLED", raising=False)
    market_path = tmp_path / "market.duckdb"
    old_store = DuckDbMarketDataStore(market_path)
    old_store.replace_local_bars("SH", "600000", "stock", bars(3))
    DuckDbStrategyPoolStore(old_store).upsert_automatic(
        market="SH",
        code="600000",
        name="测试标的",
        annual_candidate=candidate(),
        sharpe_candidate=candidate(),
        data_fingerprint="data",
        config_fingerprint="config",
        source_job_id="initial",
    )
    with old_store.state_write_transaction() as connection:
        connection.execute(ARCHIVE_DDL)
        connection.execute(SIMULATION_DDL)
    old_store.save_screen_preset("old-preset", name="旧方案", payload={"formula": "a"})
    old_store.ensure_state_database()

    # The export bundle includes psql COPY input. Load the same native schema
    # and transfer the fixture rows through the driver's COPY protocol.
    from pathlib import Path

    from scripts.export_postgres_tracking import COMPOSITE_PRIMARY_KEYS

    with (
        old_store.state_read_session() as source,
        old_store.read_session() as market,
        psycopg.connect(dsn) as destination,
        destination.cursor() as cursor,
    ):
        for table, definitions in TABLES.items():
            columns = ", ".join(definition.split()[0] for definition in definitions)
            key = COMPOSITE_PRIMARY_KEYS.get(table)
            constraints = (*definitions, f"PRIMARY KEY ({key})") if key else definitions
            cursor.execute(f"CREATE TABLE public.{table} ({', '.join(constraints)})")
            with cursor.copy(f"COPY public.{table} ({columns}) FROM STDIN") as copy:
                for row in source.execute(f"SELECT {columns} FROM {table}").fetchall():
                    copy.write_row(row)
        for table, definitions in HISTORY_TABLES.items():
            columns = ", ".join(definition.split()[0] for definition in definitions)
            constraints = (*definitions, *HISTORY_CONSTRAINTS.get(table, ()))
            cursor.execute(f"CREATE TABLE public.{table} ({', '.join(constraints)})")
            with cursor.copy(f"COPY public.{table} ({columns}) FROM STDIN") as copy:
                for row in market.execute(f"SELECT {columns} FROM {table}").fetchall():
                    copy.write_row(row)
        schema_dir = Path(__file__).resolve().parents[2] / "aquest/strategy_discovery/sql"
        for name in ("postgres_state_compat.sql", "postgres_queue.sql"):
            cursor.execute((schema_dir / name).read_text(encoding="utf-8"))

    payload = {"mode": "signals", "objective": "annual_return", "as_of_date": "2026-09-03"}

    def run_tracking(store: DuckDbMarketDataStore):
        tracks = PoolTrackingStore(store)

        def save_many(items):
            entries = [
                (row["version_id"], row["signature"], row["snapshot_blob"], row["summary"])
                for row in items
            ]
            return [{"saved": saved} for saved in tracks.save_snapshots(entries)]

        return PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
            payload,
            progress=lambda *args: None,
            abort_check=lambda: False,
            writer=lambda item: save_many([item])[0],
            batch_writer=save_many,
        )

    expected = run_tracking(old_store)
    monkeypatch.setenv("AQUEST_POSTGRES_STATE_DSN", dsn)
    monkeypatch.setenv("AQUEST_POSTGRES_HISTORY_ENABLED", "1")
    new_store = DuckDbMarketDataStore(market_path)
    app = create_app(
        market_data_store=new_store,
        auto_sync_enabled=False,
        pool_tracking_enabled=False,
        pool_research_enabled=False,
    )
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        assert new_store.read_screen_preset("old-preset") == old_store.read_screen_preset(
            "old-preset"
        )
        new_store.save_screen_preset("pg-only", name="新方案", payload={"formula": "b"})
        assert new_store.read_screen_preset("pg-only")["name"] == "新方案"
        assert old_store.read_screen_preset("pg-only") is None
        new_store.save_backtest_history(
            "pg-backtest",
            backtest_type="portfolio",
            request={},
            result={},
            started_at="2026-09-03",
            finished_at="2026-09-03",
        )
        assert new_store.read_backtest_history("pg-backtest")["history_id"] == "pg-backtest"
        assert old_store.read_backtest_history("pg-backtest") is None
        assert new_store.delete_backtest_history("pg-backtest")
        assert new_store.read_backtest_history("pg-backtest") is None
        jobs = DuckDbStrategyJobStore(new_store)
        jobs.create(
            "rehearsal-job",
            operation="market_strategy_pool_tracking",
            payload=payload,
            description="PostgreSQL 跟踪演练",
        )
        assert jobs.claim_next("rehearsal-worker") == "rehearsal-job"
        assert (
            jobs.update_from_worker("rehearsal-job", "rehearsal-worker", progress=0.5)["progress"]
            == 0.5
        )
        actual = run_tracking(new_store)
        assert actual["results_by_objective"] == expected["results_by_objective"]
        assert actual["completed_symbols"] > 0
        tracks = PoolTrackingStore(new_store)
        versions = [row["version_id"] for row in tracks.current_versions()]
        assert set(tracks.snapshot_blobs(versions)) == set(versions)

        # The next round has to load those checkpoints and advance one trading day.
        old_store.replace_local_bars("SH", "600000", "stock", bars(4))
        payload["as_of_date"] = "2026-09-04"
        next_duckdb = run_tracking(old_store)
        next_postgres = run_tracking(new_store)
        assert next_postgres["results_by_objective"] == next_duckdb["results_by_objective"]
        assert next_postgres["completed_symbols"] > 0
        jobs.write_result_from_worker("rehearsal-job", "rehearsal-worker", actual)
        state = client.get("/api/v1/strategy-pool/jobs/rehearsal-job")
        assert state.status_code == 200, state.text
        assert state.json()["data"]["status"] == "completed"
        with new_store.state_read_session() as connection:
            assert connection.execute(
                "SELECT count(*) FROM pool_simulation_signals"
            ).fetchone() == (2,)
