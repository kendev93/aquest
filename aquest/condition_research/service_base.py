"""Shared protocols, callback aliases and state for condition research mixins."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol, TypeVar

from aquest.backtest.service import BacktestService
from aquest.formulas.registry import FormulaRegistry
from aquest.market_data.models import InstrumentBoard, InstrumentType, StockRef
from aquest.market_data.store import MarketDataStore

from .resources import ResearchWorkerPlan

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
