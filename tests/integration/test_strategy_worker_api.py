from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from aquest.market_data.store import MarketDataStore
from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.web.app import create_app
from aquest.web.routers import strategy_worker

TOKEN = "unit-test-worker-token"


def _app(tmp_path, **kwargs):
    return create_app(
        market_data_store=MarketDataStore(tmp_path / "market-db"),
        strategy_worker_token=TOKEN,
        auto_sync_enabled=False,
        **kwargs,
    )


def _headers(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_worker_api_authenticates_and_claims_jobs_atomically(tmp_path) -> None:
    app = _app(tmp_path)
    job_id = app.state.strategy_job_backend.submit(
        "discovery",
        {"request": {"max_trials": 3}},
        description="策略实验室",
        worker_count=2,
    )

    with TestClient(app) as client:
        assert (
            client.post(
                "/internal/strategy-worker/jobs/claim", json={"worker_id": "worker-a"}
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/internal/strategy-worker/jobs/claim",
                headers=_headers("wrong-token"),
                json={"worker_id": "worker-a"},
            ).status_code
            == 401
        )

        response = client.post(
            "/internal/strategy-worker/jobs/claim",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )
        empty = client.post(
            "/internal/strategy-worker/jobs/claim",
            headers=_headers(),
            json={"worker_id": "worker-b"},
        )

    assert response.status_code == 200
    assert response.json()["job"]["job_id"] == job_id
    assert response.json()["job"]["request"]["payload"] == {"request": {"max_trials": 3}}
    assert response.json()["job"]["state"]["worker_count"] == 2
    assert empty.status_code == 200
    assert empty.json() == {"job": None}


def test_worker_api_progress_heartbeat_cancel_and_completion_persist_history(tmp_path) -> None:
    app = _app(tmp_path)
    job_id = app.state.strategy_job_backend.submit(
        "discovery",
        {"request": {"base_config": {}, "splits": {}, "max_trials": 1}},
        description="策略实验室",
    )

    with TestClient(app) as client:
        claimed = client.post(
            "/internal/strategy-worker/jobs/claim",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )
        assert claimed.json()["job"]["job_id"] == job_id
        wrong_worker = client.post(
            f"/internal/strategy-worker/jobs/{job_id}/progress",
            headers=_headers(),
            json={"worker_id": "worker-b", "progress": 0.5},
        )
        progress = client.post(
            f"/internal/strategy-worker/jobs/{job_id}/progress",
            headers=_headers(),
            json={
                "worker_id": "worker-a",
                "phase": "searching",
                "progress": 0.5,
                "total_candidates": 2,
                "total_scanned": 1,
                "metadata": {"stage": "coarse"},
            },
        )
        heartbeat = client.post(
            f"/internal/strategy-worker/jobs/{job_id}/heartbeat",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )
        completed = client.post(
            f"/internal/strategy-worker/jobs/{job_id}/complete",
            headers=_headers(),
            json={
                "worker_id": "worker-a",
                "result": {
                    "request": {"base_config": {}, "splits": {}, "max_trials": 1},
                    "results_by_sharpe": [],
                    "results_by_return": [],
                    "search_metadata": {"evaluated_trials": 1},
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "finished_at": "2026-01-01T00:00:01+00:00",
                    "duration_seconds": 1.0,
                },
            },
        )
        state = client.get(f"/api/v1/strategy-discovery/{job_id}")
        history = client.get("/api/v1/strategy-discovery/history")

    assert wrong_worker.status_code == 409
    assert progress.status_code == 200
    assert progress.json()["data"]["state"]["metadata"]["stage"] == "coarse"
    assert heartbeat.status_code == 200
    assert heartbeat.json()["data"]["cancel_requested"] is False
    assert completed.status_code == 200
    assert state.json()["data"]["status"] == "completed"
    assert history.status_code == 200
    assert history.json()["data"][0]["history_id"] == job_id


def test_worker_api_cancellation_is_returned_by_heartbeat(tmp_path) -> None:
    app = _app(tmp_path)
    job_id = app.state.strategy_job_backend.submit(
        "discovery", {"request": {}}, description="策略实验室"
    )

    with TestClient(app) as client:
        client.post(
            "/internal/strategy-worker/jobs/claim",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )
        client.post(f"/api/v1/strategy-discovery/{job_id}/cancel")
        heartbeat = client.post(
            f"/internal/strategy-worker/jobs/{job_id}/heartbeat",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )
        cancelled = client.post(
            f"/internal/strategy-worker/jobs/{job_id}/cancelled",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )

    assert heartbeat.status_code == 200
    assert heartbeat.json()["data"]["cancel_requested"] is True
    assert cancelled.json()["data"]["state"]["status"] == "cancelled"
    assert app.state.strategy_job_backend.get(job_id)["status"] == "cancelled"


def test_cancelled_pool_task_history_preserves_confirmed_changes(tmp_path) -> None:
    app = _app(tmp_path)
    job_id = app.state.strategy_job_backend.submit(
        "market_strategy_pool", {"mode": "full"}, description="全市场重选"
    )
    changes = {
        "new_symbols": 0,
        "retained_symbols": 15,
        "annual_return": {"improved_symbols": 5},
        "sharpe": {"improved_symbols": 5},
    }
    with TestClient(app) as client:
        root = "/internal/strategy-worker/jobs"
        identity = {"worker_id": "worker-a"}
        assert client.post(f"{root}/claim", headers=_headers(), json=identity).status_code == 200
        assert (
            client.post(
                f"{root}/{job_id}/progress",
                headers=_headers(),
                json={**identity, "metadata": {"completed_symbols": 25}},
            ).status_code
            == 200
        )
        assert client.post(f"/api/v1/strategy-pool/jobs/{job_id}/cancel").status_code == 200
        assert (
            client.post(
                f"{root}/{job_id}/cancelled",
                headers=_headers(),
                json={
                    **identity,
                    "metadata": {"strategy_changes": changes, "unpersisted_entries": 2},
                },
            ).status_code
            == 200
        )
        rows = client.get("/api/v1/strategy-pool/jobs").json()["data"]["items"]

    (row,) = rows
    assert row["status"] == "cancelled"
    assert row["completed_symbols"] == 25
    assert row["strategy_changes"] == changes
    assert row["unpersisted_entries"] == 2


def test_worker_api_still_requires_a_worker_token(tmp_path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            "/internal/strategy-worker/jobs/claim",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )

    assert response.status_code == 200
    assert response.json() == {"job": None}


def test_worker_api_is_unavailable_when_no_token_is_configured(tmp_path) -> None:
    app = create_app(
        market_data_store=MarketDataStore(tmp_path / "market-db"),
        auto_sync_enabled=False,
    )
    with TestClient(app) as client:
        response = client.post(
            "/internal/strategy-worker/jobs/claim",
            json={"worker_id": "worker-a"},
        )

    assert response.status_code == 503


def test_pool_reset_requires_a_claimed_explicit_rebuild(tmp_path) -> None:
    app = _app(tmp_path)
    pool = app.state.strategy_pool_store
    pool.set_manual_override("SH", "600000", "annual_return", {"candidate_id": "old"})
    backend = app.state.strategy_job_backend
    with TestClient(app) as client:
        for rebuild in (False, True):
            job_id = backend.submit(
                "market_strategy_pool",
                {"mode": "full", "rebuild": rebuild},
                description="reset-test",
            )
            client.post(
                "/internal/strategy-worker/jobs/claim",
                headers=_headers(),
                json={"worker_id": "worker-a"},
            )
            response = client.post(
                f"/internal/strategy-worker/jobs/{job_id}/pool-entry",
                headers=_headers(),
                json={"worker_id": "worker-a", "entry": {"reset": True}},
            )
            assert response.status_code == (200 if rebuild else 409)
            assert bool(pool.list_entries()) is not rebuild
            backend.cancel(job_id)


def test_pool_research_snapshot_requires_owner_and_returns_saved_data(tmp_path) -> None:
    app = _app(tmp_path)
    pool = app.state.strategy_pool_store
    pool.set_manual_override("SH", "600000", "annual_return", {"candidate_id": "old"})
    pool.save_research_settings(boards=["main"], exclude_st=True)
    job_id = app.state.strategy_job_backend.submit(
        "market_strategy_pool", {"mode": "full"}, description="snapshot-test"
    )
    with TestClient(app) as client:
        client.post(
            "/internal/strategy-worker/jobs/claim",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )
        url = f"/internal/strategy-worker/jobs/{job_id}/pool-research-snapshot"
        denied = client.post(url, headers=_headers(), json={"worker_id": "worker-b"})
        response = client.post(url, headers=_headers(), json={"worker_id": "worker-a"})
    assert denied.status_code == 409
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["settings"]["exclude_st"] is True
    assert data["entries"][0]["code"] == "600000"
    assert data["prior"][0][1] == "600000"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"mode": "full", "rebuild": True}, []),
        ({"mode": "single", "market": "SH", "code": "600001"}, ["600001"]),
    ],
)
def test_pool_research_snapshot_skips_unneeded_entries(tmp_path, payload, expected) -> None:
    app = _app(tmp_path)
    pool = app.state.strategy_pool_store
    for code in ("600000", "600001"):
        pool.set_manual_override("SH", code, "annual_return", {"candidate_id": code})
    pool.save_research_settings(boards=["main"], exclude_st=True)
    job_id = app.state.strategy_job_backend.submit(
        "market_strategy_pool", payload, description="scoped-snapshot"
    )

    with TestClient(app) as client:
        client.post(
            "/internal/strategy-worker/jobs/claim",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )
        response = client.post(
            f"/internal/strategy-worker/jobs/{job_id}/pool-research-snapshot",
            headers=_headers(),
            json={"worker_id": "worker-a"},
        )

    assert response.status_code == 200
    snapshot = response.json()["data"]
    assert snapshot["settings"]["exclude_st"] is True
    assert [row["code"] for row in snapshot["entries"]] == expected
    assert [row[1] for row in snapshot["prior"]] == expected
    assert snapshot["summaries"] == []


def test_research_followup_skips_signal_refresh_after_the_execution_window(
    tmp_path, monkeypatch
) -> None:
    """研究在盘中完成时不再自动刷新信号：上一交易日的执行窗口（次日 09:15）已过。"""

    store = MarketDataStore(tmp_path / "market-db")
    jobs = PostgresStrategyJobStore(store)
    jobs.create(
        "research-1",
        operation="market_strategy_pool",
        payload={"mode": "full"},
        description="研究",
    )
    StrategyPoolStore(store).upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate={
            "candidate_id": "a",
            "buy_rule": {"signals": []},
            "sell_rule": {"signals": []},
            "config": {},
        },
        sharpe_candidate=None,
        data_fingerprint="x",
        config_fingerprint="y",
        source_job_id="research-1",
    )
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-11-30", "2026-12-01"]),
                "open": [10.0, 10.0],
                "high": [10.0, 10.0],
                "low": [10.0, 10.0],
                "close": [10.0, 10.0],
                "volume": [1_000.0, 1_000.0],
                "amount": [10_000.0, 10_000.0],
                "bar_status": ["completed", "completed"],
            }
        ),
    )
    store.save_market_trading_calendar(
        [date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)],
        source="eastmoney_sse_composite",
        coverage_start=date(2026, 11, 1),
        coverage_end=date(2026, 12, 2),
    )

    class Backend:
        def __init__(self) -> None:
            self.submitted: list[dict[str, object]] = []

        def submit(self, *args: object, **kwargs: object) -> str:
            self.submitted.append({"args": args, "kwargs": kwargs})
            return "signal-job"

    backend = Backend()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                strategy_job_store=jobs,
                market_data_store=store,
                strategy_job_backend=backend,
            )
        )
    )
    monkeypatch.setattr(
        strategy_worker,
        "shanghai_now",
        lambda: datetime(2026, 12, 2, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    assert strategy_worker._queue_research_signal_refresh(request, "research-1") is None
    assert backend.submitted == []

    monkeypatch.setattr(
        strategy_worker,
        "shanghai_now",
        lambda: datetime(2026, 12, 2, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    assert strategy_worker._queue_research_signal_refresh(request, "research-1") == "signal-job"
    submitted_arguments = backend.submitted[0]["args"]
    assert isinstance(submitted_arguments, tuple)
    submitted_payload = submitted_arguments[1]
    assert isinstance(submitted_payload, dict)
    assert submitted_payload["as_of_date"] == "2026-12-01"
