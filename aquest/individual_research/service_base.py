"""Shared state and callback types for individual-research service mixins."""

from __future__ import annotations

from collections.abc import Callable

from aquest.backtest.service import BacktestService
from aquest.market_data.adapter import MarketDataAdapter
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.screening.jobs import TaskCancelledError
from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
from aquest.strategy_discovery.service import StrategyDiscoveryService

ProgressCallback = Callable[[int, int], None]
AbortCheck = Callable[[], bool]


class _IndividualResearchBase:
    """Shared dependencies and cancellation helper for research mixins."""

    _adapter: MarketDataAdapter
    _backtest_service: BacktestService
    _portfolio_service: PortfolioBacktestService
    _strategy_service: StrategyDiscoveryService
    _validation_database_path: str | None
    _validation_workers: int
    _evaluation_worker_budget: EvaluationWorkerBudget | None

    @staticmethod
    def _check_cancelled(abort_check: AbortCheck | None) -> None:
        if abort_check is not None and abort_check():
            raise TaskCancelledError("个股研究已取消")
