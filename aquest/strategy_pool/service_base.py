"""Shared state and helpers for strategy pool service mixins."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import date
from threading import local

from aquest.backtest.service import BacktestService
from aquest.individual_research.service import IndividualStockResearchService
from aquest.market_data.adapter import BatchMarketDataAdapter
from aquest.market_data.models import StockRef
from aquest.market_data.risk_warning import is_risk_warning_symbol
from aquest.market_data.store import MarketDataStore
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget

from .candidate_rules import _boards_from_payload, _symbol_board
from .store import StrategyPoolStore


class _StrategyPoolServiceBase:
    """Shared attributes and ticker-universe helpers for strategy pool mixins."""

    _store: MarketDataStore
    _adapter: BatchMarketDataAdapter
    _individual_service: IndividualStockResearchService | None
    _backtest_service: BacktestService | None
    _pool_store: StrategyPoolStore | None
    _portfolio_service: PortfolioBacktestService | None
    _individual_service_factory: Callable[[], IndividualStockResearchService] | None
    _research_local: local
    _evaluation_worker_budget: EvaluationWorkerBudget | None
    _max_pool_workers: int

    def _list_refs(
        self,
        single_symbol: tuple[str, str] | None,
        *,
        boards: Sequence[str] | None = None,
        exclude_st: bool = False,
    ) -> list[StockRef]:
        refs = self._adapter.list_stock_refs(
            "",
            "all",
            instrument_types=("stock",),
        )
        completed_reader = getattr(self._store, "read_completed_symbols", None)
        if callable(completed_reader):
            completed_symbols = set(completed_reader())
        else:
            with self._store.read_session() as connection:
                completed_symbols = {
                    (str(row[0]), str(row[1]))
                    for row in connection.execute(
                        """
                        SELECT DISTINCT market, code
                        FROM daily_bars
                        WHERE instrument_type = 'stock' AND bar_status = 'completed'
                        """
                    ).fetchall()
                }
        refs = [ref for ref in refs if (ref.market, ref.code) in completed_symbols]
        # 板块与 ST 过滤只决定"谁参与全市场研究"，不改变单票的研究口径，所以
        # 这两个参数刻意不进入 config_fingerprint——否则用户改一次勾选，全部
        # 已完成标的都会被判定为口径变化而重跑。
        if boards is not None:
            allowed = {str(board) for board in boards}
            refs = [ref for ref in refs if _symbol_board(ref.market, ref.code) in allowed]
        if exclude_st:
            refs = [ref for ref in refs if not is_risk_warning_symbol(ref)]
        if single_symbol is not None:
            refs = [ref for ref in refs if (ref.market, ref.code) == single_symbol]
            if not refs:
                raise ValueError("本地行情找不到这只 A 股")
        return sorted(refs, key=lambda ref: (ref.market, ref.code))

    def _research_universe(
        self,
        payload: Mapping[str, object],
        single_symbol: tuple[str, str] | None,
        *,
        saved_settings: object = None,
        settings_supplied: bool = False,
    ) -> tuple[Sequence[str] | None, bool]:
        """解析任务里的研究范围（板块 + ST 过滤）。

        保存的研究设置是**上限**：任务可以在它基础上收窄（少选板块、排除 ST），
        但不能放宽。否则外部调用漏传字段或显式传 ``exclude_st=False`` 就能把用户
        明确排除的 ST/板块重新带进研究。没有保存设置时才沿用 payload 的默认。

        - 单股重跑是用户指名的请求，板块/ST 过滤不套在它头上；
        - 非法板块值直接报错，避免拼错 silently 扩大研究范围。
        """

        if single_symbol is not None:
            return None, False
        payload_boards = _boards_from_payload(payload)
        payload_exclude_st = payload.get("exclude_st") is True
        pool_store = self._pool_store
        if pool_store is None:
            return payload_boards, payload_exclude_st
        saved = saved_settings if settings_supplied else pool_store.read_research_settings()
        if saved is None:
            return payload_boards, payload_exclude_st
        if not isinstance(saved, Mapping):
            raise ValueError("研究范围设置格式无效")
        saved_boards = _boards_from_payload(saved)
        saved_exclude_st = saved.get("exclude_st") is True
        if payload_boards is None:
            boards: Sequence[str] | None = saved_boards
        else:
            allowed = {str(board) for board in saved_boards or ()}
            boards = [board for board in payload_boards if str(board) in allowed]
            if not boards:
                raise ValueError("研究范围与保存的设置没有交集；先在研究设置里放开对应板块")
        return boards, payload_exclude_st or saved_exclude_st

    def _common_calendar(self) -> list[date]:
        calendar_reader = getattr(self._store, "read_completed_trading_dates", None)
        if callable(calendar_reader):
            try:
                return list(calendar_reader(instrument_type="stock"))
            except TypeError:
                pass
        with self._store.read_session() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT trade_date
                FROM daily_bars
                WHERE instrument_type = 'stock' AND bar_status = 'completed'
                ORDER BY trade_date
                """
            ).fetchall()
        return [row[0] for row in rows if row and isinstance(row[0], date)]
