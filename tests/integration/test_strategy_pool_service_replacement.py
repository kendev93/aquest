from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import numpy as np
import pandas as pd

from aquest.individual_research.service import InsufficientResearchHistoryError
from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.models import StockRef
from aquest.market_data.store import MarketDataStore
from aquest.screening.rules import RuleGroup
from aquest.strategy_pool import service as pool_service
from aquest.strategy_pool.resources import GiB, MemoryStatus
from aquest.strategy_pool.service import (
    MIN_LISTING_HISTORY_DAYS,
    MarketStrategyPoolService,
)
from aquest.strategy_pool.store import StrategyPoolStore
from tests.integration.strategy_pool_service_support import (
    FakeIndividualResearchService,
    FakePortfolioBacktestService,
    _automatic_candidate,
    _bars,
    _young_bars,
)


def test_re_research_keeps_old_candidates_when_new_result_is_empty() -> None:
    """重研没有选出候选时，旧候选不能被覆盖掉（否则会从 ready 掉成 no_strategy）。"""

    previous = {
        "automatic_candidates": {
            "annual_return": _automatic_candidate("old-annual", 0.2, 1.2, 0.08),
            "sharpe": {"candidate_ref": "annual_return", "candidate_id": "old-annual"},
        }
    }
    merged = pool_service._keep_better_automatic_candidates(
        {"annual_candidate": None, "sharpe_candidate": None, "benchmark": {"v": 1}},
        previous,
    )
    assert merged["annual_candidate"]["candidate_id"] == "old-annual"
    assert merged["sharpe_candidate"]["candidate_id"] == "old-annual"
    assert merged["benchmark"] == {"v": 1}


def test_re_research_keeps_old_candidate_when_new_result_is_clearly_worse() -> None:
    """新候选验证段/留出段明显变差时保留旧候选；小幅波动仍接受新结果。"""

    previous = {
        "automatic_candidates": {
            "annual_return": _automatic_candidate("old", 0.20, 1.2, 0.08),
            "sharpe": None,
        }
    }
    clearly_worse = _automatic_candidate("new-worse", 0.10, 0.8, -0.05)
    merged = pool_service._keep_better_automatic_candidates(
        {"annual_candidate": clearly_worse, "sharpe_candidate": None, "benchmark": {}},
        previous,
    )
    assert merged["annual_candidate"]["candidate_id"] == "old"

    slightly_lower = _automatic_candidate("new-close", 0.18, 1.1, 0.06)
    merged = pool_service._keep_better_automatic_candidates(
        {"annual_candidate": slightly_lower, "sharpe_candidate": None, "benchmark": {}},
        previous,
    )
    assert merged["annual_candidate"]["candidate_id"] == "new-close"


def test_re_research_accepts_new_candidate_when_it_is_better() -> None:
    previous = {
        "automatic_candidates": {
            "annual_return": _automatic_candidate("old", 0.20, 1.2, 0.08),
            "sharpe": None,
        }
    }
    merged = pool_service._keep_better_automatic_candidates(
        {
            "annual_candidate": _automatic_candidate("new", 0.30, 1.6, 0.15),
            "sharpe_candidate": None,
            "benchmark": {},
        },
        previous,
    )
    assert merged["annual_candidate"]["candidate_id"] == "new"


def test_re_research_keeps_old_candidate_when_new_sample_is_insufficient() -> None:
    """新候选带「样本不足」徽章时不替换样本充分的老候选。"""

    old = _automatic_candidate("old", 0.20, 1.2, 0.08)
    old["quality"] = {"badges": ["样本较充分"], "sample_adequate": True}
    new = _automatic_candidate("new", 0.30, 1.6, 0.15)
    new["quality"] = {"badges": ["样本不足"], "sample_adequate": False}
    previous = {"automatic_candidates": {"annual_return": old, "sharpe": None}}
    merged = pool_service._keep_better_automatic_candidates(
        {"annual_candidate": new, "sharpe_candidate": None, "benchmark": {}},
        previous,
    )
    assert merged["annual_candidate"]["candidate_id"] == "old"

    # 老策略自己也样本不足时不能锁死：新候选照常替换，等它后续重跑补样本。
    old["quality"] = {"badges": ["样本不足"], "sample_adequate": False}
    merged = pool_service._keep_better_automatic_candidates(
        {"annual_candidate": new, "sharpe_candidate": None, "benchmark": {}},
        previous,
    )
    assert merged["annual_candidate"]["candidate_id"] == "new"


def test_re_research_sample_gate_falls_back_to_trade_counts() -> None:
    """没有徽章的老数据：验证段或留出段笔数不够同样算样本不足。"""

    def candidate(
        candidate_id: str, validation_trades: int, holdout_trades: int, score: float
    ) -> dict[str, object]:
        return {
            "candidate_id": candidate_id,
            "candidate_hash": candidate_id,
            "replayable": True,
            "metrics": {
                "validation": {"annual_return": score, "closed_trades": validation_trades},
                "holdout": {"total_return": 0.1, "closed_trades": holdout_trades},
            },
        }

    previous = {
        "automatic_candidates": {
            "annual_return": candidate("old", 20, 8, 0.2),
            "sharpe": None,
        }
    }
    merged = pool_service._keep_better_automatic_candidates(
        {
            "annual_candidate": candidate("new", 9, 1, 0.3),
            "sharpe_candidate": None,
            "benchmark": {},
        },
        previous,
    )
    assert merged["annual_candidate"]["candidate_id"] == "old"


def test_full_research_defers_insufficient_history_to_a_scheduled_date(tmp_path) -> None:
    """历史样本不足不再每天占位：未满两年的排到「首日 + 730 天」，其余每 30 天重查。

    2026-10-19 实测一轮 80 只的增量队列里 59 只是这么被反复重查的（全是上市未满一年），
    进度条 100% 而「已完成」只有几十，用户以为任务没干活。
    """

    store = MarketDataStore(tmp_path / "insufficient-history-db")
    # 老标的：上市跨度已经够两年，研究却仍切不出三段 → 走 30 天节奏。
    bars = _bars("2015-01-01", 40)
    store.replace_local_bars("SH", "600000", "stock", bars)
    # 新标的：首根日线起不满两年（268 根预热 + 一年样本）→ 能算出确切的重算日子。
    store.replace_local_bars("SZ", "000001", "stock", _young_bars("2021-01-01", 60))
    adapter = StoreMarketDataAdapter(store)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()

    class InsufficientIndividualResearchService:
        calls = 0

        def run(self, _config, _progress_callback=None, _abort_check=None):
            self.calls += 1
            raise InsufficientResearchHistoryError(f"data-{self.calls}", {})

    individual = InsufficientIndividualResearchService()
    service = MarketStrategyPoolService(
        store=store,
        adapter=adapter,
        individual_service=individual,
        pool_store=pool_store,
    )

    def writer(item):
        pool_store.persist_worker_entry(
            item,
            source_job_id=str(item.get("source_job_id") or "job"),
        )

    progress: list[dict[str, object]] = []
    first = service.run(
        {"mode": "full", "risk_trials": 1_000},
        job_id="first",
        entry_writer=writer,
        progress_callback=lambda _index, _total, _phase, metadata: progress.append(
            dict(metadata or {})
        ),
    )
    second = service.run(
        {"mode": "full", "risk_trials": 1_000},
        job_id="second",
        entry_writer=writer,
    )

    item = pool_store.get("SH", "600000")
    young = pool_store.get("SZ", "000001")
    assert first["failed_symbols"] == 0
    assert first["total_symbols"] == first["skipped_symbols"] == 2
    # 未满两年是政策闸，连研究都不该开始。
    assert individual.calls == 1
    assert item["status"] == "insufficient_history"
    assert young["status"] == "insufficient_history"
    assert item["data_fingerprint"] == "data-1"
    # 重算日子写在错误里：用户在详情里就能看到它哪天回来，不用自己算。
    assert "2023-01-01 起自动重算" in (young["last_error"] or "")
    # 进度元数据要单独报出这个数：它本来混在 skipped 里，摊不开的话进度条 100% 而
    # 「已完成」只有几十，看着就像任务没干活（2026-10-19 用户报告）。
    assert progress[-1]["insufficient_symbols"] == 2
    # 「已完成」按 completed − skipped 算，所以这里必须还是 0；摊开的那一项才是 2。
    assert progress[-1]["completed_symbols"] == progress[-1]["skipped_symbols"] == 2

    # 首轮没有排期：这两只都是真跑了研究才知道不足（一个当场被政策闸掉）。
    assert first["deferred_symbols"] == 0
    # 同一天再点增量：两只都排在未来，队列里一只都不剩。
    assert second["total_symbols"] == 0
    assert second["skipped_symbols"] == second["failed_symbols"] == 0
    assert individual.calls == 1
    assert item["data_fingerprint"] == "data-1"
    assert second["deferred_symbols"] == 2
    # 最早的那天就是用户能等到结果的日期：新股 2023-01-01，老标的要等 30 天节奏。
    assert second["next_eligible_date"] == "2023-01-01"

    estimate = service.estimate_incremental({"mode": "full", "risk_trials": 1_000})
    assert estimate["pending_symbols"] == 0
    assert estimate["deferred_symbols"] == 2
    # 排期出去的量单独算一项，不混进「可复用」：用户看到「待重算 0」时得知道
    # 这两只是哪天回来，而不是以为它们已经有策略了。
    assert estimate["reusable_symbols"] == 0
    assert (
        estimate["pending_symbols"] + estimate["reusable_symbols"] + estimate["deferred_symbols"]
        == estimate["universe_symbols"]
    )
    assert estimate["next_eligible_date"] == "2023-01-01"

    single_cached = service.run(
        {"mode": "single", "market": "SH", "code": "600000", "risk_trials": 1_000},
        job_id="single-cached",
        entry_writer=writer,
    )
    assert single_cached["single_candidate"]["status"] == "insufficient_history"
    assert single_cached["skipped_symbols"] == 1
    assert individual.calls == 1

    bars.loc[0, "close"] += 0.1
    bars.loc[0, "open"] += 0.1
    bars.loc[0, "high"] += 0.1
    bars.loc[0, "low"] += 0.1
    store.replace_local_bars("SH", "600000", "stock", bars)
    single = service.run(
        {"mode": "single", "market": "SH", "code": "600000", "risk_trials": 1_000},
        job_id="single-insufficient",
        entry_writer=writer,
    )
    assert single["single_candidate"]["status"] == "insufficient_history"
    assert single["single_candidate"]["saved_to_pool"] is True
    assert single["skipped_symbols"] == 1
    assert pool_store.get("SH", "600000")["status"] == "insufficient_history"
    # 显式单股重跑不受排期影响：用户点名要研究这只，当天就得重查。
    assert individual.calls == 2


def test_insufficient_deferral_dates_and_fallback_rhythm() -> None:
    """排期口径：算得出日期的用「首日 + 730 天」，算不出的按 30 天节奏回查。"""

    ref = StockRef(
        market="SH",
        code="600000",
        path=Path("SH600000"),
        first_date=date(2021, 1, 1),
    )
    now = datetime(2026, 10, 19, 12, 0)
    prior = ("market-1", "config-1", "insufficient_history", False, now)
    defer = MarketStrategyPoolService._insufficient_deferral

    assert MIN_LISTING_HISTORY_DAYS == 730
    # 排到首日 + 730 天（自身 268 根预热 + 244 根研究样本 ≈ 512 根），
    # 哪怕行情截至日还在那之前。
    assert defer(ref, prior, data_end=date(2022, 2, 9), now=now) == date(2023, 1, 1)
    # 攒满两年的当天就回队列：上次失败在两年之前，30 天节奏早就到期了。
    crossed = ("market-1", "config-1", "insufficient_history", False, datetime(2021, 1, 5))
    assert defer(ref, crossed, data_end=date(2023, 1, 1), now=now) is None
    # 历史够长却仍然不足（切不出三段）：没有确切日子可排，按 30 天节奏回查。
    old_bars = StockRef(
        market="SH", code="600000", path=Path("SH600000"), first_date=date(2015, 1, 1)
    )
    assert defer(old_bars, prior, data_end=date(2026, 10, 16), now=now) == date(2026, 11, 18)
    assert defer(old_bars, prior, data_end=date(2026, 10, 16), now=datetime(2026, 12, 1)) is None
    # 时间戳缺失时宁可重查一次：结论会被刷新进库，排期没有依据。
    no_stamp = ("market-1", "config-1", "insufficient_history", False, None)
    assert defer(old_bars, no_stamp, data_end=date(2026, 10, 16), now=now) is None
    # 排期只管历史样本不足；ready / no_strategy / failed 一律照常走各自判定。
    for status in ("ready", "partial", "no_strategy", "failed"):
        assert defer(ref, ("m", "c", status, True, now), data_end=date(2021, 2, 9), now=now) is None
    assert defer(ref, None, data_end=date(2021, 2, 9), now=now) is None
    # 首根日线读不到（新入库、目录里还没有）时按 30 天节奏，不假装排得出日期。
    no_first = StockRef(market="SH", code="600000", path=Path("SH600000"), first_date=None)
    assert defer(no_first, prior, data_end=date(2026, 10, 16), now=now) == date(2026, 11, 18)


def test_current_strategy_snapshot_includes_holds_beyond_five_portfolio_slots(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "strategy-holdings-db")
    adapter = StoreMarketDataAdapter(store)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    refs = [
        StockRef(
            market="SH",
            code=f"60000{index}",
            path=Path(),
            name=f"标的{index}",
        )
        for index in range(6)
    ]
    strategy_ids = [f"{ref.market}{ref.code}" for ref in refs]
    configs = []

    class HoldingPortfolio:
        def run(self, config, progress_callback=None, abort_check=None):
            del progress_callback, abort_check
            configs.append(config)
            holdings = [
                {
                    "market": ref.market,
                    "code": ref.code,
                    "name": ref.name,
                    "size": 100,
                    "entry_price": 10,
                    "unrealized_pnl_pct": 0.15,
                }
                for ref in refs
                if f"{ref.market}:{ref.code}" in config.codes
            ]
            return SimpleNamespace(
                current_state={"as_of": "2026-10-01", "holdings": holdings},
                trades=(),
                data_fingerprint="current-holdings",
            )

    service = MarketStrategyPoolService(
        store=store,
        adapter=adapter,
        individual_service=FakeIndividualResearchService(),
        pool_store=pool_store,
        portfolio_service=HoldingPortfolio(),
    )

    snapshot = service._current_strategy_snapshot(
        refs,
        {
            symbol: {
                "candidate_id": symbol,
                "buy_rule": RuleGroup(signals=("technical.macd",)),
                "sell_rule": RuleGroup(signals=("technical.rsi14",)),
            }
            for symbol in strategy_ids
        },
        {symbol: 1.0 for symbol in strategy_ids},
        start_date=date(2020, 1, 1),
        latest_date=date(2026, 10, 1),
        progress_callback=None,
        progress_index=0,
        progress_total=1,
        abort_check=None,
    )

    assert len(snapshot["holdings"]) == 6
    assert set(snapshot["holdings"][0]) == {
        "market",
        "code",
        "name",
        "status",
        "holding_return_pct",
    }
    assert snapshot["holdings"][0]["status"] == "held"
    assert snapshot["holdings"][0]["holding_return_pct"] == 0.15
    assert configs[0].max_positions == 6
    assert len(configs[0].codes) == 6


def test_full_reselection_skips_fresh_no_strategy_and_reruns_stale_ones(
    tmp_path, monkeypatch
) -> None:
    store = MarketDataStore(tmp_path / "no-strategy-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    adapter = StoreMarketDataAdapter(store)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()

    class NoStrategyService:
        def __init__(self) -> None:
            self.calls = 0

        def run(self, config, progress_callback=None, abort_check=None):
            del config, progress_callback, abort_check
            self.calls += 1
            return {
                "data_fingerprint": "same-bars",
                "results_by_return": [],
                "results_by_sharpe": [],
            }

    individual = NoStrategyService()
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
        {"mode": "full", "risk_trials": 1_000, "horizon": 5},
        job_id="no-strategy-first",
        entry_writer=persist,
    )
    second = service.run(
        {"mode": "full", "risk_trials": 1_000, "horizon": 5},
        job_id="no-strategy-second",
        entry_writer=persist,
    )

    assert first["failed_symbols"] == second["failed_symbols"] == 0
    # 刚跑完的 no_strategy 在重查窗口内：预过滤剔除，不计入任务总数，
    # 页面不再显示「0 / 5224」式的假工作量，也不会从浦发银行重新跑起。
    assert first["total_symbols"] == 1
    assert second["total_symbols"] == 0
    assert second["skipped_symbols"] == 1
    assert individual.calls == 1
    assert pool_store.get("SH", "600000")["status"] == "no_strategy"

    # 重查窗口归零（模拟时间流逝到下一个周期）：同一只票重新进入队列。
    monkeypatch.setattr("aquest.strategy_pool.research_queue.no_strategy_recheck_days", lambda: 0)
    third = service.run(
        {"mode": "full", "risk_trials": 1_000, "horizon": 5},
        job_id="no-strategy-third",
        entry_writer=persist,
    )
    assert third["total_symbols"] == 1
    assert third["skipped_symbols"] == 0
    assert individual.calls == 2
    assert pool_store.get("SH", "600000")["status"] == "no_strategy"


def test_full_research_defers_symbols_listed_less_than_two_years(tmp_path) -> None:
    """上市历史不满两年的标的不研究：268 根预热 + 一年样本都不足。

    年线级指标在短历史上整段是 NaN，训练/验证段也覆盖不了一个完整的市场
    周期——机械通过样本门槛选出的策略统计上不可信。落 insufficient_history
    （按首日 + 730 天排期），攒满两年后自动纳入，无需人工干预。
    """

    store = MarketDataStore(tmp_path / "young-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    # 新标的：60 根日线挤在最近两个月，首根到末根只有 59 天。
    young_start = (datetime.now().date() - timedelta(days=120)).isoformat()
    young_close = np.linspace(10.0, 12.0, 60)
    store.replace_local_bars(
        "SZ",
        "000001",
        "stock",
        pd.DataFrame(
            {
                "date": pd.date_range(young_start, periods=60, freq="D"),
                "open": young_close,
                "high": young_close + 0.2,
                "low": young_close - 0.2,
                "close": young_close,
                "volume": np.full(60, 5_000.0),
                "amount": young_close * 5_000,
                "bar_status": "completed",
            }
        ),
    )
    adapter = StoreMarketDataAdapter(store)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()

    class NoStrategyService:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def run(self, config, progress_callback=None, abort_check=None):
            del progress_callback, abort_check
            self.calls.append(f"{config.market}{config.code}")
            return {
                "data_fingerprint": "same-bars",
                "results_by_return": [],
                "results_by_sharpe": [],
            }

    individual = NoStrategyService()
    service = MarketStrategyPoolService(
        store=store,
        adapter=adapter,
        individual_service=individual,
        pool_store=pool_store,
        portfolio_service=FakePortfolioBacktestService(),
    )

    def persist(entry):
        pool_store.persist_worker_entry(entry, source_job_id=str(entry["source_job_id"]))

    result = service.run(
        {"mode": "full", "risk_trials": 1_000, "horizon": 5},
        job_id="young-symbol",
        entry_writer=persist,
    )

    assert result["failed_symbols"] == 0
    # 新股被挡在研究之外：只有老标的进了研究服务。
    assert individual.calls == ["SH600000"]
    assert pool_store.get("SH", "600000")["status"] == "no_strategy"
    young = pool_store.get("SZ", "000001")
    assert young["status"] == "insufficient_history"
    assert "上市历史不足" in (young["last_error"] or "")


def test_reselection_backfills_full_period_return_without_researching_cached_rules(
    tmp_path,
) -> None:
    store = MarketDataStore(tmp_path / "return-backfill-db")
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

    service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="initial-full-return",
        entry_writer=lambda item: pool_store.persist_worker_entry(
            item,
            source_job_id="initial-full-return",
        ),
    )
    entry = pool_store.get("SH", "600000")
    annual = dict(entry["automatic_candidates"]["annual_return"])
    annual_metrics = dict(annual["metrics"])
    annual_metrics.pop("full_period")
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
        source_job_id="legacy-without-full-return",
        benchmark=entry["benchmark"],
    )
    backfilled: list[dict[str, object]] = []

    result = service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="backfill-full-return",
        entry_writer=backfilled.append,
    )

    assert result["skipped_symbols"] == 1
    assert len(individual.configs) == 1
    assert backfilled[0]["annual_candidate"]["metrics"]["full_period"]["total_return"] == 0.31


def test_backfill_copies_full_period_metrics_to_a_shared_candidate(tmp_path) -> None:
    """两个目标选出同一个候选时，全区间指标只回放一次，也要复制给另一个目标。

    以前按 candidate_id 去重后直接跳过第二个目标：那个目标永远缺 full_period，增量预估
    就把它算作「待重算」，重跑多少次都清不掉（2026-10-28 实测 SH601515）。
    """

    store = MarketDataStore(tmp_path / "shared-candidate-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()

    class FakeWithHoldingDays(FakeIndividualResearchService):
        def full_period_metrics(self, candidate, start_date, end_date):  # noqa: ANN001, ANN201
            self.full_period_ranges.append((start_date, end_date))
            return {"total_return": 0.31, "annual_return": 0.11, "avg_holding_days": 12.0}

    individual = FakeWithHoldingDays()
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=individual,
        pool_store=pool_store,
        portfolio_service=FakePortfolioBacktestService(),
    )
    payload = {"mode": "full", "risk_trials": 3_000, "horizon": 5}
    service.run(
        payload,
        job_id="initial",
        entry_writer=lambda item: pool_store.persist_worker_entry(item, source_job_id="initial"),
    )

    entry = pool_store.get("SH", "600000")
    annual = dict(entry["automatic_candidates"]["annual_return"])
    # 线上形态：两个目标各自保存完整候选（不是引用），规则相同 → 同一个 candidate_hash。
    sharpe = {**annual, "objective": "sharpe"}
    for candidate in (annual, sharpe):
        metrics = dict(candidate["metrics"])
        metrics.pop("full_period")
        candidate["metrics"] = metrics
    pool_store.upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate=annual,
        sharpe_candidate=sharpe,
        data_fingerprint=entry["data_fingerprint"],
        market_fingerprint=entry["market_fingerprint"],
        config_fingerprint=entry["config_fingerprint"],
        source_job_id="legacy-without-full-period",
        benchmark=entry["benchmark"],
    )
    configs_before = len(individual.configs)
    ranges_before = len(individual.full_period_ranges)

    written: list[dict[str, object]] = []
    result = service.run(payload, job_id="backfill-shared", entry_writer=written.append)

    assert result["skipped_symbols"] == 1
    assert len(individual.configs) == configs_before
    # 同一个候选只回放一次，另一份直接复制。
    assert len(individual.full_period_ranges) == ranges_before + 1
    for objective in ("annual_candidate", "sharpe_candidate"):
        metrics = written[0][objective]["metrics"]["full_period"]
        assert metrics["total_return"] == 0.31
    pool_store.persist_worker_entry(written[0], source_job_id="backfill-shared")
    assert service._needs_full_period_backfill(pool_store.get("SH", "600000")) is False


def test_full_pool_research_runs_tickers_concurrently_when_memory_allows(
    tmp_path,
    monkeypatch,
) -> None:
    store = MarketDataStore(tmp_path / "parallel-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    store.replace_local_bars("SZ", "000001", "stock", _bars("2020-01-11", 50))
    adapter = StoreMarketDataAdapter(store)
    barrier = Barrier(2, timeout=5)
    monkeypatch.setattr("aquest.strategy_pool.research_run.POOL_RAMP_INTERVAL_SECONDS", 0.0)

    class ConcurrentFake:
        def run(self, config, progress_callback=None, abort_check=None):
            barrier.wait()
            candidate = {
                "candidate_id": config.code,
                "candidate_hash": config.code,
                "buy_rule": {"signals": ["technical.macd"]},
                "sell_rule": {"signals": ["technical.rsi14"]},
                "config": {},
                "metrics": {
                    "validation": {
                        "annual_return": 0.1,
                        "sharpe": 1.0,
                        "max_drawdown": -0.1,
                    }
                },
            }
            return {
                "market_fingerprint": f"bars-{config.code}",
                "results_by_return": [candidate],
                "results_by_sharpe": [candidate],
            }

    monkeypatch.setattr(
        "aquest.strategy_pool.research_run.memory_status",
        lambda: MemoryStatus(total_bytes=8 * GiB, available_bytes=8 * GiB, source="test"),
    )
    monkeypatch.setattr("aquest.strategy_pool.research_run.visible_cpu_count", lambda: 4)
    monkeypatch.setattr("aquest.strategy_pool.research_run.get_cpu_load_average_1m", lambda: 0.0)
    saved: list[dict[str, object]] = []
    service = MarketStrategyPoolService(
        store=store,
        adapter=adapter,
        individual_service=ConcurrentFake(),
        individual_service_factory=ConcurrentFake,
        max_pool_workers=8,
    )
    assert service._max_pool_workers == 8

    result = service.run(
        {"mode": "full", "risk_trials": 1_000, "horizon": 5},
        job_id="parallel-job",
        entry_writer=saved.append,
    )

    assert result["completed_symbols"] == 2
    assert len(saved) == 2
