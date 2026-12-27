"""Candidate replacement checks and full-period metric backfill for pool research."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import date

from aquest.coercion import as_finite_float as _finite_metric
from aquest.coercion import as_mapping as _mapping
from aquest.individual_research.metrics import MIN_VALIDATION_TRADES
from aquest.market_data.models import StockRef

from .candidate_rules import (
    _CANDIDATE_FULL_PERIOD_DOWNGRADE_MARGIN,
    _MIN_COMPOSITE_REPLACEMENT_GAIN,
    _candidate_trade_count,
    _mark_full_period_error,
)
from .replacement import (
    _CANDIDATE_VALIDATION_DOWNGRADE_MARGIN,
    _candidate_replay_windows,
    _replacement_composite_score,
)
from .research_queue import _ResearchBase

logger = logging.getLogger(__name__)


class _ResearchReplacementMixin(_ResearchBase):
    """Replacement guard and full-period metric backfill for cached candidates."""

    def _replacement_is_worse(
        self,
        candidate: Mapping[str, object],
        previous: Mapping[str, object],
        objective: str,
        comparisons: dict[str, dict[str, float]] | None = None,
        *,
        replay: Callable[[Mapping[str, object], date, date], Mapping[str, object]] | None = None,
        composite_reference: Mapping[tuple[str, tuple[date, date]], tuple[tuple[float, ...], ...]]
        | None = None,
    ) -> bool:
        """同窗口复核新旧策略：验证段为主，全段极端走弱时也保留旧策略。

        验证段是搜索过程中唯一参与选择的样本外窗口，先按常规阈值判定；过关后
        再按「训练起点 → 留出终点」重放全段。全段含 60% 训练样本，新研究在
        训练段上的样本内拟合优势会系统性抬高分数，所以全段只用更宽的阈值拦
        明显劣化，避免「验证段没差多少、全段明显变差」的新策略顶掉仍可用的
        旧策略。
        """

        windows = _candidate_replay_windows(candidate)
        validation = windows.get("validation")
        if validation is None:
            return True
        try:
            if replay is None:
                replay = self._individual_service_for_thread().full_period_metrics
            new = replay(candidate, *validation)
            old = replay(previous, *validation)
        except Exception:  # noqa: BLE001 - 复核失败时继续保留可运行的现有策略
            logger.exception("新旧策略同区间复核失败，保留现有策略")
            return True
        new_score = _finite_metric(new.get(objective))
        old_score = _finite_metric(old.get(objective))
        new_trades = _candidate_trade_count(new)
        if (
            new_trades is None
            or new_trades < MIN_VALIDATION_TRADES
            or new_score is None
            or old_score is None
            or new_score < old_score - _CANDIDATE_VALIDATION_DOWNGRADE_MARGIN[objective]
        ):
            return True
        reference = (composite_reference or {}).get((objective, validation))
        if reference is not None:
            new_rank = _replacement_composite_score(new, reference)
            old_rank = _replacement_composite_score(old, reference)
            if new_rank is None or (
                old_rank is not None and new_rank - old_rank < _MIN_COMPOSITE_REPLACEMENT_GAIN
            ):
                return True
        if comparisons is not None:
            delta = {"score": new_score - old_score}
            new_drawdown = _finite_metric(new.get("max_drawdown"))
            old_drawdown = _finite_metric(old.get("max_drawdown"))
            if new_drawdown is not None and old_drawdown is not None:
                delta["drawdown"] = abs(new_drawdown) - abs(old_drawdown)
            comparisons[objective] = delta
        full = windows.get("full")
        if full is None:
            return False
        try:
            new_full = replay(candidate, *full)
            old_full = replay(previous, *full)
        except Exception:  # noqa: BLE001 - 复核失败时保留可运行的现有策略
            # 和验证段保持一致：无法判定就不替换。若这里返回 False，同一个底层
            # 故障（例如某类候选在全段必崩）会用“崩掉的新策略”顶掉还能跑的旧策略。
            logger.exception("新旧策略全段复核失败，保留现有策略")
            return True
        new_full_score = _finite_metric(new_full.get(objective))
        old_full_score = _finite_metric(old_full.get(objective))
        if new_full_score is None or old_full_score is None:
            return False
        return new_full_score < old_full_score - _CANDIDATE_FULL_PERIOD_DOWNGRADE_MARGIN[objective]

    def _backfill_full_period_metrics(
        self,
        ref: StockRef,
        entry: Mapping[str, object],
        *,
        start_date: date,
        end_date: date,
        source_job_id: str,
    ) -> dict[str, object] | None:
        if self._pool_store is None:
            return None
        automatic_value = entry.get("automatic_candidates")
        automatic_raw = automatic_value if isinstance(automatic_value, Mapping) else {}
        automatic: dict[str, object] = dict(automatic_raw)
        calculator = getattr(self._individual_service_for_thread(), "full_period_metrics", None)
        if not callable(calculator):
            return None
        full_period_failures: list[str] = []
        # 两个目标可能选出完全相同的候选（同一套规则、同一个 candidate_id）：全区间指标
        # 只算一次，但必须复制给另一个目标。以前去重后直接跳过第二个目标，那个目标就
        # 永远缺 full_period，增量预估一直把它算作「待重算」，重跑多少次都清不掉。
        seen: dict[str, Mapping[str, object] | None] = {}
        changed = False
        for objective in ("annual_return", "sharpe"):
            changed = (
                self._backfill_objective_metrics(
                    objective,
                    automatic,
                    calculator=calculator,
                    seen=seen,
                    full_period_failures=full_period_failures,
                    ref=ref,
                    start_date=start_date,
                    end_date=end_date,
                )
                or changed
            )
        if not changed:
            return None
        return {
            "market": ref.market,
            "code": ref.code,
            "name": str(entry.get("name") or ref.name or ""),
            "annual_candidate": automatic.get("annual_return"),
            "sharpe_candidate": automatic.get("sharpe"),
            "full_period_errors": full_period_failures,
            "benchmark": entry.get("benchmark"),
            "data_fingerprint": str(entry.get("data_fingerprint") or ""),
            "market_fingerprint": str(entry.get("market_fingerprint") or ""),
            "config_fingerprint": str(entry.get("config_fingerprint") or ""),
            "source_job_id": source_job_id,
        }

    def _backfill_objective_metrics(
        self,
        objective: str,
        automatic: dict[str, object],
        *,
        calculator: Callable[[Mapping[str, object], date, date], Mapping[str, object]],
        seen: dict[str, Mapping[str, object] | None],
        full_period_failures: list[str],
        ref: StockRef,
        start_date: date,
        end_date: date,
    ) -> bool:
        """补算单个目标的候选全区间指标，返回是否改动了条目。"""

        candidate_value = automatic.get(objective)
        if (
            not isinstance(candidate_value, Mapping)
            or isinstance(candidate_value.get("candidate_ref"), str)
            or candidate_value.get("replayable") is False
        ):
            return False
        candidate_key = str(
            candidate_value.get("candidate_hash")
            or candidate_value.get("candidate_id")
            or objective
        )
        needs_backfill = self._needs_full_period_backfill(
            {"automatic_candidates": {objective: candidate_value}}
        )
        if candidate_key in seen:
            cached = seen[candidate_key]
            if needs_backfill and cached is not None:
                updated = dict(candidate_value)
                current_metrics = _mapping(updated.get("metrics"))
                updated["metrics"] = {**current_metrics, "full_period": dict(cached)}
                automatic[objective] = updated
                return True
            return False
        if not needs_backfill:
            existing = _mapping(_mapping(candidate_value.get("metrics")).get("full_period"))
            if existing:
                seen[candidate_key] = existing
            return False
        try:
            full_metrics = calculator(candidate_value, start_date, end_date)
        except Exception:  # noqa: BLE001 - display metric backfill must not discard cached winners
            logger.exception("全区间策略收益补算失败: %s %s", ref.symbol, objective)
            failed_candidate = dict(candidate_value)
            _mark_full_period_error(failed_candidate, "replay_failed")
            automatic[objective] = failed_candidate
            full_period_failures.append(objective)
            seen[candidate_key] = None
            return True
        if not isinstance(full_metrics, Mapping):
            failed_candidate = dict(candidate_value)
            _mark_full_period_error(failed_candidate, "invalid_result")
            automatic[objective] = failed_candidate
            full_period_failures.append(objective)
            seen[candidate_key] = None
            return True
        seen[candidate_key] = full_metrics
        updated = dict(candidate_value)
        current_metrics = _mapping(updated.get("metrics"))
        updated["metrics"] = {**current_metrics, "full_period": dict(full_metrics)}
        automatic[objective] = updated
        return True
