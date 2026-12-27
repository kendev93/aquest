import json
import time
import zlib

import pandas as pd
import pytest

from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import RESEARCH_START
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking import replay_account
from aquest.strategy_pool.tracking_store import PoolTrackingStore, encode_snapshot, signature
from tests.integration.pool_tracking_replay_support import bars, candidate


def test_shadowed_automatic_failure_keeps_manual_holdings_complete(tmp_path):
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    pool = StrategyPoolStore(store)
    automatic = candidate()
    manual = candidate()
    manual["candidate_id"] = "manual"
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=automatic,
        sharpe_candidate=None,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    pool.set_manual_override("SH", "600000", "annual_return", manual)
    tracks = PoolTrackingStore(store)
    versions = tracks.current_versions()
    automatic_version = next(v for v in versions if v["source"] == "automatic")
    manual_version = next(v for v in versions if v["source"] == "manual")

    def write(item):
        if item.get("error"):
            return None
        if item["version_id"] == automatic_version["version_id"]:
            raise RuntimeError("shadowed automatic snapshot write failed")
        return {
            "saved": tracks.save_snapshot(
                item["version_id"], item["signature"], item["snapshot_blob"], item["summary"]
            )
        }

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(1)).run(
        {"objective": "annual_return"},
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write,
    )
    annual = result["results_by_objective"]["annual_return"]

    assert result["failed_symbols"] == 1
    assert annual["holding_snapshot_complete"] is True
    assert annual["model_portfolio"]["failed_symbols"] == 0
    assert len(annual["model_portfolio"]["holdings"]) == 1
    assert annual["states"][0]["candidate_id"] == manual_version["candidate"]["candidate_id"]
    assert annual["model_portfolio"]["holdings"][0]["code"] == "600000"


def test_tracking_runner_marks_failed_selected_version_incomplete(tmp_path):
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    pool = StrategyPoolStore(store)
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=candidate(),
        sharpe_candidate=None,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    tracks = PoolTrackingStore(store)
    selected = tracks.current_versions()[0]
    written_errors = []

    def write(item):
        if item.get("error"):
            written_errors.append(item)
            return None
        return {
            "saved": tracks.save_snapshot(
                item["version_id"], item["signature"], item["snapshot_blob"], item["summary"]
            )
        }

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(1)).run(
        {"objective": "annual_return", "version_ids": [selected["version_id"]]},
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write,
    )

    assert result["completed_symbols"] == 0
    assert result["failed_symbols"] == 1
    assert result["results_by_objective"]["annual_return"]["holding_snapshot_complete"] is False
    assert result["results_by_objective"]["annual_return"]["model_portfolio"]["failed_symbols"] == 1
    assert len(written_errors) == 1
    assert written_errors[0]["version_id"] == selected["version_id"]


@pytest.mark.parametrize("history_days", [120, 2000])
def test_initialization_and_daily_append_different_history_lengths(tmp_path, history_days):

    import numpy as np

    store = MarketDataStore(tmp_path / "market-db")
    dates = pd.date_range("2010-01-01", periods=history_days + 5, freq="B")
    close = 10 + np.arange(history_days + 5) / 1000
    frame = pd.DataFrame(
        dict(
            date=dates,
            open=close,
            close=close,
            high=close + 0.2,
            low=close - 0.2,
            volume=1000.0,
            amount=close * 1000,
            bar_status="completed",
        )
    )
    store.replace_local_bars("SH", "600000", "stock", frame.iloc[:history_days])
    service = PortfolioBacktestService(adapter=StoreMarketDataAdapter(store))
    ref = service._adapter.stock_ref("", "SH", "600000")
    c = candidate()
    c["config"].update(initial_cash=1000000, stop_loss_pct=None)
    v = dict(
        candidate=c,
        signature=signature(c),
        created_at="2026-10-03T00:00:00+00:00",
        launch_data_date=dates[history_days - 1].date().isoformat(),
    )
    start = time.perf_counter()
    first = replay_account(service, ref, v)
    init_time = time.perf_counter() - start
    store.replace_local_bars("SH", "600000", "stock", frame)
    start = time.perf_counter()
    delta = replay_account(service, ref, v, first)
    delta_time = time.perf_counter() - start
    # 回放窗口从 RESEARCH_START 起跑：跨窗口的历史只统计窗口内根数；
    # 整体早于研究窗口的历史（history_days=120）没有预热可用，保持原窗口。
    window_bars = int((dates[:history_days] >= pd.Timestamp(RESEARCH_START)).sum())
    assert first["summary"]["processed_new_days"] == (window_bars or history_days)
    assert delta["summary"]["processed_new_days"] == 5
    assert delta["checkpoint"] == replay_account(service, ref, v)["checkpoint"]
    print(f"history={history_days} init={init_time:.4f}s append5={delta_time:.4f}s")


def test_replay_window_starts_at_research_start_with_prior_bars_as_warmup(tmp_path):
    """详情页回放窗口与研究对象对齐：RESEARCH_START 起跑，之前只作指标预热。

    回归：2026-10-09 详情页「全历史」曲线从本地首根日线起画且含 2015 年
    「冷指标」交易，而研究侧明确把 2015 当预热段不算样本——同一段行情
    两套口径矛盾。
    """
    import numpy as np

    store = MarketDataStore(tmp_path / "market-db")
    dates = pd.date_range("2015-01-05", periods=300, freq="B")  # 2015-01-05 → 2016-03 前后
    close = 10.0 + np.arange(300) / 100
    frame = pd.DataFrame(
        dict(
            date=dates,
            open=close,
            close=close,
            high=close + 0.1,
            low=close - 0.1,
            volume=1000.0,
            amount=close * 1000,
            bar_status="completed",
        )
    )
    store.replace_local_bars("SH", "600000", "stock", frame)
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("", "SH", "600000")
    value = candidate()
    # 资金必须够买一手（100 股）：窗口首日 open ≈ 12.6，1000 元会被整手规则拒单。
    value["config"].update(initial_cash=100_000, stop_loss_pct=None)
    version = dict(
        candidate=value,
        signature=signature(value),
        launch_data_date=dates[-1].date().isoformat(),
        created_at="2026-10-09T16:00:00+00:00",
    )
    result = replay_account(service, ref, version)
    window_start = next(day for day in dates if day.date() >= RESEARCH_START)
    start_text = window_start.strftime("%Y-%m-%d")
    equity_dates = [str(row["date"]) for row in result["checkpoint"]["equity"]]
    # 曲线恰好从研究窗口首根日线开始，2015 段不进窗口；之后每根都在。
    window_bars = [day for day in dates if day.date() >= RESEARCH_START]
    assert equity_dates[0] == start_text
    assert len(equity_dates) == len(window_bars)
    assert all(day >= start_text for day in equity_dates)
    # 2015 年没有任何交易；买入规则 close>0 恒真，窗口首日即触发、次日成交。
    trade_dates = [str(row["date"]) for row in result["checkpoint"]["trades"]]
    assert trade_dates
    assert all(day >= start_text for day in trade_dates)


def test_replay_window_skips_late_listed_stocks_own_warmup(tmp_path):
    """次新股的回放从自己的第 269 根开始：前 268 根只作指标预热。"""

    import numpy as np

    store = MarketDataStore(tmp_path / "late-listed-db")
    dates = pd.date_range("2020-01-01", periods=600, freq="B")
    close = 10.0 + np.arange(600) / 100
    frame = pd.DataFrame(
        dict(
            date=dates,
            open=close,
            close=close,
            high=close + 0.1,
            low=close - 0.1,
            volume=1000.0,
            amount=close * 1000,
            bar_status="completed",
        )
    )
    store.replace_local_bars("SH", "600000", "stock", frame)
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("", "SH", "600000")
    value = candidate()
    value["config"].update(initial_cash=100_000, stop_loss_pct=None)
    version = dict(
        candidate=value,
        signature=signature(value),
        launch_data_date=dates[-1].date().isoformat(),
        created_at="2026-10-09T16:00:00+00:00",
    )

    result = replay_account(service, ref, version)

    start_text = dates[268].strftime("%Y-%m-%d")
    equity_dates = [str(row["date"]) for row in result["checkpoint"]["equity"]]
    assert equity_dates[0] == start_text
    assert len(equity_dates) == 600 - 268
    trade_dates = [str(row["date"]) for row in result["checkpoint"]["trades"]]
    assert trade_dates
    assert all(day >= start_text for day in trade_dates)


def test_replay_window_yields_its_own_268_bars_for_old_listed_stocks_too(tmp_path):
    """老票也一样：2015 全年只有 244 个交易日，凑不满 268，差额继续从 2016 年里让。

    研究侧同一口径（``_apply_warmup_window``），两边不一致的话回放会比研究窗口多出一截
    没热透的指标交易（2026-10-23 全市场统一）。历史短到一个研究样本都不剩的旧版本
    保持原窗口，等重新研究后再对齐。
    """

    import numpy as np

    store = MarketDataStore(tmp_path / "old-listed-warmup-db")
    dates = pd.date_range("2015-01-05", periods=600, freq="B")
    close = 10.0 + np.arange(600) / 100
    frame = pd.DataFrame(
        dict(
            date=dates,
            open=close,
            close=close,
            high=close + 0.1,
            low=close - 0.1,
            volume=1000.0,
            amount=close * 1000,
            bar_status="completed",
        )
    )
    store.replace_local_bars("SH", "600000", "stock", frame)
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("", "SH", "600000")
    value = candidate()
    value["config"].update(initial_cash=100_000, stop_loss_pct=None)
    version = dict(
        candidate=value,
        signature=signature(value),
        launch_data_date=dates[-1].date().isoformat(),
        created_at="2026-10-09T16:00:00+00:00",
    )

    result = replay_account(service, ref, version)

    # 统一口径就一句话：回放第一根永远是这只标的自己的第 269 根。
    start_text = dates[268].strftime("%Y-%m-%d")
    equity_dates = [str(row["date"]) for row in result["checkpoint"]["equity"]]
    assert equity_dates[0] == start_text
    assert len(equity_dates) == 600 - 268

    short = MarketDataStore(tmp_path / "short-history-db")
    short_dates = pd.date_range("2015-01-05", periods=300, freq="B")
    short.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            dict(
                date=short_dates,
                open=close[:300],
                close=close[:300],
                high=close[:300] + 0.1,
                low=close[:300] - 0.1,
                volume=1000.0,
                amount=close[:300] * 1000,
                bar_status="completed",
            )
        ),
    )
    short_service = PortfolioBacktestService(adapter=StoreMarketDataAdapter(short))
    kept = replay_account(
        short_service,
        StoreMarketDataAdapter(short).stock_ref("", "SH", "600000"),
        {**version, "launch_data_date": short_dates[-1].date().isoformat()},
    )
    # 让完就剩 32 根，连一个完整交易年的样本都不到：保持原窗口，不剪成空。
    assert [str(row["date"]) for row in kept["checkpoint"]["equity"]][0] == "2016-01-01"


def test_cancelled_initialization_is_not_requeued_on_unchanged_input(tmp_path):
    from types import SimpleNamespace

    from aquest.strategy_discovery.job_backend import DatabaseStrategyJobBackend
    from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
    from aquest.strategy_pool.tracking_scheduler import PoolTrackingScheduler

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    pool = StrategyPoolStore(store)
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=candidate(),
        sharpe_candidate=None,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    jobs = PostgresStrategyJobStore(store)
    backend = DatabaseStrategyJobBackend(
        store, jobs, market_data_adapter=StoreMarketDataAdapter(store)
    )
    scheduler = PoolTrackingScheduler(
        store, backend, SimpleNamespace(has_active_jobs=lambda *args: False)
    )
    first = scheduler.submit_if_due()
    jobs.update(first, status="cancelled")
    assert scheduler.submit_if_due() is None


def test_curve_window_metrics_include_positions_opened_before_window():
    from aquest.web.routers.strategy_pool import _curve_window_performance

    points = [{"total": 100.0}, {"total": 110.0}, {"total": 105.0}]
    buy = {"date": "2026-01-01", "direction": "BUY", "size": 10}
    sell = {"date": "2026-03-01", "direction": "SELL", "size": 10, "pnl": 20, "cost_basis": 100}
    rejected = {**sell, "pnl": -5, "rejected": True}
    metrics = _curve_window_performance(
        points, [sell, rejected], [buy, sell, rejected], "2026-02-01"
    )

    assert metrics["total_return"] == pytest.approx(0.05)
    assert metrics["total_trades"] == 1
    assert metrics["win_rate"] == 1
    assert metrics["avg_holding_days"] == 59
    assert metrics["annual_return"] is None


def test_pool_curve_reports_benchmark_and_excess_over_the_viewed_window(tmp_path):
    """详情页的「持有基准 / 超额收益」按所看区间给；区间外就宁可不给。

    此前接口 payload 里根本没有这两个键——数值其实躺在 `benchmark.performance` 里，
    没人抬上来，页面两处只能显示空占位。修好后必须与同一窗口的策略收益可比：
    「创建以来」用整段基准收益会把基线日之前的涨跌算进来，那是另一段行情。
    """

    from fastapi.testclient import TestClient

    from aquest.web.app import create_app

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(4))
    app = create_app(
        market_data_store=store, auto_sync_enabled=False, strategy_worker_token="test-token"
    )
    pool = app.state.strategy_pool_store
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=candidate(),
        sharpe_candidate=candidate(),
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    tracks = PoolTrackingStore(store)
    version = tracks.current_versions()[0]
    service = PortfolioBacktestService(adapter=StoreMarketDataAdapter(store))
    snapshot = replay_account(service, service._adapter.stock_ref("", "SH", "600000"), version)
    assert tracks.save_snapshot(
        version["version_id"], version["signature"], *encode_snapshot(snapshot)
    )

    url = f"/api/v1/strategy-pool/entries/SH/600000/versions/{version['version_id']}"
    with TestClient(app) as client:
        payload = client.get(url + "/curve?range=all").json()["data"]
        full = payload["backtest"]
        created = client.get(url + "/curve?range=created").json()["data"]["backtest"]

    curve = full["benchmark"]
    assert curve is not None
    dates, totals = curve["dates"], curve["totals"]
    assert full["benchmark_return"] == pytest.approx(totals[-1] / totals[0] - 1)
    assert full["excess_return"] == pytest.approx(
        full["performance"]["total_return"] - full["benchmark_return"]
    )
    # 「创建以来」必须按基线日重算，且基线日在行情之外时宁缺勿假：不能退回整段基准
    # 收益充数，否则策略收益是一段窗口、基准是另一段窗口。
    baseline = int(str(created["baseline_date"]).replace("-", ""))
    window = [value for day, value in zip(dates, totals, strict=True) if day >= baseline]
    expected = window[-1] / window[0] - 1 if window else None
    assert created["benchmark_return"] == (
        pytest.approx(expected) if expected is not None else None
    )
    assert created["benchmark"]["total_return"] == created["benchmark_return"]
    assert created["excess_return"] == (
        pytest.approx(created["performance"]["total_return"] - expected)
        if expected is not None
        else None
    )
    # 曲线快捷区间一次给全：六个入口都要有收益与回撤，供页面右侧那张表直接展示。
    summary_rows = payload["ranges"]
    assert [row["key"] for row in summary_rows] == ["1y", "ytd", "2y", "3y", "all", "created"]
    # 出场原因分布同样随窗口返回；这只样本没有卖出成交时给空表而不是缺键。
    assert isinstance(payload["exits"], list)
    for row in summary_rows:
        assert row["label"]
        assert row["total_return"] is None or isinstance(row["total_return"], float)
        assert row["max_drawdown"] is None or row["max_drawdown"] <= 0
    by_key = {row["key"]: row for row in summary_rows}
    assert by_key["all"]["total_return"] == pytest.approx(full["performance"]["total_return"])
    assert by_key["created"]["total_return"] == pytest.approx(
        created["performance"]["total_return"]
    )


def test_pool_entry_list_keeps_holding_risk_lines_but_not_the_snapshot(tmp_path):
    """列表要留持仓风控线，但别把跟踪版本里那整套候选一起拖着。

    表格与「特别关注」靠 ``tracking.summary.holding`` 显示止损/移动止盈/止盈和到期提示；
    而版本里再带一份 candidate 是详情页 ``/detail`` 会另外取来的同一份内容，全市场一次
    就多传 8 MB。收益曲线的逐日金额与检查点摘要同理：它们只在详情页用得上。
    """
    from fastapi.testclient import TestClient

    from aquest.web.app import create_app

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3), name="浦发银行")
    app = create_app(
        market_data_store=store, auto_sync_enabled=False, strategy_worker_token="test-token"
    )
    pool = app.state.strategy_pool_store
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate=candidate(),
        sharpe_candidate=candidate(),
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    tracks = PoolTrackingStore(store)
    version = next(v for v in tracks.current_versions() if v["code"] == "600000")
    assert tracks.save_snapshot(
        version["version_id"],
        version["signature"],
        *encode_snapshot(
            {
                "summary": {
                    "as_of_date": "2026-09-03",
                    "created_return": 0.4,
                    "latest_close": 12.5,
                    "latest_close_date": "2026-09-03",
                    "checkpoint_hash": "x" * 64,
                    "equity": [1_000_000.0, 1_100_000.0, 1_400_000.0],
                    "holding": [
                        {
                            "market": "SH",
                            "code": "600000",
                            "close": 12.5,
                            "stop_loss_price": 11.2,
                            "trailing_stop_price": 12.9,
                            "take_profit_price": 14.0,
                            "risk_level_as_of": "2026-09-03",
                        }
                    ],
                },
                "checkpoint": {"trades": [], "equity": [], "positions": {}},
            }
        ),
    )

    with TestClient(app) as client:
        row = next(
            item
            for item in client.get("/api/v1/strategy-pool/entries").json()["data"]["items"]
            if item["code"] == "600000"
        )

    tracking = row["tracking"]
    assert tracking["version_id"] == version["version_id"]
    assert "candidate" not in tracking
    assert "signature" not in tracking
    summary = tracking["summary"]
    assert summary["holding"][0]["trailing_stop_price"] == 12.9
    assert "checkpoint_hash" not in summary
    assert "equity" not in summary
    # 「最新收盘」只认行情末棒（bars(3) 收在 15.0）。摘要里那个 12.5 是旧口径留下的字段：
    # 它只有跑过全量回放的版本才有，空仓和没有跟踪版本的行拿不到，整列就没法横向比，
    # 所以现在既不再投影它，也不让它盖住真实的行情末棒。
    assert row["latest_close"] == 15.0
    assert row["latest_close_date"] == "2026-09-03"
    assert "latest_close" not in summary
    assert row["tracking_as_of_date"] == "2026-09-03"


def test_snapshot_blobs_returns_compressed_blocks_without_decompressing(tmp_path) -> None:
    """整批取检查点时只搬压缩字节：解压放到回放进程里并行做。"""

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    tracks = PoolTrackingStore(store)
    with store.state_write_transaction() as connection:
        connection.execute(
            """
            INSERT INTO pool_tracking_versions (
                version_id, market, code, objective, source, signature,
                candidate_json, created_at, is_current, summary_json, snapshot,
                status, last_error, updated_at
            ) VALUES ('v1', 'SH', '600000', 'annual_return', 'automatic', 'sig',
                      '{}', '2026-09-01T00:00:00', TRUE, '{}', NULL, 'ready', '',
                      '2026-09-02T00:00:00')
            """
        )
    payload = {
        "summary": {"as_of_date": "2026-09-03"},
        "checkpoint": {"processed_dates": [], "equity": []},
    }
    assert tracks.save_snapshot("v1", "sig", *encode_snapshot(payload))

    blobs = tracks.snapshot_blobs(["v1", "missing"])

    assert list(blobs) == ["v1"]
    assert isinstance(blobs["v1"], bytes) and blobs["v1"]
    assert json.loads(zlib.decompress(blobs["v1"])) == tracks.snapshot("v1")


def test_worker_replay_uses_the_prefetched_checkpoint_blob(tmp_path) -> None:
    """回放进程从主进程传来的压缩块接着回放；块坏了解析失败就整段重放，不判失败。"""

    from aquest.strategy_pool import tracking_runner as runner_module

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    runner_module._initialize(str(store.database_path))
    version = {
        "version_id": "v1",
        "market": "SH",
        "code": "600000",
        "signature": "sig",
        "candidate": candidate(),
        "target_data_date": "2026-09-03",
        "launch_data_date": "2026-09-01",
        "created_at": "2026-09-01T00:00:00+00:00",
    }
    previous = {
        "summary": {"as_of_date": "2026-09-02"},
        "checkpoint": {"processed_dates": [], "equity": []},
    }

    blob, summary, compute_s, timings = runner_module._replay(
        version, zlib.compress(json.dumps(previous).encode())
    )

    assert compute_s > 0
    assert summary["as_of_date"] == "2026-09-03"
    assert isinstance(blob, str) and blob
    # 解压在 compute 计时起点之前，必须单独有一份账，否则这段开销谁都不认。
    assert timings["decode_s"] > 0
    covered = sum(value for key, value in timings.items() if key != "decode_s")
    assert covered == pytest.approx(compute_s, abs=0.05)

    # 坏的检查点块不能把这只标的判成失败：解析不了就整段重放。
    blob, summary, _, _ = runner_module._replay(version, b"not-a-snapshot")
    assert summary["as_of_date"] == "2026-09-03"


def test_worker_replay_batch_isolates_failures(tmp_path) -> None:
    """一批共用一个预取窗口；其中一只失败不连累同批其它标的。"""

    from aquest.strategy_pool import tracking_runner as runner_module

    store = MarketDataStore(tmp_path / "market-db")
    for market, code in (("SH", "600000"), ("SZ", "000001")):
        store.replace_local_bars(market, code, "stock", bars(3))
    runner_module._initialize(str(store.database_path))
    base = {
        "signature": "sig",
        "candidate": candidate(),
        "target_data_date": "2026-09-03",
        "created_at": "2026-09-01T00:00:00+00:00",
    }
    versions = [
        {**base, "version_id": "v1", "market": "SH", "code": "600000"},
        {**base, "version_id": "v2", "market": "SZ", "code": "000001"},
        {**base, "version_id": "v3", "market": "SH", "code": "999999"},
    ]

    outcomes = runner_module._replay_batch(versions, [None, None, None])

    assert [status for status, _ in outcomes] == ["ok", "ok", "error"]
    for status, payload in outcomes[:2]:
        blob, summary, compute_s, timings = payload
        assert compute_s > 0
        assert summary["as_of_date"] == "2026-09-03"
        assert isinstance(blob, str) and blob
        # 每只都要带回完整的一套阶段键，缺一段就会被静默当成「没花时间」。
        assert set(timings) == set(runner_module.REPLAY_PHASE_KEYS)
