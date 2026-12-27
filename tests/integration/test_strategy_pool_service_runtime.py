from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.models import StockRef
from aquest.market_data.store import MarketDataStore
from aquest.strategy_pool import service as pool_service
from aquest.strategy_pool.service import (
    MarketStrategyPoolService,
)
from aquest.strategy_pool.store import StrategyPoolStore
from tests.integration.strategy_pool_service_support import (
    FakeIndividualResearchService,
    FakePortfolioBacktestService,
    _bars,
    _busy_market_setup,
    _BusyMarketResearchService,
)


def test_rebuild_discards_old_pool_and_researches_unchanged_symbols(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    pool = StrategyPoolStore(store)
    individual = FakeIndividualResearchService()
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=individual,
        pool_store=pool,
    )

    def writer(entry):
        pool.persist_worker_entry(entry, source_job_id="new")

    service.run({"mode": "full"}, job_id="old", entry_writer=writer)
    pool.set_manual_override("SH", "600000", "annual_return", {"candidate_id": "old-manual"})
    pool.set_manual_override("SZ", "999999", "annual_return", {"candidate_id": "stale"})
    checkpoints = []

    def write(entry):
        checkpoints.append(entry)
        writer(entry)

    result = service.run({"mode": "full", "rebuild": True}, job_id="new", entry_writer=write)
    assert checkpoints[0] == {"reset": True}
    assert len(individual.configs) == 2
    assert result["skipped_symbols"] == 0
    assert pool.get("SZ", "999999") is None
    assert pool.get("SH", "600000")["manual_overrides"]["annual_return"] is None
    assert store.list_instruments()


def test_cancelled_rebuild_does_not_clear_existing_strategies(tmp_path) -> None:
    import pytest

    from aquest.screening.jobs import TaskCancelledError

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    pool = StrategyPoolStore(store)
    pool.set_manual_override("SH", "600000", "annual_return", {"candidate_id": "old"})
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=FakeIndividualResearchService(),
        pool_store=pool,
    )
    with pytest.raises(TaskCancelledError):
        service.run({"mode": "full", "rebuild": True}, job_id="cancelled", abort_check=lambda: True)
    assert pool.get("SH", "600000") is not None


def test_pool_research_retries_a_symbol_while_the_market_db_is_busy(tmp_path, monkeypatch) -> None:
    """backend 落库/写跟踪快照的窗口不该白丢整只标的已完成的研究。"""

    store, pool_store = _busy_market_setup(tmp_path)
    individual = _BusyMarketResearchService(failures=2)
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=individual,
        pool_store=pool_store,
    )
    pauses: list[float] = []
    monkeypatch.setattr("aquest.strategy_pool.research_run.time.sleep", pauses.append)

    result = service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="retry-1",
        entry_writer=lambda item: pool_store.persist_worker_entry(item, source_job_id="retry-1"),
    )

    assert result["failed_symbols"] == 0
    assert result["completed_symbols"] == 2
    assert result["errors"] == []
    # 两次失败各退避一次（30 秒、90 秒），然后同一只标的重新研究成功。
    assert len(pauses) == 2
    assert individual.calls >= 4
    assert pool_store.get("SH", "600000")["automatic_candidates"]["annual_return"] is not None
    assert pool_store.get("SH", "600000")["last_error"] in (None, "")


def test_pool_research_reports_contention_after_exhausting_retries(tmp_path, monkeypatch) -> None:
    """退避重跑用尽才记失败，而且原因要写成人能看懂的一句。"""

    store, pool_store = _busy_market_setup(tmp_path)
    individual = _BusyMarketResearchService(failures=99)
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=individual,
        pool_store=pool_store,
    )
    pauses: list[float] = []
    monkeypatch.setattr("aquest.strategy_pool.research_run.time.sleep", pauses.append)

    result = service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="retry-2",
        entry_writer=lambda item: pool_store.persist_worker_entry(item, source_job_id="retry-2"),
    )

    assert result["failed_symbols"] == 2
    assert result["completed_symbols"] == 0
    # 每只标的：首跑 + 2 次退避重跑 = 3 次尝试，退避 30 秒再 90 秒。
    assert sorted(pauses) == [30.0, 30.0, 90.0, 90.0]
    assert individual.calls == 6
    message = " ".join(item["error"] for item in result["errors"])
    assert "行情库被占用" in message
    assert "退避重跑 2 次" in message
    assert "增量更新策略池" in message


def test_estimate_reports_exactly_what_the_next_run_will_do(tmp_path, monkeypatch) -> None:
    """预估必须和任务预扫描给出同一个数：用户是拿这个数字决定要不要点增量更新的。"""

    store, pool_store = _busy_market_setup(tmp_path)
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=FakeIndividualResearchService(),
        pool_store=pool_store,
    )
    payload = {"mode": "full", "risk_trials": 3_000, "horizon": 5}

    def persist(item):  # noqa: ANN001
        pool_store.persist_worker_entry(item, source_job_id="first-run")

    def unexpected_candidate_read():
        pytest.fail("全新策略池无需读取候选")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_pool_entries_index", unexpected_candidate_read)
        assert service.estimate_incremental(payload)["pending_symbols"] == 2

    first = service.run(payload, job_id="first-run", entry_writer=persist)
    estimate = service.estimate_incremental(payload)
    second = service.run(payload, job_id="second-run", entry_writer=persist)

    assert first["total_symbols"] == 2
    # 预估的「待重算」= 下一次任务真正排进队列的量；「可复用」= 被预扫描剔掉的量。
    assert estimate["pending_symbols"] == second["total_symbols"]
    assert estimate["universe_symbols"] == 2
    # 三个数得刚好摊开整个标的池：待重算 + 可复用 + 排期 = 全市场。
    assert (
        estimate["pending_symbols"] + estimate["reusable_symbols"] + estimate["deferred_symbols"]
        == estimate["universe_symbols"]
    )
    assert estimate["risk_trials"] == 3_000
    assert estimate["data_end"] is not None


def test_estimate_counts_every_symbol_when_rebuilding(tmp_path) -> None:
    """清空重建不复用任何存量，预估也得照同一个口径说「全部要跑」。"""

    store, pool_store = _busy_market_setup(tmp_path)
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=FakeIndividualResearchService(),
        pool_store=pool_store,
    )
    service.run(
        {"mode": "full", "risk_trials": 3_000, "horizon": 5},
        job_id="third-run",
        entry_writer=lambda item: pool_store.persist_worker_entry(item, source_job_id="third-run"),
    )

    estimate = service.estimate_incremental(
        {"mode": "full", "rebuild": True, "risk_trials": 3_000, "horizon": 5}
    )

    assert estimate["rebuild"] is True
    assert estimate["pending_symbols"] == 2
    assert estimate["reusable_symbols"] == 0


def test_automatic_replacement_replays_both_candidates_on_current_validation_window() -> None:
    calls = []

    class Replay:
        def full_period_metrics(self, candidate, start, end):
            calls.append((candidate["candidate_id"], start, end))
            return {"annual_return": candidate["score"], "closed_trades": candidate["trades"]}

    class Research:
        def _individual_service_for_thread(self):
            return Replay()

    new = {
        "candidate_id": "new",
        "score": 0.25,
        "trades": 4,
        "split_metadata": {"validation": {"start": "2025-01-02", "end": "2025-06-30"}},
    }
    old = {"candidate_id": "old", "score": 0.15, "trades": 8}
    compare = pool_service.MarketStrategyPoolService._replacement_is_worse
    assert compare(Research(), new, old, "annual_return")
    assert calls == [
        ("new", date(2025, 1, 2), date(2025, 6, 30)),
        ("old", date(2025, 1, 2), date(2025, 6, 30)),
    ]
    new["trades"] = 5
    assert not compare(Research(), new, old, "annual_return")


def test_automatic_replacement_vetoes_candidate_that_weakens_over_the_full_period() -> None:
    """验证段过关但全段明显走弱的新候选仍被否决，全段只差一点则接受。"""

    scores: dict[tuple[str, date, date], float] = {}

    class Replay:
        def full_period_metrics(self, candidate, start, end):
            return {
                "annual_return": scores[(candidate["candidate_id"], start, end)],
                "closed_trades": 8,
            }

    class Research:
        def _individual_service_for_thread(self):
            return Replay()

    validation = (date(2025, 1, 2), date(2025, 6, 30))
    full = (date(2016, 2, 1), date(2026, 10, 30))
    new = {
        "candidate_id": "new",
        "split_metadata": {
            "observed_windows": {
                "train": {"start_date": "2016-02-01", "end_date": "2022-12-30"},
                "validation": {"start_date": "2025-01-02", "end_date": "2025-06-30"},
                "holdout": {"start_date": "2025-07-01", "end_date": "2026-10-30"},
            }
        },
    }
    old = {"candidate_id": "old"}
    scores[("new", *validation)] = 0.25
    scores[("old", *validation)] = 0.15
    compare = pool_service.MarketStrategyPoolService._replacement_is_worse

    # 全段年化低 25 个百分点：超过 10 个百分点的阈值，保留旧策略
    scores[("new", *full)] = 0.05
    scores[("old", *full)] = 0.30
    assert compare(Research(), new, old, "annual_return")

    # 全段只低 8 个百分点：落在噪声范围内，接受新策略
    scores[("new", *full)] = 0.22
    assert not compare(Research(), new, old, "annual_return")


def test_automatic_replacement_keeps_old_strategy_when_full_period_replay_fails() -> None:
    full_start = date(2016, 2, 1)

    class Replay:
        def full_period_metrics(self, candidate, start, end):
            if candidate["candidate_id"] == "new" and start == full_start:
                raise RuntimeError("full period boom")
            return {
                "annual_return": 0.25 if candidate["candidate_id"] == "new" else 0.15,
                "closed_trades": 8,
            }

    class Research:
        def _individual_service_for_thread(self):
            return Replay()

    new = {
        "candidate_id": "new",
        "split_metadata": {
            "observed_windows": {
                "train": {"start_date": "2016-02-01", "end_date": "2022-12-30"},
                "validation": {"start_date": "2025-01-02", "end_date": "2025-06-30"},
                "holdout": {"start_date": "2025-07-01", "end_date": "2026-10-30"},
            }
        },
    }
    old = {"candidate_id": "old"}
    compare = pool_service.MarketStrategyPoolService._replacement_is_worse

    assert compare(Research(), new, old, "annual_return") is True


def test_full_period_replay_failure_is_recorded_instead_of_silently_missing(tmp_path) -> None:
    class FailingReplay(FakeIndividualResearchService):
        def full_period_metrics(self, candidate, start_date, end_date):
            del candidate, start_date, end_date
            raise RuntimeError("/private/postgres catalog error")

    store = MarketDataStore(tmp_path / "full-period-failure-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    written: list[dict[str, object]] = []
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=FailingReplay(),
        pool_store=pool_store,
        portfolio_service=FakePortfolioBacktestService(),
    )

    result = service.run(
        {"mode": "full", "risk_trials": 1_000, "horizon": 5},
        job_id="full-period-failure",
        entry_writer=written.append,
    )

    assert result["full_period_failures"] >= 1
    assert written and written[0]["full_period_errors"]
    annual = written[0]["annual_candidate"]
    assert annual["metrics"]["full_period"] is None
    assert annual["metrics"]["full_period_error"] == "replay_failed"
    assert "/private" not in str(annual["metrics"]["full_period_error"])


def test_full_period_backfill_failure_writes_a_reason(tmp_path) -> None:
    class FailingBackfill(FakeIndividualResearchService):
        def full_period_metrics(self, candidate, start_date, end_date):
            del candidate, start_date, end_date
            raise RuntimeError("backfill boom")

    store = MarketDataStore(tmp_path / "full-period-backfill-failure-db")
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=FailingBackfill(),
        pool_store=pool_store,
        portfolio_service=FakePortfolioBacktestService(),
    )
    entry = {
        "market": "SH",
        "code": "600000",
        "name": "浦发银行",
        "automatic_candidates": {
            "annual_return": {
                "candidate_id": "c1",
                "candidate_hash": "h1",
                "metrics": {"validation": {"annual_return": 0.2}},
            },
            "sharpe": {"candidate_ref": "annual_return"},
        },
        "data_fingerprint": "",
        "market_fingerprint": "",
        "config_fingerprint": "",
    }
    ref = StockRef(market="SH", code="600000", path=Path("SH600000"))

    updated = service._backfill_full_period_metrics(
        ref,
        entry,
        start_date=date(2020, 1, 1),
        end_date=date(2020, 3, 1),
        source_job_id="backfill-failure",
    )

    assert updated is not None
    assert updated["full_period_errors"] == ["annual_return"]
    annual = updated["annual_candidate"]
    assert annual["metrics"]["full_period"] is None
    assert annual["metrics"]["full_period_error"] == "replay_failed"


def test_incremental_run_reports_the_four_phase_timings(tmp_path) -> None:
    class WithDurations(FakeIndividualResearchService):
        def run(self, config, progress_callback=None, abort_check=None):
            result = super().run(config, progress_callback, abort_check)
            result["stage_durations_seconds"] = {"risk_search": 0.012, "total": 0.02}
            return result

    store = MarketDataStore(tmp_path / "phase-timings-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        individual_service=WithDurations(),
        pool_store=pool_store,
        portfolio_service=FakePortfolioBacktestService(),
    )
    progress: list[dict[str, object]] = []
    written: list[dict[str, object]] = []

    result = service.run(
        {"mode": "full", "risk_trials": 1_000, "horizon": 5},
        job_id="phase-timings",
        progress_callback=lambda _current, _total, _phase, metadata: progress.append(
            dict(metadata)
        ),
        entry_writer=written.append,
    )

    phases = result["phase_durations_ms"]
    assert set(phases) == {
        "risk_search_ms",
        "replacement_review_ms",
        "progress_report_ms",
        "persist_wait_ms",
    }
    assert phases["risk_search_ms"]["p50_ms"] >= 12
    assert phases["persist_wait_ms"]["count"] >= 1
    assert any("phase_durations_ms" in item for item in progress)


def test_replacement_uses_frozen_same_window_composite_reference() -> None:
    split = {"validation": {"start": "2025-01-02", "end": "2025-06-30"}}
    window = (date(2025, 1, 2), date(2025, 6, 30))

    def metrics(values):
        return {
            **dict(zip(pool_service.COMPOSITE_METRICS, values, strict=True)),
            "closed_trades": 8,
        }

    entries = {
        ("SH", str(i)): {
            "automatic_candidates": {
                "annual_return": {
                    "split_metadata": split,
                    "metrics": {"validation": metrics([i / 100] * 4)},
                }
            }
        }
        for i in range(20)
    }
    reference = pool_service._replacement_reference(entries)
    old = {"candidate_id": "old"}
    new = {"candidate_id": "new", "split_metadata": split}
    report = {"old": metrics([0.10] * 4), "new": metrics([0.15, 0.06, 0.06, 0.06])}

    def replay(candidate, start, end):
        assert (start, end) == window
        return report[candidate["candidate_id"]]

    compare = pool_service.MarketStrategyPoolService._replacement_is_worse
    assert compare(None, new, old, "annual_return", replay=replay, composite_reference=reference)
    report["new"] = metrics([0.10] * 4)
    assert compare(None, new, old, "annual_return", replay=replay, composite_reference=reference)
    report["new"] = metrics([0.11, 0.13, 0.12, 0.12])
    assert not compare(
        None, new, old, "annual_return", replay=replay, composite_reference=reference
    )
    assert not pool_service._replacement_reference(dict(list(entries.items())[:19]))


def test_research_queue_plan_preserves_membership_reasons_and_order(monkeypatch):
    service = MarketStrategyPoolService(store=object(), adapter=object())
    older = datetime(2025, 1, 1)
    newer = datetime(2025, 2, 1)
    due = date(2026, 12, 31)
    refs = [StockRef("SH", str(600000 + index), Path()) for index in (5, 4, 3, 2, 1)]
    prior = {
        ("SH", "600002"): ("", "config", "ready", True, older),
        ("SH", "600003"): ("", "config", "ready", True, newer),
        ("SH", "600004"): ("", "config", "ready", False, newer),
        ("SH", "600005"): ("", "config", "insufficient_history", False, newer),
    }
    monkeypatch.setattr(
        service,
        "_insufficient_deferral",
        lambda ref, *_args, **_kwargs: due if ref.code == "600005" else None,
    )
    monkeypatch.setattr(
        service,
        "_research_recheck_due",
        lambda *_args, **kwargs: kwargs["symbol"] == ("SH", "600002"),
    )

    plan = service._plan_research_queue(
        refs, prior, "config", post_launch_summaries={}, entries={}, data_end=due
    )

    assert [ref.code for ref in plan.pending] == ["600001", "600002", "600004"]
    assert [ref.code for ref in plan.reusable] == ["600003"]
    assert [(ref.code, until) for ref, until in plan.deferred] == [("600005", due)]
    assert plan.pending_reasons == {
        ("SH", "600001"): "research_required",
        ("SH", "600002"): "recheck_due",
        ("SH", "600004"): "missing_metrics",
    }
