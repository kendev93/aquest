import time

import pandas as pd
import pytest

from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.adjustment import CorporateAction, compute_factor_ratio
from aquest.market_data.models import StockRef
from aquest.market_data.store import MarketDataStore
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.strategy_discovery.worker_api_client import TransientWorkerApiError
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking import replay_account
from aquest.strategy_pool.tracking_store import PoolTrackingStore, encode_snapshot, signature
from tests.integration.pool_tracking_replay_support import bars, candidate


def test_tracking_report_omits_history_without_changing_snapshot(tmp_path, monkeypatch):
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("", "SH", "600000")
    value = candidate()
    version = dict(
        candidate=value,
        signature=signature(value),
        created_at="2026-09-01T00:00:00+00:00",
        launch_data_date="2026-09-02",
    )
    initial = replay_account(service, ref, version)
    store.replace_local_bars("SH", "600000", "stock", bars(4))
    expected = replay_account(service, ref, version, initial)
    build_report = service._build_report

    def build_full(*args, **kwargs):
        assert kwargs["include_history"] is False
        kwargs["include_history"] = True
        report = build_report(*args, **kwargs)
        assert report.equity_curve and report.trades
        return report

    monkeypatch.setattr(service, "_build_report", build_full)
    full = replay_account(service, ref, version, initial)
    assert expected == full
    assert expected["summary"]["mode"] == "incremental"
    assert len(expected["checkpoint"]["equity"]) == 4
    assert (
        expected["report"].keys().isdisjoint({"equity_curve", "trades", "states", "ranking_events"})
    )


def test_summary_full_period_and_benchmark_follow_the_replay_window(tmp_path):
    """摘要里的全区间指标与基准就是这一轮回放报告的内容，窗口跟着最新 bar 走。

    表格的「策略收益 / 年化 / 夏普 / 胜率 / 盈亏比 / 回撤 / 持仓天数」与「基准涨跌」
    都读这一块——研究那一刻冻结的数字不再作为展示口径。
    """

    from aquest.portfolio_backtest.service import PortfolioBacktestService

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(4))
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    value = candidate()
    version = dict(
        candidate=value,
        signature=signature(value),
        created_at="2026-09-01T00:00:00+00:00",
        launch_data_date="2026-09-02",
    )
    ref = adapter.stock_ref("", "SH", "600000")

    first = replay_account(service, ref, version)
    full = first["summary"]["full_period"]
    report = first["report"]
    for key in (
        "total_return",
        "annual_return",
        "sharpe",
        "max_drawdown",
        "win_rate",
        "payoff_ratio",
        "avg_holding_days",
        "total_trades",
    ):
        assert full[key] == report["performance"][key]
    assert full["as_of_date"] == report["end_date"] == "2026-09-04"
    # 平仓笔数按「非 rejected 的 SELL」计，与研究方向同一口径：赢单 + 亏单。
    assert full["closed_trades"] == int(
        (report["performance"]["win_trades"] or 0) + (report["performance"]["lose_trades"] or 0)
    )
    benchmark = first["summary"]["benchmark"]["full_period"]
    assert benchmark["end_date"] == report["end_date"]
    assert benchmark["total_return"] == report["benchmark"]["performance"]["total_return"]

    # 追加一根新 bar：回放窗口、基准与截至日一起往前。
    extra = pd.DataFrame(
        dict(
            date=pd.to_datetime(["2026-09-05"]),
            open=[15.0],
            close=[15.0],
            high=[16.0],
            low=[14.0],
            volume=[1000.0],
            amount=[10000.0],
            bar_status=["completed"],
        )
    )
    store.replace_local_bars("SH", "600000", "stock", pd.concat([bars(4), extra]))
    second = replay_account(service, ref, version)
    assert second["summary"]["full_period"]["as_of_date"] == "2026-09-05"
    assert second["summary"]["benchmark"]["full_period"]["end_date"] == "2026-09-05"


def test_verified_append_replays_only_new_dates_and_matches_full_backtest(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(2))
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    value = candidate()
    version = dict(
        candidate=value,
        signature=signature(value),
        launch_data_date="2026-09-02",
        created_at="2026-09-02T16:00:00+00:00",
    )
    ref = adapter.stock_ref("", "SH", "600000")
    before = replay_account(service, ref, version)
    assert before["summary"]["created_return"] == pytest.approx(0.2)
    legacy_checkpoint = {
        **before["checkpoint"],
        "version": 1,
        "positions": {
            symbol: {
                key: value for key, value in position.items() if key != "applied_corporate_actions"
            }
            for symbol, position in before["checkpoint"]["positions"].items()
        },
    }
    legacy_snapshot = {
        **before,
        "engine": "pool-account-v1",
        "checkpoint": legacy_checkpoint,
    }
    legacy_engine = replay_account(service, ref, version, legacy_snapshot)
    assert legacy_engine["summary"]["mode"] == "rebuilt"
    assert legacy_engine["summary"]["recomputed_at"]
    for identity_key in (
        "baseline_date",
        "baseline_equity",
        "launch_equity",
        "as_of_date",
        "created_return",
        "post_launch_return",
    ):
        assert legacy_engine["summary"][identity_key] == before["summary"][identity_key]
    assert legacy_engine["checkpoint"] == before["checkpoint"]
    # v2 盐是「风控当日按触发价平仓」的口径，成交日一改整批账户必须重建：留着它
    # 就等于让新代码在旧口径的账户上续跑，混出口一份回测两种成交日。
    recalibrated = replay_account(service, ref, version, {**before, "engine": "pool-account-v2"})
    assert recalibrated["summary"]["mode"] == "rebuilt"
    assert recalibrated["checkpoint"] == before["checkpoint"]
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    started = time.perf_counter()
    resumed = replay_account(service, ref, version, before)
    duration = time.perf_counter() - started
    full = replay_account(service, ref, version)
    assert resumed["summary"]["mode"] == "incremental"
    assert resumed["checkpoint"] == full["checkpoint"]
    assert resumed["summary"]["created_return"] == pytest.approx(0.5)
    assert resumed["summary"]["post_launch_return"] == pytest.approx(0.25)
    assert duration < 5
    corrected = bars(3).astype({"close": "float64"})
    corrected.loc[0, "close"] = 9.8
    store.replace_local_bars("SH", "600000", "stock", corrected)
    rebuilt = replay_account(service, ref, version, resumed)
    assert rebuilt["summary"]["mode"] == "rebuilt"
    assert rebuilt["summary"]["recomputed_at"]


def test_summary_reports_post_launch_days_and_benchmark(tmp_path):
    """回放摘要带上线后窗口字段，供「上线后衰减」判定（2026-10-09）。

    上线日 09-02：上线后只有 09-03 一根 bar；基准 = 09-02 收盘到最新收盘。
    没有上线时间的版本没有窗口，两字段为 0 / None。
    """

    store = MarketDataStore(tmp_path / "post-launch-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("", "SH", "600000")
    value = candidate()
    value["config"].update(initial_cash=1_000_000, stop_loss_pct=None)
    version = dict(
        candidate=value,
        signature=signature(value),
        launch_data_date="2026-09-02",
        created_at="2026-09-02T16:00:00+00:00",
    )
    summary = replay_account(service, ref, version)["summary"]
    assert summary["post_launch_days"] == 1
    assert summary["post_launch_benchmark_return"] == pytest.approx(0.25)
    # 滚动窗口从上线日基线（含）开始算，只有 1 个交易日就不够 60 天，但字段要写。
    assert summary["recent_days"] == 1
    assert summary["recent_return"] is not None
    assert summary["recent_benchmark_return"] == pytest.approx(0.25)

    legacy = dict(version, launch_data_date=None)
    legacy_summary = replay_account(service, ref, legacy)["summary"]
    assert legacy_summary["post_launch_days"] == 0
    assert legacy_summary["post_launch_benchmark_return"] is None
    assert legacy_summary["recent_days"] is None
    assert legacy_summary["recent_return"] is None
    assert legacy_summary["recent_benchmark_return"] is None


def test_replay_account_refreshes_actions_between_runs_on_a_reused_service(tmp_path):
    dates = pd.date_range("2026-09-01", periods=5, freq="D")
    frame = pd.DataFrame(
        dict(
            date=dates,
            open=[20.0, 20.0, 10.0, 10.0, 10.0],
            close=[20.0, 20.0, 10.0, 10.0, 10.0],
            high=[20.0, 20.0, 10.0, 10.0, 10.0],
            low=[20.0, 20.0, 10.0, 10.0, 10.0],
            volume=[1000.0] * 5,
            amount=[20_000.0, 20_000.0, 10_000.0, 10_000.0, 10_000.0],
            bar_status=["completed"] * 5,
        )
    )

    class MutableActionAdapter:
        actions: tuple[CorporateAction, ...] = ()

        def read_stock(self, ref: StockRef) -> pd.DataFrame:
            return frame.copy(deep=True)

        def read_corporate_actions(self, ref: StockRef):
            return self.actions

    adapter = MutableActionAdapter()
    ref = StockRef(
        market="SH",
        code="600000",
        path=tmp_path / "sh600000.day",
        instrument_type="stock",
        board="main",
    )
    service = PortfolioBacktestService(adapter=adapter)
    selected = candidate()
    selected["config"].update(initial_cash=1_000_000, stop_loss_pct=None)
    version = dict(
        candidate=selected,
        signature=signature(selected),
        launch_data_date="2026-09-01",
        created_at="2026-09-01T16:00:00+00:00",
    )

    before = replay_account(service, ref, version)
    adapter.actions = (
        CorporateAction(
            market="SH",
            code="600000",
            ex_date=dates[2].date(),
            share_ratio=1.0,
            cash_per_share=0.0,
            factor_ratio=compute_factor_ratio(
                prev_close=20.0,
                share_ratio=1.0,
                cash_per_share=0.0,
            ),
            action_type="stock_dividend",
        ),
    )

    refreshed = replay_account(service, ref, version)
    fresh = replay_account(PortfolioBacktestService(adapter=adapter), ref, version)

    assert before["summary"]["equity"] == pytest.approx(500_000.0)
    assert refreshed["summary"]["equity"] == pytest.approx(1_000_000.0)
    assert refreshed["checkpoint"] == fresh["checkpoint"]


def test_buy_rule_stays_true_but_is_reported_blocked_during_risk_cooldown(tmp_path):
    """冷却期内买入规则仍成立，但执行层已否决——必须报出阻断原因。

    回归：2026-10-08 中信证券（SH600030）止损后进入 3 日冷却，面板照旧显示买入
    信号却没有挂单也没有持仓，看起来像"信号丢了"。
    """

    dates = pd.date_range("2026-09-01", periods=5, freq="D")
    frame = pd.DataFrame(
        dict(
            date=dates,
            open=[10.0, 10.0, 10.0, 10.0, 10.0],
            close=[10.0, 10.0, 10.0, 7.0, 7.0],
            high=[11.0, 11.0, 11.0, 11.0, 11.0],
            low=[9.0, 9.0, 9.0, 7.0, 7.0],
            volume=[1000.0] * 5,
            amount=[10_000.0, 10_000.0, 10_000.0, 7_000.0, 7_000.0],
            bar_status=["completed"] * 5,
        )
    )
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", frame)
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    value = candidate()
    value["config"].update(initial_cash=1000, stop_loss_pct=0.2, stop_loss_cooldown_days=2)
    version = dict(
        candidate=value,
        signature=signature(value),
        launch_data_date="2026-09-01",
        created_at="2026-09-01T16:00:00+00:00",
    )
    ref = adapter.stock_ref("", "SH", "600000")
    result = replay_account(service, ref, version)
    summary = result["summary"]
    assert summary["signal_buy"] is True
    assert summary["buy_blocked_reason"] == "cooldown"
    assert summary["holding"] == []
    assert result["checkpoint"]["pending_buys"] == []


def test_risk_exit_stays_open_on_the_trigger_day_and_closes_the_next(tmp_path):
    """触发当日仍持仓、次日开盘成交——跟踪面板只能显示用户做得出的动作。

    当日 OHLC 要收盘后才算得出来，盘中那一下触碰既不知道也来不及挂单，所以模拟
    里也不许按触发价平仓。冷却同样锚在成交日，不是触碰日。
    """

    dates = pd.date_range("2026-09-01", periods=5, freq="D")
    frame = pd.DataFrame(
        dict(
            date=dates,
            open=[10.0, 10.0, 10.0, 10.0, 10.0],
            close=[10.0, 10.0, 10.0, 7.0, 7.0],
            high=[11.0, 11.0, 11.0, 11.0, 11.0],
            low=[9.0, 9.0, 9.0, 7.0, 7.0],
            volume=[1000.0] * 5,
            amount=[10_000.0, 10_000.0, 10_000.0, 7_000.0, 7_000.0],
            bar_status=["completed"] * 5,
        )
    )
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", frame)
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    value = candidate()
    value["config"].update(initial_cash=1000, stop_loss_pct=0.2, stop_loss_cooldown_days=2)
    version = dict(
        candidate=value,
        signature=signature(value),
        launch_data_date="2026-09-01",
        created_at="2026-09-01T16:00:00+00:00",
    )
    ref = adapter.stock_ref("", "SH", "600000")

    # 回放到 09-04（当日最低 7.0 跌破 8.0 的止损线）就停：只剩挂单，没有成交。
    trigger = replay_account(service, ref, dict(version, target_data_date="2026-09-04"))
    assert trigger["summary"]["as_of_date"] == "2026-09-04"
    held = trigger["summary"]["holding"]
    assert [row["code"] for row in held] == ["600000"]
    assert held[0]["pending_exit_reason"] == "止损"
    assert held[0]["pending_exit_risk_trigger"] == "stop_loss"
    assert held[0]["pending_exit_signal_date"] == "2026-09-04"
    assert held[0]["stop_loss_price"] == pytest.approx(8.0)
    assert held[0]["risk_level_as_of"] == "2026-09-04"
    assert held[0]["max_hold_days"] is None
    assert held[0]["take_profit_price"] is None
    assert trigger["summary"]["risk_exits"] == []
    assert trigger["checkpoint"]["cooldown_until"] == {}
    pending = trigger["checkpoint"]["pending_sells"]["SH600000"]
    assert pending["reason"] == "止损"
    assert pending["risk_trigger"] == "stop_loss"
    assert pending["cooldown_days"] == 2
    assert pending["signal_date"] == 20260904

    # 补上 09-05：开盘成交，冷却从这一根的 bar 序号起算。
    closed = replay_account(service, ref, version)
    assert closed["summary"]["holding"] == []
    sells = [row for row in closed["checkpoint"]["trades"] if row["direction"] == "SELL"]
    assert len(sells) == 1
    assert sells[0]["signal_date"] == "2026-09-04"
    assert sells[0]["date"] == "2026-09-05"
    assert sells[0]["price"] == 10.0
    assert sells[0]["risk_trigger"] == "stop_loss"
    assert sells[0]["cooldown_days"] == 2
    assert closed["summary"]["risk_exits"][0]["signal_date"] == "2026-09-04"
    # 成交日是第 5 根（下标 4），冷却 2 根 → 到 4 + 2 + 1 = 7 才解禁。
    assert closed["checkpoint"]["cooldown_until"] == {"SH600000": 7}


def test_held_position_keeps_its_buy_signal_unblocked(tmp_path):
    """持仓中标的的买入信号不算阻断：那只是不加仓，规则事实仍然有效。"""

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(2))
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    value = candidate()
    value["config"].update(initial_cash=1000, stop_loss_pct=None)
    version = dict(
        candidate=value,
        signature=signature(value),
        launch_data_date="2026-09-02",
        created_at="2026-09-02T16:00:00+00:00",
    )
    ref = adapter.stock_ref("", "SH", "600000")
    summary = replay_account(service, ref, version)["summary"]
    assert summary["holding"]
    assert summary["signal_buy"] is True
    assert summary["buy_blocked_reason"] is None


def test_snapshot_commit_rejects_archived_versions_and_keeps_last_good_on_failure(tmp_path):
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
    v = tracks.current_versions()[0]
    snap = {"summary": {"created_return": 0.2, "as_of_date": "2026-09-03"}, "checkpoint": {}}
    assert tracks.save_snapshot(v["version_id"], v["signature"], *encode_snapshot(snap))
    tracks.record_error(v["version_id"], "temporary error")
    assert tracks.snapshot(v["version_id"]) == snap
    pool.persist_worker_entry({"reset": True}, source_job_id="reset")
    assert not tracks.save_snapshot(v["version_id"], v["signature"], *encode_snapshot(snap))


@pytest.mark.parametrize(
    "settings",
    [
        {
            "stop_loss_mode": "atr",
            "stop_loss_pct": None,
            "stop_loss_atr_multiplier": 2,
            "stop_loss_cooldown_days": 2,
        },
        {"trailing_stop_pct": 0.15, "trailing_stop_cooldown_days": 2},
        {"take_profit_pct": 0.1, "take_profit_cooldown_days": 2, "execution": "next_close"},
    ],
)
def test_incremental_preserves_exit_state_and_pending_orders(tmp_path, settings):
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(2))
    adapter = StoreMarketDataAdapter(store)
    service = PortfolioBacktestService(adapter=adapter)
    value = candidate()
    value["config"].update(settings)
    version = dict(
        candidate=value,
        signature=signature(value),
        launch_data_date="2026-09-02",
        created_at="2026-09-02T16:00:00+00:00",
    )
    ref = adapter.stock_ref("", "SH", "600000")
    before = replay_account(service, ref, version)
    store.replace_local_bars("SH", "600000", "stock", bars(4))
    resumed = replay_account(service, ref, version, before)
    assert resumed["checkpoint"] == replay_account(service, ref, version)["checkpoint"]


def test_tracking_runner_batches_snapshots_and_falls_back_when_the_batch_fails(tmp_path):
    """扫描里的快照按批上报；整批被拒的那一只从 completed 退回 skipped。

    逐只写库实测 15.8 ms，4,409 只需要约 70 秒串行写库；批量上报让后端一个事务写完。
    这里钉住：一次扫描只发一批、被拒的条目计数不重复、批量通道失败时退回逐只写。
    """

    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    codes = ("600000", "600001", "600002")
    for code in codes:
        store.replace_local_bars("SH", code, "stock", bars(3))
    pool = StrategyPoolStore(store)
    for code in codes:
        pool.upsert_automatic(
            market="SH",
            code=code,
            name="test",
            annual_candidate=candidate(),
            sharpe_candidate=None,
            data_fingerprint="a",
            config_fingerprint="b",
            source_job_id="job",
        )
    tracks = PoolTrackingStore(store)

    def payload() -> dict:
        return {"objective": "annual_return", "as_of_date": "2026-09-03"}

    batches: list[list[str]] = []

    def batch_write(items):
        batches.append([item["version_id"] for item in items])
        results = []
        for index, item in enumerate(items):
            signature = "stale-signature" if index == 1 else item["signature"]
            results.append(
                {
                    "saved": tracks.save_snapshots(
                        [(item["version_id"], signature, item["snapshot_blob"], item["summary"])]
                    )[0]
                }
            )
        return results

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        payload(),
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=lambda item: (_ for _ in ()).throw(AssertionError("不该逐只写")),
        batch_writer=batch_write,
    )

    assert len(batches) == 1 and len(batches[0]) == 3
    assert result["completed_symbols"] == 2
    assert result["skipped_symbols"] == 1
    assert result["failed_symbols"] == 0
    rejected = batches[0][1]
    assert tracks.snapshot(rejected) is None
    saved = [tracks.snapshot(v) for v in batches[0] if v != rejected]
    assert all(item is not None for item in saved)

    # 批量通道整体失败：退回逐只写，结果一只能不少。
    # 先修正同一天的数据，让修订号变化，避免命中「行情没变就复用快照」的短路。
    corrected = bars(3)
    corrected.loc[2, ["close", "high", "low"]] = [16.0, 17.0, 13.0]
    for code in codes:
        store.replace_local_bars("SH", code, "stock", corrected)
    fallback: list[str] = []

    def broken_batch(_items):
        raise RuntimeError("backend hiccup")

    def write_one(item):
        fallback.append(item["version_id"])
        return {
            "saved": tracks.save_snapshots(
                [(item["version_id"], item["signature"], item["snapshot_blob"], item["summary"])]
            )[0]
        }

    def timed_out(_items):
        raise TransientWorkerApiError("backend timeout")

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        payload(),
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write_one,
        batch_writer=timed_out,
    )
    assert fallback == []
    assert result["skipped_symbols"] == 3

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        payload(),
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write_one,
        batch_writer=broken_batch,
    )
    assert len(fallback) == 3
    assert result["completed_symbols"] == 3
    assert result["skipped_symbols"] == 0
