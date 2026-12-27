"""Trial ledger, ranking advice, resource planning and result helpers."""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Protocol, TypeVar, cast

from aquest.backtest.service import BacktestService
from aquest.formulas.custom import custom_output_id, parse_formula
from aquest.formulas.registry import FormulaRegistry
from aquest.market_data.models import InstrumentBoard, InstrumentType, StockRef
from aquest.market_data.store import MarketDataStore
from aquest.strategy_discovery.catalog import default_indicator_catalog

from .models import ConditionResearchConfig
from .ranking import assess_ranking_values
from .reporting import (
    _combined_fingerprint,
    _disclosure,
    _empty_diagnostic,
    _splits_dict,
    _trial_context,
    _without_stock_rows,
    candidate_constraint_failures,
)
from .resources import (
    ResearchResourceBudgetError,
    ResearchResourceEstimate,
    ResearchWorkerPlan,
    estimate_research_resources,
)
from .samples import MiningSamples
from .time_split import ResearchSplits
from .trial_ledger import (
    TrialRecord,
    cumulative_tested_conditions,
    effective_trial_count,
)
from .worker_tasks import _candidates_per_stock, _estimated_bars_per_stock

ProgressCallback = Callable[[int, int], None]
CancelCheck = Callable[[], bool]


class _KeyedOutcome(Protocol):
    @property
    def key(self) -> str: ...


OutcomeT = TypeVar("OutcomeT", bound=_KeyedOutcome)


class ResearchMarketDataAdapter(Protocol):
    def list_stock_refs(
        self,
        vipdoc_path: str | Path,
        universe: str,
        universe_file: str | Path | None = None,
        instrument_types: tuple[InstrumentType, ...] | None = None,
        boards: tuple[InstrumentBoard, ...] | None = None,
    ) -> list[StockRef]: ...


class _ConditionServiceBase:
    """Shared attributes for the condition research service mixins."""

    _store: MarketDataStore | None
    _adapter: ResearchMarketDataAdapter
    _registry: FormulaRegistry
    _backtest_service: BacktestService
    _worker_plan: ResearchWorkerPlan
    _memory_budget_bytes: int | None


logger = logging.getLogger(__name__)


class _ConditionReportingMixin(_ConditionServiceBase):
    """Ledger recording, ranking assessment, resource estimates and empty results."""

    def _record_trial(
        self,
        config: ConditionResearchConfig,
        *,
        fingerprints: Mapping[str, str],
        tested_conditions: int,
    ) -> dict[str, object]:
        """Log this study in the trial ledger and summarise the running total.

        Returns the context the report carries so the UI can say how many
        independent rounds a result has survived. Two guards matter:

        * no store (unit tests inject a fake adapter) -> do not touch a real
          database just to keep a ledger;
        * nothing was actually mined -> do not log a round, or a failed study
          would inflate everyone else's threshold.

        A ledger write failure only warns: the ledger is audit information and
        must never be the reason a research run fails.
        """

        if self._store is None or tested_conditions <= 0:
            return _trial_context(tested_conditions=tested_conditions, trials=1, studies=0)
        try:
            self._store.save_research_trial(
                uuid.uuid4().hex,
                data_fingerprint=_combined_fingerprint(fingerprints) or "",
                start_date=config.start_date.isoformat(),
                end_date=config.end_date.isoformat(),
                tested_conditions=tested_conditions,
            )
            records = [
                TrialRecord(
                    history_id=str(row["history_id"]),
                    created_at=cast(datetime, row["created_at"]),
                    data_fingerprint=str(row["data_fingerprint"]),
                    start_date=date.fromisoformat(str(row["start_date"])),
                    end_date=date.fromisoformat(str(row["end_date"])),
                    tested_conditions=int(str(row["tested_conditions"])),
                )
                for row in self._store.list_research_trials()
            ]
        except Exception:
            logger.warning("试验台账读写失败，本次研究不计入累计试验次数", exc_info=True)
            return _trial_context(tested_conditions=tested_conditions, trials=1, studies=0)
        return _trial_context(
            tested_conditions=tested_conditions,
            trials=effective_trial_count(records),
            studies=len(records),
            cumulative=cumulative_tested_conditions(records),
        )

    def _ranking_assessment(
        self,
        config: ConditionResearchConfig,
        buy_samples: Sequence[MiningSamples],
        feature_ids: Sequence[str],
    ) -> dict[str, object]:
        """Advise on a ranking value, reusing the signal days mining built.

        Purely additive: it reads the mined entry samples and never changes how
        candidates are evaluated, so a wrong ranking suggestion cannot corrupt
        the study itself.
        """

        display_names = {
            item.id: item.display_name for item in default_indicator_catalog(self._registry).values
        }
        if config.formula_text:
            parsed = parse_formula(config.formula_text)
            display_names.update({custom_output_id(name): name for name in parsed.value_names})
        payload = assess_ranking_values(
            buy_samples,
            feature_ids,
            top_n=config.ranking_top_n,
            display_names=display_names,
        ).to_dict()
        payload["selection"] = {
            "value": config.ranking_value,
            "order": config.rank_order,
        }
        return payload

    def estimate_resources(self, config: ConditionResearchConfig) -> ResearchResourceEstimate:
        """Pre-flight memory estimate for one configuration, without running it."""

        refs = self._list_stock_refs(config)
        return estimate_research_resources(
            len(refs),
            candidates_per_stock=_candidates_per_stock(config),
            bars_per_stock=_estimated_bars_per_stock(config),
            requested_workers=self._worker_plan.requested_workers,
            memory_budget_bytes=self._memory_budget_bytes,
        )

    def _plan_for(
        self,
        refs: Sequence[StockRef],
        config: ConditionResearchConfig,
    ) -> ResearchResourceEstimate:
        """Data-aware worker plan; refuses to start when even one worker cannot fit."""

        estimate = estimate_research_resources(
            len(refs),
            candidates_per_stock=_candidates_per_stock(config),
            bars_per_stock=_estimated_bars_per_stock(config),
            requested_workers=self._worker_plan.requested_workers,
            memory_budget_bytes=self._memory_budget_bytes,
        )
        if not estimate.within_budget:
            raise ResearchResourceBudgetError(estimate)
        return estimate

    def _list_stock_refs(self, config: ConditionResearchConfig) -> list[StockRef]:
        wanted = config.instrument_types or ("stock",)
        try:
            refs = self._adapter.list_stock_refs(
                config.vipdoc_path,
                config.universe,
                instrument_types=wanted,
                boards=config.boards or None,
            )
        except TypeError as exc:
            if "unexpected keyword" not in str(exc):
                raise
            refs = self._adapter.list_stock_refs(config.vipdoc_path, config.universe)
        return [
            ref
            for ref in refs
            if getattr(ref, "instrument_type", "stock") in wanted
            and (not config.boards or getattr(ref, "board", None) in config.boards)
        ]

    def _feature_ids(self, config: ConditionResearchConfig) -> tuple[str, ...]:
        if config.formula_text:
            parsed = parse_formula(config.formula_text)
            price_scale = parsed.price_scale_names
            value_ids = tuple(
                custom_output_id(name) for name in parsed.value_names if name not in price_scale
            )
            if not value_ids:
                raise ValueError(
                    "自定义公式的数值输出都是原始价格/成交量量纲，"
                    "据此挖出的绝对阈值无法跨股票比较；"
                    "请改用比值类输出，例如 SCORE:C/MA(C,20);"
                )
            return value_ids
        return tuple(
            item.id for item in default_indicator_catalog(self._registry).values if item.rankable
        )

    @staticmethod
    def _empty_result(
        config: ConditionResearchConfig,
        splits: ResearchSplits,
        total: int,
        processed: set[str],
        feature_ids: tuple[str, ...],
        baseline: Mapping[str, object],
        failures: Counter[str],
        fingerprints: Mapping[str, str],
        sample_totals: Mapping[str, Mapping[str, object]],
    ) -> dict[str, object]:
        return {
            "universe": config.universe,
            "start_date": config.start_date.isoformat(),
            "end_date": config.end_date.isoformat(),
            "search_sides": config.search_sides,
            "data_fingerprint": _combined_fingerprint(fingerprints),
            "feature_count": len(feature_ids),
            "min_trades": config.min_trades,
            "min_instruments": config.min_instruments,
            "duplicate_correlation": config.duplicate_correlation,
            "merged_duplicate_count": 0,
            "sample_totals": dict(sample_totals),
            "disclosure": _disclosure(config.universe, total, len(processed)),
            "total_candidates": total,
            "processed": len(processed),
            "skipped": max(0, total - len(processed)),
            "errors": sum(failures.values()),
            "failure_reasons": dict(failures),
            "splits": _splits_dict(splits),
            "baseline": {"train": _without_stock_rows(baseline), "windows": []},
            # 没有候选就没有滚动复验的对象，但字段要有，前端才能统一读。
            "rolling": {
                "enabled": False,
                "requested": config.walk_forward_windows,
                "used": 1,
                "note": (
                    "没有候选通过验证进入留出期，未做滚动复验"
                    if config.walk_forward_windows > 1
                    else None
                ),
            },
            "candidates": [],
            "diagnostic": _empty_diagnostic(config, sample_totals),
            "algorithm": {
                "mining": "contrastive_threshold_and_pairwise_rules",
                "search": "single_condition_then_full_stock_replay",
                "holdout_candidates_per_side": config.holdout_candidates,
            },
        }


def _holdout_evaluation(
    candidate_summary: Mapping[str, object],
    baseline_summary: Mapping[str, object],
    *,
    trading_day_count: int | None,
    min_trades: int,
    min_instruments: int,
) -> dict[str, object]:
    failures = candidate_constraint_failures(
        candidate_summary,
        baseline_summary,
        min_trades=min_trades,
        min_instruments=min_instruments,
    )
    insufficient = [
        reason
        for reason in failures
        if reason
        in {
            "交易样本不足",
            "覆盖股票不足",
            "基础规则样本不足，无法比较胜率",
        }
    ]
    base: dict[str, object] = {
        "trading_days": trading_day_count,
        "failures": list(failures),
    }
    if trading_day_count is None:
        return {
            **base,
            "status": "unevaluable",
            "reason": "实际交易日数据不可用，无法确认留出段覆盖情况",
        }
    if trading_day_count < 1:
        return {**base, "status": "insufficient_samples", "reason": "留出段没有实际交易日"}
    if insufficient:
        return {
            **base,
            "status": "insufficient_samples",
            "reason": "；".join(insufficient),
        }
    return {
        **base,
        "status": "evaluated",
        "passed_constraints": not failures,
    }
