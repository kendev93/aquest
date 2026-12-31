from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
from aquest.strategy_pool.store import FOCUS_LIMIT, StrategyPoolStore
from aquest.strategy_pool.tracking_store import PoolTrackingStore, encode_snapshot
from aquest.web.app import create_app
from tests.integration.strategy_pool_api_support import _store

TOKEN = "pool-worker-test-token"


def test_focus_api_round_trip_and_validation(tmp_path) -> None:
    app = create_app(
        market_data_store=_store(tmp_path),
        strategy_worker_token=TOKEN,
        auto_sync_enabled=False,
    )

    with TestClient(app) as client:
        empty = client.get("/api/v1/strategy-pool/focus")
        assert empty.status_code == 200
        assert empty.json()["data"]["items"] == []

        added = client.post(
            "/api/v1/strategy-pool/focus",
            json={"market": "SH", "code": "600000", "name": "浦发银行"},
        )
        expected = [{"market": "SH", "code": "600000", "name": "浦发银行"}]
        assert added.status_code == 200
        assert added.json()["data"]["items"] == expected
        assert (
            client.post(
                "/api/v1/strategy-pool/focus",
                json={"market": "SH", "code": "600000", "name": "浦发银行"},
            ).json()["data"]["items"]
            == expected
        )
        assert client.get("/api/v1/strategy-pool/focus").json()["data"]["items"] == expected

        assert (
            client.post(
                "/api/v1/strategy-pool/focus", json={"market": "SH", "code": "60000"}
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/strategy-pool/focus",
                json={"market": "SH", "code": "600000", "name": "x", "objective": "sharpe"},
            ).status_code
            == 422
        )
        assert client.get("/api/v1/strategy-pool/focus").json()["data"]["items"] == expected

        unchanged = client.delete("/api/v1/strategy-pool/focus/SZ/600000")
        assert unchanged.json()["data"]["items"] == expected
        assert client.delete("/api/v1/strategy-pool/focus/SH/600000").json()["data"]["items"] == []
        assert client.delete("/api/v1/strategy-pool/focus/BJ/600000").status_code == 422


def test_focus_groups_api_preserves_other_memberships(tmp_path) -> None:
    app = create_app(
        market_data_store=_store(tmp_path),
        strategy_worker_token=TOKEN,
        auto_sync_enabled=False,
    )
    with TestClient(app) as client:
        base = "/api/v1/strategy-pool"
        assert (
            client.post(
                f"{base}/focus", json={"market": "SH", "code": "600000", "name": "浦发银行"}
            ).status_code
            == 200
        )
        created = client.post(f"{base}/focus-groups", json={"name": "银行"})
        assert created.status_code == 200
        group_id = created.json()["data"]["groups"][1]["id"]
        assert client.post(f"{base}/focus-groups", json={"name": "银行"}).status_code == 422
        payload = {
            "market": "SH",
            "code": "600000",
            "name": "浦发银行",
            "group_ids": ["default", group_id],
        }
        assert client.put(f"{base}/focus-groups/membership", json=payload).status_code == 200
        assert client.delete(f"{base}/focus/SH/600000").status_code == 200
        groups = client.get(f"{base}/focus-groups").json()["data"]["groups"]
        assert groups[0]["items"] == []
        assert groups[1]["items"][0]["code"] == "600000"
        assert (
            client.put(f"{base}/focus-groups/{group_id}", json={"name": "金融"}).status_code == 200
        )
        assert client.delete(f"{base}/focus-groups/default").status_code == 422
        assert client.delete(f"{base}/focus-groups/{group_id}").status_code == 200


def test_focus_api_rejects_members_beyond_the_limit(tmp_path) -> None:
    app = create_app(
        market_data_store=_store(tmp_path),
        strategy_worker_token=TOKEN,
        auto_sync_enabled=False,
    )
    pool_store = app.state.strategy_pool_store
    for index in range(FOCUS_LIMIT):
        pool_store.add_focus("SH", f"{index:06d}")

    with TestClient(app) as client:
        rejected = client.post(
            "/api/v1/strategy-pool/focus", json={"market": "SH", "code": "999999"}
        )
        assert rejected.status_code == 422
        assert "特别关注最多" in rejected.json()["error"]["message"]
        assert len(client.get("/api/v1/strategy-pool/focus").json()["data"]["items"]) == FOCUS_LIMIT


def test_list_shows_the_daily_replayed_metrics_with_their_end_date(tmp_path) -> None:
    """列表里的绩效与基准用跟踪摘要那份「回放到最新收盘」的口径，并标出截至日。

    研究那一刻冻结的候选指标只作为老快照的兜底；分段指标（验证 / 留出）保持研究口径。
    """

    import json

    store = _store(tmp_path)
    pool = StrategyPoolStore(store)
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate={
            "candidate_id": "candidate-1",
            "buy_rule": {"signals": ["technical.macd"]},
            "sell_rule": {"signals": []},
            "metrics": {
                "full_period": {"total_return": 0.30, "closed_trades": 30},
                "validation": {"closed_trades": 6},
            },
            "replayable": True,
        },
        sharpe_candidate=None,
        data_fingerprint="d",
        config_fingerprint="c",
        source_job_id="job",
        benchmark={"full_period": {"total_return": 0.10}},
    )
    fresh = {
        "as_of_date": "2026-10-27",
        "full_period": {"as_of_date": "2026-10-27", "total_return": 0.62, "closed_trades": 31},
        "benchmark": {
            "caliber_version": "tracking-window-buy-hold-v1",
            "full_period": {"end_date": "2026-10-27", "total_return": 0.45},
        },
    }
    with store.state_write_transaction() as connection:
        connection.execute(
            "UPDATE pool_tracking_versions SET summary_json=? WHERE is_current",
            [json.dumps(fresh)],
        )

    app = create_app(market_data_store=store, auto_sync_enabled=False)
    with TestClient(app) as client:
        row = client.get("/api/v1/strategy-pool/entries").json()["data"]["items"][0]

    assert row["full_period_as_of_date"] == "2026-10-27"
    metrics = row["active_candidate"]["metrics"]
    assert metrics["full_period"]["total_return"] == 0.62
    assert metrics["full_period"]["closed_trades"] == 31
    # 分段指标仍是研究口径，不被覆盖。
    assert metrics["validation"]["closed_trades"] == 6
    assert row["benchmark"]["full_period"]["total_return"] == 0.45


def test_list_falls_back_to_research_metrics_for_old_summaries(tmp_path) -> None:
    """升级前的老快照没有最新口径：列表继续显示研究时的指标，且不标截至日。"""

    import json

    store = _store(tmp_path)
    pool = StrategyPoolStore(store)
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate={
            "candidate_id": "candidate-1",
            "buy_rule": {"signals": ["technical.macd"]},
            "sell_rule": {"signals": []},
            "metrics": {"full_period": {"total_return": 0.30, "closed_trades": 30}},
            "replayable": True,
        },
        sharpe_candidate=None,
        data_fingerprint="d",
        config_fingerprint="c",
        source_job_id="job",
        benchmark={"full_period": {"total_return": 0.10}},
    )
    with store.state_write_transaction() as connection:
        connection.execute(
            "UPDATE pool_tracking_versions SET summary_json=? WHERE is_current",
            [json.dumps({"as_of_date": "2026-10-20"})],
        )

    app = create_app(market_data_store=store, auto_sync_enabled=False)
    with TestClient(app) as client:
        row = client.get("/api/v1/strategy-pool/entries").json()["data"]["items"][0]

    assert row["full_period_as_of_date"] is None
    assert row["active_candidate"]["metrics"]["full_period"]["total_return"] == 0.30
    assert row["benchmark"]["full_period"]["total_return"] == 0.10


def test_worker_can_save_tracking_snapshots_in_one_batch(tmp_path) -> None:
    """扫描逐只算完发过来的快照合成一个事务落库，返回的标志与传入顺序一一对应。"""

    from aquest.strategy_pool.tracking_store import PoolTrackingStore

    store = _store(tmp_path)
    pool = StrategyPoolStore(store)
    for code in ("600000", "600001"):
        pool.upsert_automatic(
            market="SH",
            code=code,
            name="测试",
            annual_candidate={
                "candidate_id": "a",
                "buy_rule": {"signals": ["technical.macd"]},
                "sell_rule": {"signals": []},
                "config": {"stop_loss_pct": 0.1},
            },
            sharpe_candidate=None,
            data_fingerprint="x",
            config_fingerprint="y",
            source_job_id="job",
        )
    jobs = PostgresStrategyJobStore(store)
    jobs.create(
        "track-1",
        operation="market_strategy_pool_tracking",
        payload={"mode": "signals", "as_of_date": "2026-10-19"},
        description="策略池双目标跟踪",
    )
    assert jobs.claim_next("worker-a") == "track-1"
    tracks = PoolTrackingStore(store)
    versions = {v["code"]: v for v in tracks.current_versions()}

    def snapshot(day: str) -> dict:
        return {"summary": {"as_of_date": day}, "checkpoint": {"positions": {}}}

    first, second = versions["600000"], versions["600001"]
    app = create_app(market_data_store=store, auto_sync_enabled=False, strategy_worker_token=TOKEN)
    with TestClient(app) as client:
        response = client.post(
            "/internal/strategy-worker/jobs/track-1/pool-tracking/batch",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={
                "worker_id": "worker-a",
                "entries": [
                    {
                        "version_id": first["version_id"],
                        "signature": first["signature"],
                        "snapshot_blob": encode_snapshot(snapshot("2026-10-19"))[0],
                        "summary": snapshot("2026-10-19")["summary"],
                    },
                    {
                        "version_id": second["version_id"],
                        "signature": "stale-signature",
                        "snapshot_blob": encode_snapshot(snapshot("2026-10-19"))[0],
                        "summary": snapshot("2026-10-19")["summary"],
                    },
                ],
            },
        )

    assert response.status_code == 200
    assert response.json()["data"]["saved"] == [True, False]
    assert tracks.snapshot(first["version_id"])["summary"]["as_of_date"] == "2026-10-19"
    assert tracks.snapshot(second["version_id"]) is None


def test_signal_days_offer_only_the_last_scan_of_each_trading_day(tmp_path) -> None:
    """回看面板能选到哪些日期：每个交易日一份、按日期倒序。

    这个接口只负责告诉前端「哪天有结果可看」，每天留哪一条由任务存储的裁剪决定，两边
    必须按同一条规则挑，否则选到的日期会点开一份已经被摘掉的结果。
    """

    store = _store(tmp_path)
    jobs = PostgresStrategyJobStore(store)
    days = ("2026-09-14", "2026-09-15", "2026-09-16")
    for index, as_of in enumerate(days, start=1):
        for attempt in (1, 2):
            jobs.create(
                f"scan-{index}-{attempt}",
                operation="market_strategy_pool_tracking",
                payload={"mode": "signals", "as_of_date": as_of},
                description="策略池双目标跟踪",
            )
            jobs.write_result(
                f"scan-{index}-{attempt}",
                {"mode": "signals", "as_of_date": as_of, "buy_signals": []},
            )
    app = create_app(market_data_store=store, auto_sync_enabled=False)

    with TestClient(app) as client:
        items = client.get("/api/v1/strategy-pool/signal-days").json()["data"]["items"]

    assert [item["as_of_date"] for item in items] == ["2026-09-16", "2026-09-15", "2026-09-14"]
    assert [item["job_id"] for item in items] == ["scan-3-2", "scan-2-2", "scan-1-2"]


def test_pool_entry_list_carries_only_what_the_table_reads(tmp_path, monkeypatch) -> None:
    """列表接口别把整套候选拖给浏览器：表格只画十几个字段，其余该留在详情里。

    全市场 3350 行时一次刷新要传 31.5 MB，其中约 94% 是 config、规则树、分段元数据
    这些页面根本没读的内容，却要让后端序列化、被代理缓冲成临时文件、再让浏览器解析，
    同时把库和进程 CPU 占住——策略 worker 的落库请求就是在这里被饿死的。
    """

    store = _store(tmp_path)
    fat = {
        "candidate_id": "candidate-1",
        "buy_rule": {"signals": ["technical.macd"], "conditions": [{"left_value": "x"}] * 30},
        "sell_rule": {"signals": ["technical.rsi14"]},
        "config": {
            "codes": ["SH:600000"],
            "stop_loss_pct": 0.08,
            "buy_rule": {"signals": ["technical.macd"]},
        },
        "split_metadata": {"train": [0, 100], "holdout": [110, 120]},
        "metrics": {
            "full_period": {"total_return": 1.5, "sharpe": 2.0, "bars": 120},
            "validation": {"closed_trades": 6},
            "holdout": {"total_trades": 3},
        },
        "quality": {"badges": ["样本偏少"], "sample_adequate": False},
        "replayable": True,
        "data_fingerprint": "candidate-data-fingerprint",
    }
    StrategyPoolStore(store).upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate=fat,
        sharpe_candidate=dict(fat, candidate_id="candidate-2"),
        data_fingerprint="result-fingerprint",
        config_fingerprint="config-fingerprint",
        source_job_id="job-1",
        benchmark={"full_period": {"total_return": 0.2}},
    )
    # 列表这条热路径还得走「不读 candidate_json」的那条查询：读出来再在投影里丢掉，
    # 等于每次刷新白白解析几千份候选（2026-10-19 实测一次刷新 4439 行）。
    requested_tracking: list[tuple[bool, str | None]] = []
    real_current_versions = PoolTrackingStore.current_versions

    def spy(self, *, with_candidate: bool = True, objective: str | None = None):
        requested_tracking.append((with_candidate, objective))
        return real_current_versions(self, with_candidate=with_candidate, objective=objective)

    monkeypatch.setattr(PoolTrackingStore, "current_versions", spy)

    app = create_app(market_data_store=store, auto_sync_enabled=False)

    with TestClient(app) as client:
        rows: dict[str, dict] = {}
        for objective in ("annual_return", "sharpe"):
            listed = client.get(f"/api/v1/strategy-pool/entries?objective={objective}").json()
            rows[objective] = listed["data"]["items"][0]

    assert requested_tracking == [(False, "annual_return"), (False, "sharpe")]

    for objective, row in rows.items():
        candidate = row["active_candidate"]
        # 页面只按「有没有买卖规则」判定策略能否回放，规则树与回测配置留给 /detail。
        assert candidate["buy_rule"] == {}
        assert candidate["sell_rule"] == {}
        assert "config" not in candidate
        assert "split_metadata" not in candidate
        assert "data_fingerprint" not in candidate
        # 表格这几列要的字段一个都不能少。
        expected = "candidate-1" if objective == "annual_return" else "candidate-2"
        assert candidate["candidate_id"] == expected
        assert candidate["metrics"]["full_period"]["total_return"] == 1.5
        assert candidate["metrics"]["validation"]["closed_trades"] == 6
        assert candidate["quality"]["badges"] == ["样本偏少"]
        assert row["benchmark"]["full_period"]["total_return"] == 0.2
        assert set(row["benchmark"]) == {"full_period"}
        assert set(row["benchmark"]["full_period"]) == {"total_return"}
        # 列表不再回自动候选那一份重复内容（2026-10-19 实测占 11.5 MB 的 31.3%）。
        assert "automatic_candidates" not in row
        for dropped in (
            "manual_overrides",
            "data_fingerprint",
            "market_fingerprint",
            "config_fingerprint",
            "source_job_id",
            "updated_at",
        ):
            assert dropped not in row


def test_pool_detail_lists_versions_without_candidates(tmp_path) -> None:
    """详情下拉只要摘要：历史版本的 candidate_json 留给选中版本的单行接口。"""

    store = _store(tmp_path)
    StrategyPoolStore(store).upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate={
            "candidate_id": "candidate-1",
            "buy_rule": {"signals": ["technical.macd"]},
            "sell_rule": {"signals": []},
            "config": {"stop_loss_pct": 0.08},
        },
        sharpe_candidate=None,
        data_fingerprint="result-fingerprint",
        config_fingerprint="config-fingerprint",
        source_job_id="job-1",
    )
    app = create_app(market_data_store=store, auto_sync_enabled=False)

    with TestClient(app) as client:
        detail = client.get("/api/v1/strategy-pool/entries/SH/600000/detail").json()["data"]
        listed = detail["objectives"]["annual_return"]
        assert listed and "candidate" not in listed[0]

        version_id = listed[0]["version_id"]
        version = client.get(
            f"/api/v1/strategy-pool/entries/SH/600000/versions/{version_id}"
        ).json()["data"]
        assert version["candidate"]["candidate_id"] == "candidate-1"

        missing = client.get("/api/v1/strategy-pool/entries/SH/600000/versions/missing")
        assert missing.status_code == 404


def test_research_estimate_endpoint_reports_pending_work(tmp_path) -> None:
    """页面上的「待重算 N 只」走这个接口：没点按钮也得知道要跑多少。"""

    # `_store` 里已经落了一只标的的 120 根已完成日线，研究范围默认不限板块。
    app = create_app(market_data_store=_store(tmp_path), auto_sync_enabled=False)

    with TestClient(app) as client:
        ok = client.post("/api/v1/strategy-pool/research-estimate", json={"mode": "full"})
        wrong_mode = client.post(
            "/api/v1/strategy-pool/research-estimate",
            json={"mode": "single", "market": "SH", "code": "600000"},
        )

    assert ok.status_code == 200
    body = ok.json()["data"]
    assert body["universe_symbols"] == 1
    assert body["pending_symbols"] == 1
    assert body["reusable_symbols"] == 0
    # 页面要在点之前就说清「排期出去的那几只哪天回来」，接口得把这两项带出来。
    assert body["deferred_symbols"] == 0
    assert body["next_eligible_date"] is None
    assert wrong_mode.status_code == 422


def test_research_estimate_cannot_broaden_the_saved_scope(tmp_path) -> None:
    """外部调用显式传全板块/不过滤 ST，也不能越过保存的研究设置。

    2026-10 的一次错误全市场任务显式传了 ``boards=[main,chinext,star]``、
    ``exclude_st=false``，在用户保存的是 main+chinext、排除 ST 的情况下把 25 只
    ST 写进了池子。范围只允许收窄，不允许放宽。
    """

    app = create_app(market_data_store=_store(tmp_path), auto_sync_enabled=False)
    with TestClient(app) as client:
        saved = client.put(
            "/api/v1/strategy-pool/research-settings",
            json={"boards": ["main", "chinext"], "exclude_st": True},
        )
        broad = client.post(
            "/api/v1/strategy-pool/research-estimate",
            json={
                "mode": "full",
                "boards": ["main", "chinext", "star"],
                "exclude_st": False,
            },
        )
        disjoint = client.post(
            "/api/v1/strategy-pool/research-estimate",
            json={"mode": "full", "boards": ["star"], "exclude_st": False},
        )

    assert saved.status_code == 200
    assert broad.status_code == 200
    body = broad.json()["data"]
    assert set(body["boards"]) == {"main", "chinext"}
    assert body["exclude_st"] is True
    assert disjoint.status_code == 422


def test_job_status_poll_is_cached_and_survives_state_db_lock(monkeypatch) -> None:
    """状态轮询走进程内缓存；状态库被写事务占住时返回上一份，而不是 503。

    页面在任务运行期间每 1.5 秒问一次，每次都开一条只读连接会和扫描的写事务抢同一把
    跨进程锁（2026-11-05 一轮扫描被轮询 1,030 次）。缓存几秒不影响进度条，读失败时
    退回上一份也比让页面报错有用。
    """

    from types import SimpleNamespace

    from fastapi import HTTPException

    from aquest.web.routers import strategy_pool_jobs as router

    monkeypatch.setattr(router, "_JOB_STATE_CACHE_TTL_SECONDS", 60.0)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    router._job_state_cache(request).clear()
    calls = {"count": 0}

    def fake_state(job_id: str, request: object) -> dict[str, object]:
        calls["count"] += 1
        return {"job_id": job_id, "status": "running", "progress": calls["count"]}

    monkeypatch.setattr(router, "_pool_job_state", fake_state)
    first = router._cached_pool_job_state("job-1", request)
    second = router._cached_pool_job_state("job-1", request)
    assert first is second
    assert calls["count"] == 1

    # 缓存过期后状态库正好被写事务占着：拿上一份状态顶上，不抛 503。
    monkeypatch.setattr(router, "_JOB_STATE_CACHE_TTL_SECONDS", 0.0)

    def locked(job_id: str, request: object) -> dict[str, object]:
        raise HTTPException(status_code=503, detail="状态库忙")

    monkeypatch.setattr(router, "_pool_job_state", locked)
    assert router._cached_pool_job_state("job-1", request) is first
    router._job_state_cache(request).clear()


def test_entry_paths_reject_invalid_market_and_code(tmp_path) -> None:
    app = create_app(market_data_store=_store(tmp_path), auto_sync_enabled=False)

    with TestClient(app) as client:
        bad_market = client.get("/api/v1/strategy-pool/entries/XX/600000/detail")
        bad_code = client.get("/api/v1/strategy-pool/entries/SH/60000/detail")

    assert bad_market.status_code == 422
    assert bad_code.status_code == 422


def test_job_state_cache_is_scoped_to_each_app(monkeypatch) -> None:
    from types import SimpleNamespace

    from aquest.web.routers import strategy_pool_jobs as router

    monkeypatch.setattr(router, "_JOB_STATE_CACHE_TTL_SECONDS", 60.0)
    calls = {"count": 0}

    def fake_state(job_id: str, request: object) -> dict[str, object]:
        del request
        calls["count"] += 1
        return {"job_id": job_id, "status": "running", "progress": calls["count"]}

    monkeypatch.setattr(router, "_pool_job_state", fake_state)
    first_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    second_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    assert router._cached_pool_job_state("job-x", first_request)["progress"] == 1
    assert router._cached_pool_job_state("job-x", second_request)["progress"] == 2
    assert calls["count"] == 2


def test_cancel_evicts_the_cached_job_state(tmp_path) -> None:
    app = create_app(
        market_data_store=_store(tmp_path),
        strategy_worker_token=TOKEN,
        auto_sync_enabled=False,
    )
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/strategy-pool/jobs",
            json={"mode": "single", "market": "SH", "code": "600000"},
        )
        job_id = created.json()["data"]["job_id"]
        polled = client.get(f"/api/v1/strategy-pool/jobs/{job_id}")
        assert polled.status_code == 200
        assert job_id in app.state.strategy_pool_job_state_cache

        cancelled = client.post(f"/api/v1/strategy-pool/jobs/{job_id}/cancel")

    assert cancelled.status_code == 200
    assert job_id not in app.state.strategy_pool_job_state_cache


def test_entries_etag_skips_unchanged_responses(tmp_path) -> None:
    app = create_app(market_data_store=_store(tmp_path), auto_sync_enabled=False)

    with TestClient(app) as client:
        first = client.get("/api/v1/strategy-pool/entries")
        etag = first.headers.get("etag")
        assert etag
        second = client.get("/api/v1/strategy-pool/entries", headers={"If-None-Match": etag})

    assert first.status_code == 200
    assert second.status_code == 304


def test_entries_etag_changes_when_market_closes_change(tmp_path, monkeypatch) -> None:
    from aquest.web.routers import strategy_pool_entries as router

    app = create_app(market_data_store=_store(tmp_path), auto_sync_enabled=False)
    with TestClient(app) as client:
        first = client.get("/api/v1/strategy-pool/entries")
        etag = first.headers["etag"]
        monkeypatch.setattr(
            router,
            "_latest_closes",
            lambda _request, _symbols: {("SH", "600000"): (99.0, "2026-12-02")},
        )
        second = client.get("/api/v1/strategy-pool/entries", headers={"If-None-Match": etag})

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.headers["etag"] != etag


def test_single_symbol_initialization_is_deduplicated_by_version(tmp_path) -> None:
    """连点「初始化」不能往队列里塞多份同一策略版本的回放。"""

    store = _store(tmp_path)
    pool = StrategyPoolStore(store)
    pool.initialize()
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate={
            "candidate_id": "candidate-1",
            "buy_rule": {"signals": ["technical.macd"]},
            "sell_rule": {"signals": []},
            "metrics": {},
            "replayable": True,
        },
        sharpe_candidate=None,
        data_fingerprint="d",
        config_fingerprint="c",
        source_job_id="seed",
    )
    app = create_app(market_data_store=store, auto_sync_enabled=False)
    payload = {
        "mode": "signals",
        "objective": "annual_return",
        "market": "SH",
        "code": "600000",
    }

    with TestClient(app) as client:
        first = client.post("/api/v1/strategy-pool/jobs", json=payload)
        second = client.post("/api/v1/strategy-pool/jobs", json=payload)

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["data"]["deduplicated"] is True
    assert second.json()["data"]["job_id"] == first.json()["data"]["job_id"]


def test_pool_entry_batch_rolls_back_when_a_later_entry_is_invalid(tmp_path) -> None:
    from aquest.strategy_pool.store import StrategyPoolStore

    store = _store(tmp_path)
    pool = StrategyPoolStore(store)
    first = {"market": "SH", "code": "600000"}
    second = {"market": "SZ", "code": "000001"}
    with pytest.raises(ValueError, match="错误状态"):
        pool.persist_worker_entries(
            [first, {**second, "error": "失败", "status": "invalid"}], source_job_id="batch"
        )
    assert pool.get("SH", "600000") is None
    pool.persist_worker_entries([first, second], source_job_id="batch")
    assert pool.get("SH", "600000") is not None
    assert pool.get("SZ", "000001") is not None
