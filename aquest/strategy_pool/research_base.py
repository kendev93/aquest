"""Shared helpers for the strategy pool research mixins."""

from __future__ import annotations

from collections.abc import Mapping

from aquest.coercion import as_finite_float as _finite_metric
from aquest.coercion import as_mapping as _mapping
from aquest.individual_research.service import IndividualStockResearchService

from .service_base import _StrategyPoolServiceBase


class _ResearchBase(_StrategyPoolServiceBase):
    """Per-thread individual research service and shared candidate checks."""

    def _individual_service_for_thread(self) -> IndividualStockResearchService:
        if self._individual_service_factory is None:
            if self._individual_service is None:
                raise ValueError("全市场策略池研究引擎未配置：这个实例只用于预扫描统计")
            return self._individual_service
        service = getattr(self._research_local, "individual_service", None)
        if service is None:
            service = self._individual_service_factory()
            self._research_local.individual_service = service
        return service

    @staticmethod
    def _needs_full_period_backfill(entry: Mapping[str, object]) -> bool:
        automatic_value = entry.get("automatic_candidates")
        automatic = automatic_value if isinstance(automatic_value, Mapping) else {}
        for objective in ("annual_return", "sharpe"):
            candidate = automatic.get(objective)
            if (
                not isinstance(candidate, Mapping)
                or isinstance(candidate.get("candidate_ref"), str)
                or candidate.get("replayable") is False
            ):
                continue
            metrics = _mapping(candidate.get("metrics"))
            full_period = _mapping(metrics.get("full_period"))
            if _finite_metric(full_period.get("total_return")) is None:
                return True
            # 平均持仓天数为新增指标：老候选缺失时同样触发快速回放补算
            if _finite_metric(full_period.get("avg_holding_days")) is None:
                return True
        return False
