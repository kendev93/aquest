"""Bars, corporate actions, calendar and benchmark methods for the market store facade."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from pathlib import Path

import pandas as pd

from .adjustment import CorporateAction
from .market_caps import MarketCapDailyRecord
from .models import InstrumentBoard, InstrumentRef, InstrumentType, MarketCode, StockRef
from .staging import StageMergeReport
from .store_bars import BarsStore
from .store_base import DEFAULT_PRICE_BASIS
from .store_benchmarks import BenchmarkBarsStore
from .store_calendar import TradingCalendarStore
from .store_corporate_actions import CorporateActionsStore
from .store_market_caps import MarketCapsStore


class _MarketDataStoreBarsMixin:
    """Market store facade methods that delegate to bars and reference-data stores."""

    _bars: BarsStore
    _actions: CorporateActionsStore
    _calendar: TradingCalendarStore
    _benchmarks: BenchmarkBarsStore
    _market_caps: MarketCapsStore

    def update_instrument_names(self, names: Mapping[tuple[str, str], str | None]) -> int:
        return self._bars.update_instrument_names(names)

    def instrument_names(self, refs: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str]:
        return self._bars.instrument_names(refs)

    def ensure_instruments(self, instruments: Iterable[InstrumentRef]) -> int:
        return self._bars.ensure_instruments(instruments)

    def replace_local_bars(
        self,
        market: str,
        code: str,
        instrument_type: InstrumentType,
        frame: pd.DataFrame,
        *,
        name: str | None = None,
        source_path: str | None = None,
        board: InstrumentBoard | None = None,
        price_basis: str | None = None,
    ) -> int:
        return self._bars.replace_local_bars(
            market,
            code,
            instrument_type,
            frame,
            name=name,
            source_path=source_path,
            board=board,
            price_basis=price_basis,
        )

    def upsert_local_bars(
        self, frame: pd.DataFrame, *, price_basis: str | None = None
    ) -> tuple[int, int]:
        return self._bars.upsert_local_bars(frame, price_basis=price_basis)

    def delete_bars(
        self,
        *,
        source: str | None = None,
        markets: Sequence[str] | None = None,
        codes: Sequence[str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> int:
        return self._bars.delete_bars(
            source=source,
            markets=markets,
            codes=codes,
            start_date=start_date,
            end_date=end_date,
        )

    def reset_instrument_coverage(self, refs: Sequence[tuple[str, str]]) -> int:
        return self._bars.reset_instrument_coverage(refs)

    def upsert_online_bars(
        self,
        frame: pd.DataFrame,
        *,
        provider: str = "eastmoney",
    ) -> tuple[int, int]:
        return self._bars.upsert_online_bars(frame, provider=provider)

    def upsert_online_bars_many(
        self,
        frames: Sequence[pd.DataFrame],
        *,
        provider: str = "eastmoney",
    ) -> list[tuple[int, int]]:
        return self._bars.upsert_online_bars_many(frames, provider=provider)

    def merge_online_stage(self, stage_path: str | Path) -> StageMergeReport:
        return self._bars.merge_online_stage(stage_path)

    def merge_online_stages(
        self,
        stage_paths: Sequence[str | Path],
        *,
        progress: Callable[[int, int], None] | None = None,
        replace_history: bool = False,
    ) -> StageMergeReport:
        return self._bars.merge_online_stages(
            stage_paths, progress=progress, replace_history=replace_history
        )

    def read_bars(
        self,
        market: str,
        code: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        include_provisional: bool = False,
        price_basis: str | None = DEFAULT_PRICE_BASIS,
    ) -> pd.DataFrame:
        return self._bars.read_bars(
            market,
            code,
            start_date=start_date,
            end_date=end_date,
            include_provisional=include_provisional,
            price_basis=price_basis,
        )

    def upsert_corporate_actions(
        self,
        actions: Sequence[CorporateAction],
        *,
        source: str = "online",
        provider: str = "eastmoney",
    ) -> int:
        return self._actions.upsert_corporate_actions(actions, source=source, provider=provider)

    def read_corporate_actions(
        self,
        market: str,
        code: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> pd.DataFrame:
        return self._actions.read_corporate_actions(
            market,
            code,
            start_date=start_date,
            end_date=end_date,
        )

    def read_corporate_actions_batch(
        self,
        instruments: Iterable[InstrumentRef | StockRef | tuple[str, str]],
    ) -> pd.DataFrame:
        return self._actions.read_corporate_actions_batch(instruments)

    def read_all_corporate_actions(self) -> pd.DataFrame:
        """读取事件表全部事件，供全市场观察路径一次取回。"""

        return self._actions.read_all_corporate_actions()

    def corporate_actions_version(self) -> str:
        return self._actions.corporate_actions_version()

    def market_data_revision(self) -> str:
        """行情与除权事件的整体版本摘要，供全市场派生缓存判失效。"""

        return self._bars.market_data_revision()

    def read_price_gap_candidates(self) -> pd.DataFrame:
        return self._bars.read_price_gap_candidates()

    def read_trading_dates(self) -> list[date]:
        return self._calendar.read_trading_dates()

    def read_completed_trading_dates(self, *, instrument_type: str | None = None) -> list[date]:
        return self._calendar.read_completed_trading_dates(instrument_type=instrument_type)

    def read_completed_symbols(self) -> list[tuple[str, str]]:
        return self._bars.read_completed_symbols()

    def rebuild_trading_calendar_from_bars(self) -> int:
        return self._calendar.rebuild_trading_calendar_from_bars()

    def read_many_bars(
        self,
        instruments: Iterable[InstrumentRef | StockRef] | None = None,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        warmup_bars: int = 0,
        include_provisional: bool = False,
    ) -> pd.DataFrame:
        return self._bars.read_many_bars(
            instruments,
            start_date=start_date,
            end_date=end_date,
            warmup_bars=warmup_bars,
            include_provisional=include_provisional,
        )

    def read_close_matrix(
        self,
        instruments: Iterable[InstrumentRef | StockRef] | None = None,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        include_open: bool = False,
    ) -> pd.DataFrame:
        return self._bars.read_close_matrix(
            instruments,
            start_date=start_date,
            end_date=end_date,
            include_open=include_open,
        )

    def latest_trade_date(self) -> date | None:
        """最新一根已完成日线的日期，库里没有任何 bar 时给 ``None``。"""

        return self._bars.latest_trade_date()

    def save_market_trading_calendar(
        self,
        trade_dates: Iterable[date],
        *,
        source: str,
        coverage_start: date | None = None,
        coverage_end: date | None = None,
    ) -> int:
        return self._calendar.save_market_trading_calendar(
            trade_dates,
            source=source,
            coverage_start=coverage_start,
            coverage_end=coverage_end,
        )

    def replace_benchmark_bars(
        self,
        symbol: str,
        bars: Iterable[tuple[date, float]],
    ) -> int:
        return self._benchmarks.replace_benchmark_bars(symbol, bars)

    def read_benchmark_bars(
        self,
        symbol: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[tuple[date, float]]:
        return self._benchmarks.read_benchmark_bars(
            symbol,
            start_date=start_date,
            end_date=end_date,
        )

    def upsert_market_cap_daily(self, records: Sequence[MarketCapDailyRecord]) -> int:
        return self._market_caps.upsert_market_cap_daily(records)

    def read_latest_market_caps(
        self,
        symbols: Sequence[tuple[str, str]] | None = None,
    ) -> tuple[date | None, dict[str, float]]:
        return self._market_caps.read_latest_market_caps(symbols)

    def read_market_caps_on(
        self,
        trade_date: date,
        symbols: Sequence[tuple[str, str]] | None = None,
    ) -> dict[str, float]:
        return self._market_caps.read_market_caps_on(trade_date, symbols)

    def read_market_cap_dates(self) -> set[date]:
        return self._market_caps.read_market_cap_dates()

    def latest_market_cap_date(self) -> date | None:
        return self._market_caps.latest_market_cap_date()

    def market_cap_coverage(self) -> tuple[date | None, date | None]:
        return self._market_caps.market_cap_coverage()

    def read_authoritative_trading_dates(
        self,
        start_date: date,
        end_date: date,
    ) -> list[date]:
        return self._calendar.read_authoritative_trading_dates(start_date, end_date)

    def read_authoritative_calendar_coverage(self) -> list[tuple[date, date]]:
        return self._calendar.read_authoritative_calendar_coverage()

    def latest_market_trading_date(self, on_or_before: date) -> date | None:
        return self._calendar.latest_market_trading_date(on_or_before)

    def read_many_bar_presence(
        self,
        instruments: Iterable[InstrumentRef | StockRef] | None = None,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        include_provisional: bool = False,
    ) -> tuple[list[date], list[tuple[str, str]]]:
        return self._bars.read_many_bar_presence(
            instruments,
            start_date=start_date,
            end_date=end_date,
            include_provisional=include_provisional,
        )

    def count_many_bars(
        self,
        instruments: Iterable[InstrumentRef | StockRef] | None = None,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        include_provisional: bool = False,
    ) -> int:
        return self._bars.count_many_bars(
            instruments,
            start_date=start_date,
            end_date=end_date,
            include_provisional=include_provisional,
        )

    def count_bars_before(
        self,
        instruments: Iterable[InstrumentRef | StockRef],
        *,
        before_date: date,
        include_provisional: bool = False,
    ) -> dict[tuple[str, str], int]:
        return self._bars.count_bars_before(
            instruments, before_date=before_date, include_provisional=include_provisional
        )

    def read_latest_bars(
        self,
        instruments: Iterable[InstrumentRef | StockRef],
        *,
        count: int = 2,
        include_provisional: bool = False,
        price_basis: str | None = DEFAULT_PRICE_BASIS,
    ) -> pd.DataFrame:
        return self._bars.read_latest_bars(
            instruments,
            count=count,
            include_provisional=include_provisional,
            price_basis=price_basis,
        )

    def latest_completed_closes(
        self, symbols: Iterable[tuple[str, str]] | None = None
    ) -> dict[tuple[str, str], tuple[float, str]]:
        return self._bars.latest_completed_closes(symbols)

    def last_completed_dates(self) -> dict[tuple[str, str], date]:
        return self._bars.last_completed_dates()

    def list_instruments(
        self,
        *,
        market: str | None = None,
        keyword: str = "",
        include_missing: bool = False,
        instrument_types: Iterable[InstrumentType] | None = None,
        boards: Iterable[InstrumentBoard] | None = None,
    ) -> list[InstrumentRef]:
        return self._bars.list_instruments(
            market=market,
            keyword=keyword,
            include_missing=include_missing,
            instrument_types=instrument_types,
            boards=boards,
        )

    def page_instruments(
        self, *, market: str, keyword: str, offset: int, limit: int
    ) -> tuple[list[InstrumentRef], int]:
        return self._bars.page_instruments(
            market=market, keyword=keyword, offset=offset, limit=limit
        )

    def find_instrument(self, market: str, code: str) -> InstrumentRef | None:
        return self._bars.find_instrument(market, code)

    def find_instruments(self, keys: list[tuple[MarketCode, str]]) -> list[InstrumentRef]:
        return self._bars.find_instruments(keys)
