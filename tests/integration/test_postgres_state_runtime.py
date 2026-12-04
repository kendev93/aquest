"""Run against a disposable empty PostgreSQL database selected by the test DSN."""

from __future__ import annotations

import os
from datetime import date

import pandas as pd
import psycopg
import pytest
from fastapi.testclient import TestClient
from test_pool_tracking_replay import bars, candidate

from aquest.market_data.models import StockRef
from aquest.market_data.pool_simulation_schema import ARCHIVE_DDL, SIMULATION_DDL
from aquest.market_data.staging import CsvStageWriter, StageTarget
from aquest.market_data.store import DuckDbMarketDataStore
from aquest.strategy_discovery.duckdb_job_store import DuckDbStrategyJobStore
from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
from aquest.strategy_pool.store import DuckDbStrategyPoolStore
from aquest.strategy_pool.tracking_runner import PoolTrackingRunner
from aquest.strategy_pool.tracking_store import PoolTrackingStore
from aquest.web.app import create_app
from scripts.export_postgres_market import MARKET_CONSTRAINTS, MARKET_TABLES, OPERATION_TABLES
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
        market_tables = {**MARKET_TABLES, **HISTORY_TABLES, **OPERATION_TABLES}
        market_constraints = {**MARKET_CONSTRAINTS, **HISTORY_CONSTRAINTS}
        for table, definitions in market_tables.items():
            columns = ", ".join(definition.split()[0] for definition in definitions)
            constraints = (*definitions, *market_constraints.get(table, ()))
            cursor.execute(f"CREATE TABLE public.{table} ({', '.join(constraints)})")
            with cursor.copy(f"COPY public.{table} ({columns}) FROM STDIN") as copy:
                for row in market.execute(f"SELECT {columns} FROM {table}").fetchall():
                    copy.write_row(row)
        schema_dir = Path(__file__).resolve().parents[2] / "aquest/strategy_discovery/sql"
        for name in ("postgres_state_compat.sql", "postgres_queue.sql"):
            cursor.execute((schema_dir / name).read_text(encoding="utf-8"))

        indicator_schema = schema_dir.parents[1] / "market_data/postgres_indicator_schema.sql"
        cursor.execute(indicator_schema.read_text(encoding="utf-8"))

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
        jobs.create(
            "cancelled-pool",
            operation="market_strategy_pool",
            payload={"mode": "full"},
            description="取消重选演练",
        )
        assert jobs.claim_next("rehearsal-worker") == "cancelled-pool"
        assert jobs.request_cancel("cancelled-pool")
        changes = {"new_symbols": 0, "retained_symbols": 15}
        jobs.cancel_from_worker("cancelled-pool", "rehearsal-worker", {"strategy_changes": changes})
        history = client.get("/api/v1/strategy-pool/jobs").json()["data"]["items"]
        cancelled = next(row for row in history if row["job_id"] == "cancelled-pool")
        assert cancelled["status"] == "cancelled"
        assert cancelled["strategy_changes"] == changes

    # The PostgreSQL-only database paths must also work with no local market file.
    monkeypatch.setenv("AQUEST_POSTGRES_MARKET_ENABLED", "1")
    unused = tmp_path / "postgres-only.duckdb"
    full_store = DuckDbMarketDataStore(unused)
    try:
        pool = DuckDbStrategyPoolStore(full_store)
        first = {"market": "SH", "code": "600001"}
        second = {"market": "SZ", "code": "000001"}
        with pytest.raises(ValueError, match="错误状态"):
            pool.persist_worker_entries(
                [first, {**second, "error": "失败", "status": "invalid"}],
                source_job_id="batch-rollback",
            )
        assert pool.get("SH", "600001") is None
        assert full_store.status().bar_count == 3
        sessions = [date(2026, 9, day) for day in (1, 2, 3)]
        assert full_store.read_trading_dates() == sessions
        assert full_store.read_completed_trading_dates() == sessions
        stock = StockRef(market="SH", code="600000", path=tmp_path)
        assert full_store.read_many_bars([stock])["close"].tolist() == [10, 12, 15]

        stage = tmp_path / "sync.csv"
        target = StageTarget(
            "tencent",
            "SH",
            "600000",
            "stock",
            "main",
            "测试标的",
            (),
            None,
            None,
            3,
            (),
        )
        with CsvStageWriter(str(stage)) as writer:
            assert writer.write_target(target, bars(4).tail(1)) == 1
        assert full_store.merge_online_stages([stage]).merged_rows == 1
        assert full_store.read_bars("SH", "600000")["close"].tolist() == [10, 12, 15, 14]
        full_store.set_meta("last_online_provider", "tencent")
        assert full_store.get_meta("last_online_provider") == "tencent"

        revision = full_store.data_revision("SH", "600000")
        assert revision
        cache = {
            "market": "SH",
            "code": "600000",
            "timeframe": "day",
            "price_basis": "raw",
            "formula_id": "probe",
            "formula_version": "1",
            "data_fingerprint": revision,
        }
        full_store.write_indicator_cache(
            **cache,
            data_start=date(2026, 9, 1),
            data_end=date(2026, 9, 4),
            data_length=4,
            values_blob=b"values",
            signals_blob=b"signals",
        )
        assert full_store.read_indicator_cache(**cache)[0]["values_blob"] == b"values"
        from aquest.formulas.custom import parse_formula
        from aquest.indicators.cache import IndicatorCache

        frame = pd.concat([bars(4)] * 30, ignore_index=True)
        frame["date"] = pd.date_range("2026-01-01", periods=len(frame))
        formula = parse_formula("RANK:MA(C,2);")
        persisted = IndicatorCache(full_store).get_or_compute_custom(
            frame, formula, {}, market="SH", code="600002"
        )
        readonly = DuckDbMarketDataStore(unused, read_only=True)
        try:
            reader = IndicatorCache(readonly, persist_writes=False)
            hit = reader.get_or_compute_custom(frame, formula, {}, market="SH", code="600002")
            assert reader.metrics()["persistent_hits"] == 1
            assert hit["custom"].values["RANK"][-1] == persisted["custom"].values["RANK"][-1]
        finally:
            readonly.close_postgres_state()

        assert full_store.read_screen_preset("pg-only")["name"] == "新方案"
        full_result = run_tracking(full_store)
        assert full_result["completed_symbols"] > 0
        assert full_result["results_by_objective"] == next_duckdb["results_by_objective"]
        assert not unused.exists()
        assert not unused.with_name("postgres-only-indicator-cache.sqlite").exists()
    finally:
        full_store.close_postgres_state()
