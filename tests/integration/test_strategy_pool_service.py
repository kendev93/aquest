from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.models import StockRef
from aquest.market_data.store import MarketDataStore
from aquest.strategy_pool import service as pool_service
from aquest.strategy_pool.resources import env_positive_int
from aquest.strategy_pool.service import (
    MIN_RESEARCH_BARS,
    RESEARCH_WARMUP_BARS,
    MarketStrategyPoolService,
)
from aquest.strategy_pool.store import StrategyPoolStore
from tests.integration.strategy_pool_service_support import (
    FakeIndividualResearchService,
    FakePortfolioBacktestService,
    _bars,
)


def test_full_pool_research_splits_each_symbol_and_saves_each_symbol_incrementally(
    tmp_path,
) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    store.replace_local_bars("SZ", "000001", "stock", _bars("2020-01-11", 50))
    adapter = StoreMarketDataAdapter(store)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    pool_store.set_manual_override(
        "SH",
        "600000",
        "annual_return",
        {
            "candidate_id": "kept-manual",
            "buy_rule": {"signals": ["technical.macd"]},
            "sell_rule": {"signals": ["technical.rsi14"]},
            "config": {"stop_loss_pct": 0.1},
            "metrics": {
                "validation": {
                    "annual_return": 0.18,
                    "sharpe": 0.9,
                    "max_drawdown": -0.2,
                }
            },
        },
    )
    individual = FakeIndividualResearchService()
    portfolio = FakePortfolioBacktestService()
    service = MarketStrategyPoolService(
        store=store,
        adapter=adapter,
        individual_service=individual,
        pool_store=pool_store,
        portfolio_service=portfolio,
    )

    result = service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="batch-1",
        entry_writer=lambda item: pool_store.persist_worker_entry(item, source_job_id="batch-1"),
    )

    first = pool_store.get("SH", "600000")
    second = pool_store.get("SZ", "000001")
    assert result["completed_symbols"] == 2
    # 研究窗口 = 标的自身数据的首末根（夹具的日距是自适应的，不硬编码日期）。
    spans = {
        f"{item.market}{item.code}": (item.first_date, item.last_date)
        for item in store.list_instruments(instrument_types=("stock",))
    }
    # 顺序由「上次研究时间」决定（见 test_pending_research_runs_oldest_first），
    # 这里只核每只标的都用了自己的首末根作为窗口。
    assert {(config.start_date, config.end_date) for config in individual.configs} == {
        spans["SH600000"],
        spans["SZ000001"],
    }
    assert all(config.split_windows is None for config in individual.configs)
    assert all(config.common_split_metadata is None for config in individual.configs)
    assert all(config.pool_replay_only for config in individual.configs)
    # 2016 年后上市的池内标的：前 268 根只作预热，预热后至少留一年样本。
    assert all(config.warmup_bars == 268 for config in individual.configs)
    assert all(config.min_research_bars == 244 for config in individual.configs)
    assert first["manual_overrides"]["annual_return"]["candidate_id"] == "kept-manual"
    assert first["automatic_candidates"]["annual_return"]["candidate_id"] == "candidate-600000"
    assert (
        first["automatic_candidates"]["annual_return"]["metrics"]["full_period"]["total_return"]
        == 0.31
    )
    assert first["automatic_candidates"]["sharpe"]["candidate_ref"] == "annual_return"
    split_metadata = first["automatic_candidates"]["annual_return"]["split_metadata"]
    assert split_metadata["observed_windows"]["train"]["start_date"] == "2020-01-01"
    second_split = second["automatic_candidates"]["annual_return"]["split_metadata"]
    assert second_split["observed_windows"]["train"]["start_date"] == "2020-01-11"
    assert first["benchmark"]["validation"]["total_return"] > 0
    assert first["benchmark"]["holdout"]["total_return"] > 0
    assert second["source_job_id"] == "batch-1"
    assert "holdout_portfolios" not in result
    assert portfolio.configs == []

    with store._connect() as connection:
        connection.execute(
            "UPDATE strategy_pool_entries SET benchmark_json = NULL "
            "WHERE market = 'SH' AND code = '600000'"
        )

    resumed = service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="batch-2",
        entry_writer=lambda item: pool_store.persist_worker_entry(item, source_job_id="batch-2"),
    )

    assert resumed["skipped_symbols"] == 2
    assert len(individual.configs) == 2
    assert pool_store.get("SH", "600000")["benchmark"]["validation"]["total_return"] > 0

    with store._connect() as connection:
        connection.execute(
            "UPDATE strategy_pool_entries SET benchmark_json = NULL "
            "WHERE market = 'SH' AND code = '600000'"
        )
    single = service.run(
        {"mode": "single", "market": "SH", "code": "600000", "risk_trials": 1_000},
        job_id="single-rerun",
        entry_writer=lambda item: pool_store.persist_worker_entry(
            item,
            source_job_id="single-rerun",
        ),
    )
    assert single["single_candidate"]["benchmark"]["validation"]["total_return"] > 0
    assert single["single_candidate"]["saved_to_pool"] is True
    assert individual.configs[-1].split_windows is None
    assert individual.configs[-1].pool_replay_only is False
    refreshed = pool_store.get("SH", "600000")
    assert refreshed["benchmark"]["validation"]["total_return"] > 0
    assert refreshed["source_job_id"] == "single-rerun"
    assert refreshed["automatic_candidates"]["annual_return"]["candidate_id"] == "candidate-600000"
    assert refreshed["manual_overrides"]["annual_return"]["candidate_id"] == "kept-manual"


def test_late_listed_entries_warm_up_from_their_own_bars_and_invalidate_old_windows(
    tmp_path,
) -> None:
    """每只标的都按自己的 268 根预热，口径不再分老票新票。

    老票在 2016-01-01 之前只有 2015 年那 244 个交易日，凑不满 268，缺的部分由研究
    起点后移来补（2026-10-23 用户决策）。存量条目的一次性失效改用算法版本整体升一位，
    不再给 2016 后上市的标的单独挂指纹后缀。
    """

    store = MarketDataStore(tmp_path / "warmup-window-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2015-01-01", 40))
    store.replace_local_bars("SZ", "000001", "stock", _bars("2020-01-01", 40))
    adapter = StoreMarketDataAdapter(store)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    individual = FakeIndividualResearchService()
    service = MarketStrategyPoolService(
        store=store,
        adapter=adapter,
        individual_service=individual,
        pool_store=pool_store,
        portfolio_service=FakePortfolioBacktestService(),
    )

    def persist(entry):
        pool_store.persist_worker_entry(entry, source_job_id=str(entry["source_job_id"]))

    payload = {"mode": "full", "risk_trials": 1_000, "horizon": 5}
    service.run(payload, job_id="warmup-first", entry_writer=persist)

    {config.code: config for config in individual.configs}
    # 两只拿到的预热与样本要求完全一样，不再按上市日分支。
    assert {config.warmup_bars for config in individual.configs} == {RESEARCH_WARMUP_BARS}
    assert {config.min_research_bars for config in individual.configs} == {MIN_RESEARCH_BARS}
    old = pool_store.get("SH", "600000")
    late = pool_store.get("SZ", "000001")
    assert old["config_fingerprint"] == late["config_fingerprint"]

    # 模拟口径升级前落库的条目：指纹是旧值，下一轮必须重研；另一只照常复用。
    with store._connect() as connection:
        connection.execute(
            "UPDATE strategy_pool_entries SET config_fingerprint = ? "
            "WHERE market = 'SZ' AND code = '000001'",
            ["stale-window-fingerprint"],
        )

    second = service.run(payload, job_id="warmup-second", entry_writer=persist)
    # 两只都留在队列里：600000 是要补全区间指标的欠账（假研究服务没写那一段），
    # 补完算跳过、不重新寻优；只有指纹过期的 000001 真去研究。
    assert second["total_symbols"] == 2
    assert second["skipped_symbols"] == 1
    assert len(individual.configs) == 3
    assert individual.configs[-1].code == "000001"
    assert individual.configs[-1].warmup_bars == RESEARCH_WARMUP_BARS
    refreshed = pool_store.get("SZ", "000001")
    assert refreshed["config_fingerprint"] == old["config_fingerprint"]


def test_full_period_replay_uses_the_effective_warmup_start(tmp_path) -> None:
    """研究服务后移了起点后，池里的全区间回测不能又回到上市首日。"""

    store = MarketDataStore(tmp_path / "warmup-full-period-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    adapter = StoreMarketDataAdapter(store)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()

    class WarmStartFake(FakeIndividualResearchService):
        def run(self, config, progress_callback=None, abort_check=None):
            result = super().run(config, progress_callback, abort_check)
            result["start_date"] = (config.start_date + timedelta(days=500)).isoformat()
            return result

    individual = WarmStartFake()
    service = MarketStrategyPoolService(
        store=store,
        adapter=adapter,
        individual_service=individual,
        pool_store=pool_store,
        portfolio_service=FakePortfolioBacktestService(),
    )
    service.run(
        {"mode": "full", "risk_trials": 1_000, "horizon": 5},
        job_id="warmup-full-period",
        entry_writer=lambda item: pool_store.persist_worker_entry(
            item,
            source_job_id="warmup-full-period",
        ),
    )

    assert individual.full_period_ranges
    assert individual.full_period_ranges[0][0] == individual.configs[0].start_date + timedelta(
        days=500
    )


def test_recheck_is_eligible_at_shanghai_midnight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQUEST_POOL_NO_STRATEGY_RECHECK_DAYS", "3")
    # 周一 23:00 北京时间完成，周四 00:00 到期。
    prior = ("market-v1", "config-v1", "no_strategy", False, datetime(2026, 10, 5, 15))
    for now, reusable in [
        (datetime(2026, 10, 7, 15, 59), True),
        (datetime(2026, 10, 7, 16), False),
        (datetime(2026, 10, 11, 0), False),
    ]:
        assert MarketStrategyPoolService._can_reuse(prior, "config-v1", now=now) is reusable


def test_no_strategy_entry_is_reused_until_recheck_window_elapses() -> None:
    """「没有策略」窗口内复用、到期重查；配置一变立即作废。"""

    now = datetime(2026, 10, 8, 12, 0, 0)
    fresh = ("market-v1", "config-v1", "no_strategy", False, datetime(2026, 10, 8))
    stale = ("market-v1", "config-v1", "no_strategy", False, datetime(2026, 8, 8))

    assert MarketStrategyPoolService._can_reuse(fresh, "config-v1", now=now)
    assert not MarketStrategyPoolService._can_reuse(stale, "config-v1", now=now)
    assert not MarketStrategyPoolService._can_reuse(fresh, "config-v2", now=now)
    # 行情指纹变了也不影响：复用只看「上次结论 + 结论的新鲜度」。
    assert MarketStrategyPoolService._can_reuse(
        ("market-v2", "config-v1", "ready", True, now),
        "config-v1",
        now=now,
    )


def test_only_selected_strategies_and_fresh_no_strategy_are_reused() -> None:
    now = datetime(2026, 10, 8, 12, 0, 0)
    prior = ("market-v1", "config-v1", "insufficient_history", False, now)

    assert not MarketStrategyPoolService._can_reuse(prior, "config-v1", now=now)
    assert not MarketStrategyPoolService._can_reuse(prior, "config-v2", now=now)
    assert not MarketStrategyPoolService._can_reuse(
        ("market-v1", "config-v1", "failed", False, now),
        "config-v1",
        now=now,
    )
    assert MarketStrategyPoolService._can_reuse(
        ("market-v1", "config-v1", "no_strategy", False, now),
        "config-v1",
        now=now,
    )
    assert MarketStrategyPoolService._can_reuse(
        ("market-v1", "config-v1", "ready", False, now),
        "config-v1",
        now=now,
    )
    assert MarketStrategyPoolService._can_reuse(
        ("market-v1", "config-v1", "partial", False, now),
        "config-v1",
        now=now,
    )


def test_weak_judgment_follows_fresh_metrics_and_needs_confirmation() -> None:
    """判定用「回放到最新收盘」的口径，但要连续几天成立才排进重研队列。

    研究时的指标是好的（30 笔、跑赢基准），最新口径已跌破基准：按新口径判弱；
    只弱两天不排队（避免一天的波动把老条目翻进重研），弱满 5 天才排队。
    """

    now = datetime(2026, 10, 27, 12, 0, 0)
    stale = ("market-v1", "config-v1", "ready", True, datetime(2026, 9, 1))
    entry = {
        "automatic_candidates": {
            "annual_return": {
                "metrics": {"full_period": {"closed_trades": 30, "total_return": 0.8}}
            },
            "sharpe": {"candidate_ref": "annual_return"},
        },
        "benchmark": {"full_period": {"total_return": 0.5}},
    }

    def summary(weak_since: str | None, weak_trading_days: int | None = None) -> dict:
        return {
            "as_of_date": "2026-10-27",
            "full_period": {
                "as_of_date": "2026-10-27",
                "closed_trades": 30,
                "total_return": 0.1,
            },
            "benchmark": {"full_period": {"total_return": 0.5}},
            "weak_since": weak_since,
            "weak_trading_days": weak_trading_days,
        }

    two_days = {"annual_return": summary("2026-10-25", 2)}
    five_days = {"annual_return": summary("2026-10-21", 5)}
    # 自然日已经过 6 天、但实际只走了 3 个交易日：按交易日口径不能凑成 5 天。
    weekend_skew = {"annual_return": summary("2026-10-21", 3)}
    # 老快照没有交易日计数：退回自然日差，保持升级前的行为。
    legacy_five_days = {"annual_return": summary("2026-10-21")}

    assert not MarketStrategyPoolService._research_recheck_due(entry, stale, two_days, now=now)
    assert not MarketStrategyPoolService._research_recheck_due(entry, stale, weekend_skew, now=now)
    assert MarketStrategyPoolService._research_recheck_due(entry, stale, five_days, now=now)
    assert MarketStrategyPoolService._research_recheck_due(entry, stale, legacy_five_days, now=now)
    # 没有最新口径（升级前的老快照）时按老行为：研究口径不弱，就不排队。
    assert not MarketStrategyPoolService._research_recheck_due(entry, stale, None, now=now)


def test_weak_ready_entry_is_researched_again_after_recheck_window() -> None:
    """弱策略（样本不足 / 跑输基准）到期重查：节奏与 no_strategy 一致（2026-10-09）。

    只看自动候选——手工覆盖是用户自己的决定，重新寻优不会替换它。
    """

    now = datetime(2026, 10, 9, 12, 0, 0)
    stale = ("market-v1", "config-v1", "ready", True, datetime(2026, 8, 1))
    recent = ("market-v1", "config-v1", "ready", True, datetime(2026, 10, 5))

    def entry(closed_trades: float, total_return: float, benchmark: float = 0.5) -> dict:
        return {
            "automatic_candidates": {
                "annual_return": {
                    "metrics": {
                        "full_period": {
                            "closed_trades": closed_trades,
                            "total_return": total_return,
                        }
                    }
                },
                "sharpe": {"candidate_ref": "annual_return"},
            },
            "benchmark": {"full_period": {"total_return": benchmark}},
        }

    weak = entry(5, 0.9)
    loser = entry(50, 0.1)
    strong = entry(50, 0.9)

    assert MarketStrategyPoolService._research_recheck_due(weak, stale, now=now)
    assert MarketStrategyPoolService._research_recheck_due(loser, stale, now=now)
    assert not MarketStrategyPoolService._research_recheck_due(strong, stale, now=now)
    # 重查窗口（默认 7 天）内不重查；条目缺失 / 时间戳缺失不强制重查（保持原复用行为）
    assert not MarketStrategyPoolService._research_recheck_due(weak, recent, now=now)
    assert not MarketStrategyPoolService._research_recheck_due(None, stale, now=now)
    assert not MarketStrategyPoolService._research_recheck_due(
        weak, ("market-v1", "config-v1", "ready", True, None), now=now
    )
    # 缺基准只判样本；candidate_ref 指向的目标缺失时无从判定
    assert MarketStrategyPoolService._research_recheck_due(
        {
            "automatic_candidates": {
                "annual_return": {"metrics": {"full_period": {"closed_trades": 5}}}
            },
            "benchmark": None,
        },
        stale,
        now=now,
    )
    assert not MarketStrategyPoolService._research_recheck_due(
        {
            "automatic_candidates": {
                "annual_return": None,
                "sharpe": {"candidate_ref": "annual_return"},
            },
            "benchmark": {"full_period": {"total_return": 0.5}},
        },
        stale,
        now=now,
    )


def test_full_research_prescan_keeps_recheck_due_ready_entry_in_queue(tmp_path) -> None:
    """预扫描与提交循环的重查判定必须同口径（2026-10-13 修复）。

    弱策略到期的 ready 条目若被预扫描当成纯复用剔掉，提交循环里的重查分支
    就永远轮不到——这里端到端验证它会重新寻优，且进度总数把它计入队列。
    """

    store = MarketDataStore(tmp_path / "recheck-prescan-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    adapter = StoreMarketDataAdapter(store)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    individual = FakeIndividualResearchService()
    service = MarketStrategyPoolService(
        store=store,
        adapter=adapter,
        individual_service=individual,
        pool_store=pool_store,
        portfolio_service=FakePortfolioBacktestService(),
    )

    def persist(entry):
        pool_store.persist_worker_entry(entry, source_job_id=str(entry["source_job_id"]))

    first = service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="recheck-first",
        entry_writer=persist,
    )
    assert first["total_symbols"] == 1
    assert len(individual.configs) == 1

    # 把全区间指标改成「样本不足」（平仓交易 5 笔 < 20）制造弱策略，
    # 再把 updated_at 回拨到弱策略重查窗口（7 天）之外。
    entry = pool_store.get("SH", "600000")
    annual = dict(entry["automatic_candidates"]["annual_return"])
    annual_metrics = dict(annual["metrics"])
    annual_metrics["full_period"] = {"closed_trades": 5, "total_return": 0.9}
    annual["metrics"] = annual_metrics
    pool_store.upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate=annual,
        sharpe_candidate=entry["automatic_candidates"]["sharpe"],
        data_fingerprint=entry["data_fingerprint"],
        market_fingerprint=entry["market_fingerprint"],
        config_fingerprint=entry["config_fingerprint"],
        source_job_id="recheck-weak",
        benchmark=entry["benchmark"],
    )
    aged = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
    with store._connect() as connection:
        connection.execute(
            "UPDATE strategy_pool_entries SET updated_at = ? "
            "WHERE market = 'SH' AND code = '600000'",
            [aged],
        )

    second = service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="recheck-second",
        entry_writer=persist,
    )

    # 预扫描没有把它剔掉：仍计入任务总数并重新寻优，而不是纯复用。
    assert second["total_symbols"] == 1
    assert second["skipped_symbols"] == 0
    assert len(individual.configs) == 2


def test_weak_strategy_re_research_keeps_old_candidate_when_new_result_is_empty(
    tmp_path,
) -> None:
    """弱策略重研没有选出候选时，保留旧候选而不是把条目变成 no_strategy。"""

    class EmptyOnRecheckService(FakeIndividualResearchService):
        def __init__(self) -> None:
            super().__init__()
            self.runs = 0

        def run(self, config, progress_callback=None, abort_check=None):
            self.runs += 1
            result = super().run(config, progress_callback, abort_check)
            if self.runs >= 2:
                result["results_by_return"] = []
                result["results_by_sharpe"] = []
            return result

    store = MarketDataStore(tmp_path / "recheck-keep-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    adapter = StoreMarketDataAdapter(store)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    individual = EmptyOnRecheckService()
    service = MarketStrategyPoolService(
        store=store,
        adapter=adapter,
        individual_service=individual,
        pool_store=pool_store,
        portfolio_service=FakePortfolioBacktestService(),
    )

    def persist(entry):
        pool_store.persist_worker_entry(entry, source_job_id=str(entry["source_job_id"]))

    first = service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="keep-first",
        entry_writer=persist,
    )
    assert first["total_symbols"] == 1
    entry = pool_store.get("SH", "600000")
    original = entry["automatic_candidates"]["annual_return"]

    # 制造弱策略（全区间平仓 5 笔 < 20），并把上次研究时间回拨到 7 天之外。
    annual = dict(original)
    annual_metrics = dict(annual["metrics"])
    annual_metrics["full_period"] = {"closed_trades": 5, "total_return": 0.9}
    annual["metrics"] = annual_metrics
    pool_store.upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate=annual,
        sharpe_candidate=entry["automatic_candidates"]["sharpe"],
        data_fingerprint=entry["data_fingerprint"],
        market_fingerprint=entry["market_fingerprint"],
        config_fingerprint=entry["config_fingerprint"],
        source_job_id="keep-weak",
        benchmark=entry["benchmark"],
    )
    aged = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
    with store._connect() as connection:
        connection.execute(
            "UPDATE strategy_pool_entries SET updated_at = ? "
            "WHERE market = 'SH' AND code = '600000'",
            [aged],
        )

    second = service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="keep-second",
        entry_writer=persist,
    )
    assert second["total_symbols"] == 1
    assert len(individual.configs) == 2
    kept = pool_store.get("SH", "600000")
    assert kept["status"] == "ready"
    assert kept["automatic_candidates"]["annual_return"]["candidate_id"] == original["candidate_id"]


def test_recheck_days_env_override(monkeypatch) -> None:
    """重查周期可配置；未设置或非法值回落到默认值。"""

    for name, default in (
        ("AQUEST_POOL_NO_STRATEGY_RECHECK_DAYS", 7),
        ("AQUEST_POOL_WEAK_RECHECK_DAYS", 7),
    ):
        assert env_positive_int(name, default) == default
        monkeypatch.setenv(name, "3")
        assert env_positive_int(name, default) == 3
        for invalid in ("0", "-1", "abc"):
            monkeypatch.setenv(name, invalid)
            assert env_positive_int(name, default) == default


def test_pending_research_runs_oldest_first() -> None:
    """待研究队列按上次研究时间升序：跑不完的那天也先补齐最久没看的标的。"""

    def ref(code: str) -> StockRef:
        return StockRef(market="SH", code=code, path=Path("sh") / f"{code}.day")

    refs = [ref("600001"), ref("600002"), ref("600003"), ref("600004")]
    prior = {
        ("SH", "600001"): ("m", "c", "no_strategy", True, datetime(2026, 11, 9)),
        ("SH", "600002"): ("m", "c", "no_strategy", True, datetime(2026, 11, 1)),
        # 600003 没有历史条目：按最久没研究处理，排在最前
        ("SH", "600004"): ("m", "c", "no_strategy", True, datetime(2026, 11, 5)),
    }

    ordered = pool_service._sort_pending_oldest_first(refs, prior)

    assert [item.code for item in ordered] == ["600003", "600002", "600004", "600001"]


def test_post_launch_degradation_triggers_re_research() -> None:
    """上线后衰减会触发重新寻优（2026-10-09 用户决策）；策略年龄不单独触发。"""

    now = datetime(2026, 10, 9, 12, 0, 0)
    strong_entry = {
        "automatic_candidates": {
            "annual_return": {
                "metrics": {"full_period": {"closed_trades": 50, "total_return": 0.9}}
            }
        },
        "benchmark": {"full_period": {"total_return": 0.5}},
    }

    # 年龄不再单独触发重研：再老的结论只要表现健康、没有衰减，就继续复用。
    historic = ("market-v1", "config-v1", "ready", True, datetime(2025, 1, 1))
    fresh = ("market-v1", "config-v1", "ready", True, datetime(2026, 8, 1))
    assert not MarketStrategyPoolService._research_recheck_due(strong_entry, historic, now=now)
    assert not MarketStrategyPoolService._research_recheck_due(strong_entry, fresh, now=now)

    # 上线后衰减：满 60 个交易日且上线后跑输同窗口基准 10% 以上；三个条件
    # （窗口天数 / 收益 / 基准）任一缺失或未达标都不触发
    degraded = {
        "post_launch_days": 70,
        "post_launch_return": -0.05,
        "post_launch_benchmark_return": 0.15,
    }
    healthy = {
        "post_launch_days": 70,
        "post_launch_return": 0.2,
        "post_launch_benchmark_return": 0.15,
    }
    too_short = {
        "post_launch_days": 30,
        "post_launch_return": -0.05,
        "post_launch_benchmark_return": 0.15,
    }
    legacy_snapshot = {"post_launch_days": 70, "post_launch_return": -0.05}
    recent_degraded = {
        "recent_days": 60,
        "recent_return": -0.05,
        "recent_benchmark_return": 0.15,
    }
    recent_healthy = {
        "recent_days": 60,
        "recent_return": 0.2,
        "recent_benchmark_return": 0.15,
    }
    recent_too_short = {
        "recent_days": 30,
        "recent_return": -0.05,
        "recent_benchmark_return": 0.15,
    }
    # 重研后同签名候选会保留原上线日，衰减结论不会自己消失；21 天内不再排队。
    just_researched = ("market-v1", "config-v1", "ready", True, datetime(2026, 10, 8, 12, 0, 0))
    cooldown_elapsed = ("market-v1", "config-v1", "ready", True, datetime(2026, 9, 18, 12, 0, 0))

    assert MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        fresh,
        {"annual_return": degraded, "sharpe": {}},
        now=now,
    )
    assert MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        cooldown_elapsed,
        {"annual_return": degraded, "sharpe": {}},
        now=now,
    )
    assert not MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        just_researched,
        {"annual_return": degraded, "sharpe": {}},
        now=now,
    )
    # 滚动窗口：上线以来累计仍健康，但最近 60 个交易日跑输 20%，也要重研。
    assert MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        fresh,
        {"annual_return": recent_degraded, "sharpe": {}},
        now=now,
    )
    assert not MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        just_researched,
        {"annual_return": recent_degraded, "sharpe": {}},
        now=now,
    )
    # 弱策略未满重查窗口时，也不能借“衰减”这条触发绕过确认周期。
    weak_entry = {
        "automatic_candidates": {
            "annual_return": {"metrics": {"full_period": {"closed_trades": 5, "total_return": 0.1}}}
        },
        "benchmark": {"full_period": {"total_return": 0.5}},
    }
    assert not MarketStrategyPoolService._research_recheck_due(
        weak_entry,
        just_researched,
        {"annual_return": degraded, "sharpe": {}},
        now=now,
    )
    assert not MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        fresh,
        {"annual_return": recent_healthy, "sharpe": {}},
        now=now,
    )
    assert not MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        fresh,
        {"annual_return": recent_too_short, "sharpe": {}},
        now=now,
    )
    assert not MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        fresh,
        {"annual_return": healthy, "sharpe": {}},
        now=now,
    )
    assert not MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        fresh,
        {"annual_return": too_short, "sharpe": {}},
        now=now,
    )
    # 老快照没有上线后基准字段：衰减判定不生效，保持复用
    assert not MarketStrategyPoolService._research_recheck_due(
        strong_entry,
        fresh,
        {"annual_return": legacy_snapshot, "sharpe": {}},
        now=now,
    )
