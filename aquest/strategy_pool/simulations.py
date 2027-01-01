"""榜单模拟盘使用固定策略版本和独立的现金、持仓与成交。"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, time
from itertools import islice
from threading import Lock
from time import monotonic
from typing import Any, cast
from uuid import uuid4

import pandas as pd

from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.benchmark import (
    BENCHMARK_LABEL,
    BENCHMARK_START_DATE,
    BENCHMARK_SYMBOL,
    NASDAQ_BENCHMARK_LABEL,
    NASDAQ_BENCHMARK_SYMBOL,
    SMALLCAP_BENCHMARK_LABEL,
    SMALLCAP_BENCHMARK_SYMBOL,
)
from aquest.market_data.models import InstrumentRef, MarketCode
from aquest.market_data.pool_simulation_schema import ARCHIVE_DDL, SIMULATION_DDL
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import STATE_WRITE_LOCK
from aquest.market_data.sync_session import shanghai_now
from aquest.portfolio_backtest.context import _StockSeries
from aquest.portfolio_backtest.models import PortfolioBacktestConfig
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.portfolio_backtest.simulation_models import _Position

from .holdings_benchmark import holdings_benchmark
from .signal_session import EXECUTION_OPEN_TIME
from .simulation_archive import required_rank_version
from .simulation_ledger import SimulationLedger
from .simulation_metrics import benchmark_day_return, day_return, detail_metrics, series_return
from .simulation_orders import (
    DEFAULT_REBALANCE_BAND_PCT as DEFAULT_REBALANCE_BAND_PCT,
)
from .simulation_orders import (
    DEFAULT_SLOTS as DEFAULT_SLOTS,
)
from .simulation_orders import (
    STRATEGY_REPLACED_REASON as STRATEGY_REPLACED_REASON,
)
from .simulation_orders import (
    _archived_exits as _archived_exits,
)
from .simulation_orders import (
    _archived_versions as _archived_versions,
)
from .simulation_orders import (
    _fresh_buys as _fresh_buys,
)
from .simulation_orders import (
    _lot_size as _lot_size,
)
from .simulation_orders import (
    _pool_held as _pool_held,
)
from .simulation_orders import (
    _pool_snapshot as _pool_snapshot,
)
from .simulation_orders import (
    _score as _score,
)
from .simulation_orders import (
    _strategy_replaced as _strategy_replaced,
)
from .simulation_orders import (
    _symbol as _symbol,
)
from .simulation_orders import (
    _symbol_parts as _symbol_parts,
)
from .simulation_orders import (
    execute_orders as execute_orders,
)
from .simulation_orders import month_position_rule, month_reentry_pending
from .simulation_orders import (
    rank_buys as rank_buys,
)
from .simulation_orders import (
    rebalance_targets as rebalance_targets,
)
from .simulation_planning import _archived_exit_cooldown, _SimulationPlanningMixin
from .simulation_style import position_market_cap_style, read_market_cap_snapshot

logger = logging.getLogger(__name__)


class PoolSimulations(_SimulationPlanningMixin):
    def __init__(self, store: MarketDataStore) -> None:
        self.store = store
        self._ledger = SimulationLedger(store)
        self.adapter = StoreMarketDataAdapter(store)
        self.engine = PortfolioBacktestService(adapter=self.adapter)
        self.lock = Lock()
        # 持仓等权基准要反推成员、读整段收盘价；列表每 30 秒轮询一次，按净值日期缓存。
        self._holdings_cache: dict[
            tuple[str, str, tuple[str, ...]], tuple[float, dict[str, Any] | None]
        ] = {}

    def initialize(self) -> None:
        with self.store.state_write_transaction() as connection:
            connection.execute(ARCHIVE_DDL)
            connection.execute(SIMULATION_DDL)

    def signal_days(self, objective: str, ranking: str = "") -> list[str]:
        """返回该目标、该榜单下可回放的信号日。

        默认顺序不依赖排序指标，旧版完整扫描的基础归档也能选；指标榜单
        只开放带对应归档版本的交易日，避免用事后指标排序历史信号。

        Args:
            objective: 策略目标，``annual_return`` 或 ``sharpe``。
            ranking: 榜单键；空字符串表示不过滤归档版本。

        Returns:
            按交易日倒序排列的可回放日期列表。
        """

        required = required_rank_version(ranking)
        with STATE_WRITE_LOCK, self.store.state_read_session() as connection:
            return [
                str(row[0])
                for row in connection.execute(
                    "SELECT trade_date FROM pool_simulation_signals WHERE objective = ? "
                    "AND COALESCE(TRY_CAST("
                    "json_extract_string(entries_json, '$.rank_version') AS INTEGER), 0) >= ? "
                    "ORDER BY trade_date DESC",
                    [objective, required],
                ).fetchall()
            ]

    def create(self, config: dict[str, Any]) -> str:
        config = {"max_positions": DEFAULT_SLOTS, **config}
        days = self.signal_days(config["objective"], config["ranking"])
        if not days or config["start_date"] not in days:
            raise ValueError("该日期没有可回放的完整买入信号榜")
        job_id = uuid4().hex
        state = {
            "cash": config["initial_cash"],
            "positions": {},
            "pending": {},
            "cooldown": {},
            "trades": [],
            "equity": [],
            "started": False,
            "paused": False,
            "cursor": None,
            "minimum_signal_date": config["start_date"],
            "warning": None,
        }
        self._ledger.create(job_id, config, state)
        # 新建后立刻回放一次：不让新盘干等到下一轮 60 秒调度才有净值。
        self._advance_new(job_id)
        return job_id

    def _advance_new(self, key: str) -> None:
        """新建盘的首次回放；失败不影响创建，后台循环会继续重试。"""

        if not self.lock.acquire(blocking=False):
            return
        try:
            rows = self._read(key)
            if not rows:
                return
            _, config, state = rows[0]
            now = shanghai_now()
            completed = {
                day
                for day in self.store.read_completed_trading_dates()
                if day < now.date() or (day == now.date() and now.time() >= time(15))
            }
            days = self._replay_days(date.fromisoformat(state["minimum_signal_date"]), completed)
            if len(days) >= 2:
                self._advance_account(key, config, state, days, completed)
        except Exception:  # noqa: BLE001 - 首次回放失败交给后台循环
            logger.exception("新建模拟盘首次回放失败: %s", key)
        finally:
            self.lock.release()

    def _replay_days(self, earliest: date, completed: set[date]) -> list[date]:
        if not completed:
            return []
        dates = {day for day in completed if day >= earliest}
        last_day = max(completed)
        for lo, hi in self.store.read_authoritative_calendar_coverage():
            start, end = max(lo, earliest), min(hi, last_day)
            if start <= end:
                dates.update(self.store.read_authoritative_trading_dates(start, end))
        return sorted(dates)

    def _read(
        self, simulation_id: str | None = None
    ) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        return self._ledger.read(simulation_id)

    def _save(self, key: str, state: dict[str, Any]) -> None:
        self._ledger.save(key, state)

    def set_paused(self, key: str, paused: bool) -> None:
        with self.lock:
            rows = self._read(key)
            if not rows:
                raise KeyError(key)
            _, config, state = rows[0]
            if state["paused"] and not paused:
                # 只有真正跑过的盘才把信号起点对齐到最新交易日；从没起步的盘
                # 暂停再恢复不该跳掉它的首日信号。
                if state["started"]:
                    now = shanghai_now()
                    latest = self.store.latest_trade_date()
                    today = self.store.latest_market_trading_date(now.date())
                    if today == now.date() and now.time() >= EXECUTION_OPEN_TIME:
                        latest = today
                    if latest is not None:
                        state["minimum_signal_date"] = max(str(latest), config["start_date"])
                    state["pending"] = {}
            state["paused"] = paused
            self._save(key, state)

    def rename(self, key: str, name: str) -> None:
        with self.lock:
            rows = self._read(key)
            if not rows:
                raise KeyError(key)
            _, config, _ = rows[0]
            config["name"] = name
            self._ledger.save_config(key, config)

    def delete(self, key: str) -> None:
        with self.lock:
            if not self._read(key):
                raise KeyError(key)
            self._ledger.delete(key)

    def rebuild(self, key: str) -> str:
        """用原配置重建：删掉旧账本，按当前口径从起始日重新回放。

        口径或计算逻辑变化后，局部回退 cursor/净值容易留下补丁；直接从历史信号
        重新走一遍，持仓、成交和净值都由当前代码算出来，结果最一致。
        """

        with self.lock:
            rows = self._read(key)
            if not rows:
                raise KeyError(key)
            _, config, _ = rows[0]
            self._ledger.delete(key)
        return self.create(config)

    def _named_trades(
        self,
        trades: list[dict[str, Any]],
        positions: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """成交记录补上证券中文名。

        新成交在写入时就带了名字；更早的账本只存了代码，这里按当前持仓或
        ``instruments`` 里的简称回填一次，查不到的仍只有代码，不编造名字。
        """

        missing = {trade["symbol"] for trade in trades if not trade.get("name")}
        if not missing:
            return trades
        names = {
            symbol: position["name"]
            for symbol, position in positions.items()
            if symbol in missing and position.get("name")
        }
        unresolved = missing - names.keys()
        if unresolved:
            names.update(
                {
                    f"{market}{code}": name
                    for (market, code), name in self.store.instrument_names(
                        _symbol_parts(symbol) for symbol in unresolved
                    ).items()
                }
            )
        return [
            trade if trade.get("name") else {**trade, "name": names.get(trade["symbol"])}
            for trade in trades
        ]

    def read(
        self, key: str | None = None, *, offset: int = 0, limit: int = 50
    ) -> list[dict[str, Any]]:
        accounts = self._read(key)
        latest = self._latest_equity_date(accounts)
        benchmark_rows, benchmark_days = self._load_benchmark(BENCHMARK_SYMBOL, latest)
        smallcap_rows, smallcap_days = self._load_benchmark(SMALLCAP_BENCHMARK_SYMBOL, latest)
        nasdaq_rows, nasdaq_days = self._load_benchmark(NASDAQ_BENCHMARK_SYMBOL, latest)
        return [
            self._account_output(
                ident,
                config,
                state,
                key=key,
                offset=offset,
                limit=limit,
                benchmark_rows=benchmark_rows,
                benchmark_days=benchmark_days,
                smallcap_rows=smallcap_rows,
                smallcap_days=smallcap_days,
                nasdaq_rows=nasdaq_rows,
                nasdaq_days=nasdaq_days,
            )
            for ident, config, state in accounts
        ]

    def compare(self, keys: Sequence[str]) -> list[dict[str, Any]]:
        """读取选中模拟盘的列表字段与完整指标，口径与详情页一致。

        账本与基准只加载一次，避免前端逐个请求详情时反复读行情；
        返回顺序与传入 ``keys`` 一致，缺失的 id 抛出 ``KeyError``。
        """

        accounts = self._read()
        by_key = {ident: (ident, config, state) for ident, config, state in accounts}
        missing = [key for key in keys if key not in by_key]
        if missing:
            raise KeyError(missing[0])
        selected = [by_key[key] for key in keys]
        latest = self._latest_equity_date(selected)
        benchmark_rows, benchmark_days = self._load_benchmark(BENCHMARK_SYMBOL, latest)
        smallcap_rows, smallcap_days = self._load_benchmark(SMALLCAP_BENCHMARK_SYMBOL, latest)
        nasdaq_rows, nasdaq_days = self._load_benchmark(NASDAQ_BENCHMARK_SYMBOL, latest)
        return [
            self._account_output(
                ident,
                config,
                state,
                key=None,
                offset=0,
                limit=0,
                benchmark_rows=benchmark_rows,
                benchmark_days=benchmark_days,
                smallcap_rows=smallcap_rows,
                smallcap_days=smallcap_days,
                nasdaq_rows=nasdaq_rows,
                nasdaq_days=nasdaq_days,
                include_metrics=True,
            )
            for ident, config, state in selected
        ]

    def _load_benchmark(
        self,
        symbol: str,
        latest: date | None,
    ) -> tuple[list[tuple[date, float]], list[date]]:
        """读取某个基准到最新净值日的前复权收盘，返回行与日期列表。"""

        rows = (
            self.store.read_benchmark_bars(symbol, start_date=BENCHMARK_START_DATE, end_date=latest)
            if latest is not None
            else []
        )
        return rows, [day for day, _ in rows]

    @staticmethod
    def _latest_equity_date(
        accounts: list[tuple[str, dict[str, Any], dict[str, Any]]],
    ) -> date | None:
        """取全部模拟盘中最新的净值日期，用于裁剪基准行情读取区间。"""

        return max(
            (
                date.fromisoformat(state["equity"][-1]["date"])
                for _, _, state in accounts
                if state["equity"]
            ),
            default=None,
        )

    @staticmethod
    def _equity_stats(equity: list[dict[str, Any]], initial_cash: float) -> tuple[float, float]:
        """返回（最新净值, 最大回撤）。"""

        high = initial_cash
        drawdown = 0.0
        for point in equity:
            high = max(high, point["value"])
            drawdown = max(drawdown, 1 - point["value"] / high)
        value = equity[-1]["value"] if equity else high
        return value, drawdown

    def _account_output(
        self,
        ident: str,
        config: dict[str, Any],
        state: dict[str, Any],
        *,
        key: str | None,
        offset: int,
        limit: int,
        benchmark_rows: list[tuple[date, float]],
        benchmark_days: list[date],
        smallcap_rows: list[tuple[date, float]],
        smallcap_days: list[date],
        nasdaq_rows: list[tuple[date, float]],
        nasdaq_days: list[date],
        include_metrics: bool = False,
    ) -> dict[str, Any]:
        """组装单个模拟盘的列表项与（带 key 时的）详情字段。"""

        equity = state["equity"]
        initial = float(config["initial_cash"])
        value, drawdown = self._equity_stats(equity, initial)
        total_return = value / initial - 1
        positions = list(state["positions"].values())
        benchmark = self._benchmark(state, benchmark_rows, benchmark_days)
        smallcap = self._benchmark(
            state, smallcap_rows, smallcap_days, label=SMALLCAP_BENCHMARK_LABEL
        )
        nasdaq = self._benchmark(state, nasdaq_rows, nasdaq_days, label=NASDAQ_BENCHMARK_LABEL)
        holdings = self._holdings_benchmark(config, state)
        benchmark_return = series_return(benchmark)
        smallcap_return = series_return(smallcap)
        nasdaq_return = series_return(nasdaq)
        holdings_return = series_return(holdings)
        output: dict[str, Any] = {
            **config,
            "id": ident,
            "paused": state["paused"],
            "warning": state["warning"],
            "cash": state["cash"],
            "value": value,
            "total_return": total_return,
            "max_drawdown": drawdown,
            "equity": equity,
            "holding_count": len(positions),
            "max_positions": config.get("max_positions", DEFAULT_SLOTS),
            "turnover": sum(t["size"] * t["price"] for t in state["trades"]) / initial,
            "day_return": day_return(equity, initial),
            "benchmark_return": benchmark_return,
            "smallcap_return": smallcap_return,
            "nasdaq_return": nasdaq_return,
            "holdings_return": holdings_return,
            "benchmark_day_return": benchmark_day_return(benchmark, equity),
            "smallcap_day_return": benchmark_day_return(smallcap, equity),
            "nasdaq_day_return": benchmark_day_return(nasdaq, equity),
            "holdings_day_return": benchmark_day_return(holdings, equity),
            "excess_benchmark": total_return - benchmark_return
            if benchmark_return is not None
            else None,
            "excess_smallcap": total_return - smallcap_return
            if smallcap_return is not None
            else None,
            "excess_nasdaq": total_return - nasdaq_return if nasdaq_return is not None else None,
            "excess_holdings": total_return - holdings_return
            if holdings_return is not None
            else None,
        }
        if key is not None or include_metrics:
            output["metrics"] = detail_metrics(
                equity=equity,
                initial_cash=initial,
                cash=float(state["cash"]),
                trades=state["trades"],
                positions=positions,
                benchmark=benchmark,
                smallcap=smallcap,
                nasdaq=nasdaq,
                holdings=holdings,
                start_date=str(config.get("start_date") or "") or None,
            )
        if key is not None:
            output.update(
                self._account_detail(
                    config,
                    state,
                    positions=positions,
                    benchmark=benchmark,
                    smallcap=smallcap,
                    nasdaq=nasdaq,
                    holdings=holdings,
                    offset=offset,
                    limit=limit,
                )
            )
        return output

    def _account_detail(
        self,
        config: dict[str, Any],
        state: dict[str, Any],
        *,
        positions: list[dict[str, Any]],
        benchmark: dict[str, Any] | None,
        smallcap: dict[str, Any] | None,
        nasdaq: dict[str, Any] | None,
        holdings: dict[str, object] | None,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        """带 key 查看详情时附加持仓、成交、基准与明细指标。"""

        trades = self._named_trades(state["trades"], state["positions"])
        symbols = [
            (str(item.get("market") or ""), str(item.get("code") or "")) for item in positions
        ]
        return {
            "positions": self._positions_with_latest_change(positions),
            "trades_total": len(trades),
            "trades": list(reversed(trades))[offset : offset + limit],
            "all_trades": list(trades),
            "benchmark": benchmark,
            "smallcap_benchmark": smallcap,
            "nasdaq_benchmark": nasdaq,
            "holdings_benchmark": holdings,
            "market_cap_style": position_market_cap_style(
                positions, read_market_cap_snapshot(self.store, symbols)
            ),
            "next_actions": self._next_actions_safe(config, state),
        }

    @staticmethod
    def _benchmark(
        state: dict[str, Any],
        rows: list[tuple[date, float]],
        dates: list[date],
        *,
        label: str = BENCHMARK_LABEL,
    ) -> dict[str, Any] | None:
        """从成立日到最新净值日的前复权收盘；没同步过基准时返回 None。

        期初取首个净值日之前最近一根收盘：模拟盘首日是开盘买入，基准按前收
        持有，首个交易日的收益才能和策略放在同一窗口里比。
        """

        equity = state["equity"]
        if not equity:
            return None
        first = date.fromisoformat(equity[0]["date"])
        end = bisect_right(dates, date.fromisoformat(equity[-1]["date"]))
        index = bisect_left(dates, first, hi=end)
        if index >= end:
            return None
        if index > 0 and (first - dates[index - 1]).days <= 10:
            index -= 1
        rows = rows[index:end]
        return {
            "label": label,
            "dates": [day.isoformat() for day, _ in rows],
            "totals": [close for _, close in rows],
        }

    def _positions_with_latest_change(
        self, positions: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        refs = [
            InstrumentRef(market=row["market"], code=row["code"], instrument_type="stock")
            for row in positions
        ]
        bars = self.store.read_latest_bars(refs, count=2)
        changes: dict[tuple[str, str], tuple[str, float | None]] = {}
        if not bars.empty:
            for (market, code), group in bars.groupby(["market", "code"]):
                ordered = group.sort_values("date")
                last = ordered.iloc[-1]
                previous = float(ordered.iloc[-2]["close"]) if len(ordered) > 1 else 0.0
                current = float(last["close"])
                value = current / previous - 1 if previous > 0 and current > 0 else None
                changes[market, code] = (str(last["date"])[:10], value)
        results = []
        for row in positions:
            day, change = changes.get((row["market"], row["code"]), (None, None))
            results.append({**row, "latest_change_date": day, "latest_change_pct": change})
        return results

    def _holdings_benchmark(
        self, config: dict[str, Any], state: dict[str, Any]
    ) -> dict[str, object] | None:
        """同目标的「持仓中」全集等权线；只做参考，算不出来不挡详情。"""

        equity = state["equity"]
        if not equity:
            return None
        equity_dates = tuple(str(point["date"]) for point in equity)
        start = str(config.get("start_date") or "")
        key = (str(config["objective"]), start, equity_dates)
        now = monotonic()
        cached = self._holdings_cache.get(key)
        if cached is not None and now - cached[0] < 300:
            return cached[1]
        try:
            value = holdings_benchmark(
                self.store,
                objective=str(config["objective"]),
                equity_dates=equity_dates,
                start_date=start or None,
            )
        except Exception:  # noqa: BLE001 - 参考线失败不影响持仓与成交
            logger.exception("持仓等权基准计算失败")
            value = None
        if len(self._holdings_cache) >= 32:
            self._holdings_cache.clear()
        self._holdings_cache[key] = (now, value)
        return value

    def _quote_lookup(self, trade_day: date) -> Callable[[str], tuple[float, float] | None]:
        """返回按需查询当日开盘/收盘价的缓存函数。"""

        quotes: dict[str, tuple[float, float] | None] = {}

        def quote(symbol: str) -> tuple[float, float] | None:
            if symbol not in quotes:
                bars = self.store.read_bars(
                    symbol[:2], symbol[2:], start_date=trade_day, end_date=trade_day
                )
                prices = (
                    (float(bars.iloc[0]["open"]), float(bars.iloc[0]["close"]))
                    if not bars.empty
                    else None
                )
                quotes[symbol] = (
                    prices if prices and all(p > 0 and math.isfinite(p) for p in prices) else None
                )
            return quotes[symbol]

        return quote

    def _version_lookup(
        self, trade_day: date
    ) -> Callable[[dict[str, Any]], PortfolioBacktestConfig | None]:
        """返回按 tracking_version_id 缓存策略版本配置的查询函数。"""

        versions: dict[str, PortfolioBacktestConfig | None] = {}

        def version(row: dict[str, Any]) -> PortfolioBacktestConfig | None:
            key = row["tracking_version_id"]
            if key not in versions:
                versions[key] = self._version(row, trade_day)
            return versions[key]

        return version

    def _prepare_position(
        self,
        row: dict[str, Any],
        signal_day: date,
        pinned: PortfolioBacktestConfig,
    ) -> tuple[_StockSeries, _Position, pd.DataFrame] | None:
        """读取持仓行情并构建信号日回放上下文与持仓对象。"""

        ref = self.adapter.stock_ref("", cast(MarketCode, row["market"]), row["code"])
        raw = self.store.read_bars(row["market"], row["code"], end_date=signal_day)
        if raw.empty:
            return None
        context = self.engine._build_context(
            ref, replace(pinned, end_date=signal_day), None, frame=raw
        )
        if context is None:
            return None
        entry = int(row["entry_date"].replace("-", ""))
        position = _Position(
            market=row["market"],
            code=row["code"],
            instrument_type="stock",
            board=context.board,
            size=row["size"],
            entry_price=row["entry_price"],
            entry_date=entry,
            highest_price=row["highest_price"],
            buy_commission=0,
            buy_slippage=0,
            applied_corporate_actions=set(row["applied_corporate_actions"]),
        )
        return context, position, raw

    def _queue_position_exit(
        self,
        state: dict[str, Any],
        symbol: str,
        row: dict[str, Any],
        signal_day: date,
        *,
        context: _StockSeries,
        idx: int | None,
        position: _Position,
        pinned: PortfolioBacktestConfig,
        snapshot: set[str] | None,
        archived_versions: Mapping[str, str],
        archived_exits: Mapping[str, str],
        late_versions: set[str],
    ) -> None:
        """为持仓判定卖出信号并挂入次日开盘待执行队列。"""

        if symbol in state["pending"]:
            return
        cooldown = 0
        reason = archived_exits.get(symbol)
        if reason is None:
            if _strategy_replaced(symbol, row, snapshot, archived_versions, late_versions):
                reason = STRATEGY_REPLACED_REASON
            elif idx is not None:
                reason, cooldown = self._position_exit(
                    context,
                    idx,
                    position,
                    pinned,
                    opened_today=str(row["entry_date"]) == str(signal_day),
                )
        else:
            # 归档卖出直接执行，本地不再跑风控判定：按归档原因还原该版本的风控冷却。
            cooldown = _archived_exit_cooldown(reason, pinned)
        if reason:
            state["pending"][symbol] = {
                "signal_date": str(signal_day),
                "reason": reason,
                "cooldown": cooldown,
            }

    def _apply_execution_day_actions(
        self,
        state: dict[str, Any],
        symbol: str,
        position: _Position,
        context: _StockSeries,
        trade_day: date,
    ) -> None:
        """开盘除权只用于成交和记账，买卖决策的指标帧止于信号日。"""

        execution_day = int(trade_day.strftime("%Y%m%d"))
        action_context = replace(context, date_to_index={execution_day: 0})
        state["cash"] = self.engine._apply_corporate_actions(
            execution_day,
            {symbol: position},
            {symbol: action_context},
            state["cash"],
            {},
        )

    @staticmethod
    def _update_position_marks(
        row: dict[str, Any],
        raw: pd.DataFrame,
        position: _Position,
    ) -> None:
        """用信号日最后一根已完成收盘校正 mark 与持仓字段。"""

        # 暂停恢复时 mark 可能停在暂停前；用信号日最后一根已完成收盘校正权重口径。
        row["mark"] = float(raw.iloc[-1]["close"])
        row.update(
            size=position.size,
            highest_price=position.highest_price,
            entry_price=position.entry_price,
        )
        row["applied_corporate_actions"] = sorted(position.applied_corporate_actions)

    def _step(
        self,
        state: dict[str, Any],
        config: dict[str, Any],
        rows: list[dict[str, Any]],
        signal_day: date,
        trade_day: date,
        snapshot: set[str] | None,
        archived_versions: Mapping[str, str],
        archived_exits: Mapping[str, str],
        late_versions: set[str],
    ) -> None:
        quote = self._quote_lookup(trade_day)
        version = self._version_lookup(trade_day)
        self.engine._refresh_corporate_action_cache()
        for symbol, row in state["positions"].items():
            pinned = version(row)
            if pinned is None:
                raise ValueError(f"{symbol} 缺少建仓时的策略版本")
            prepared = self._prepare_position(row, signal_day, pinned)
            if prepared is None:
                continue
            context, position, raw = prepared
            day_number = int(signal_day.strftime("%Y%m%d"))
            idx = context.date_to_index.get(day_number)
            state["cash"] = self.engine._apply_corporate_actions(
                day_number, {symbol: position}, {symbol: context}, state["cash"], {}
            )
            self._queue_position_exit(
                state,
                symbol,
                row,
                signal_day,
                context=context,
                idx=idx,
                position=position,
                pinned=pinned,
                snapshot=snapshot,
                archived_versions=archived_versions,
                archived_exits=archived_exits,
                late_versions=late_versions,
            )
            if quote(symbol):
                self._apply_execution_day_actions(state, symbol, position, context, trade_day)
            self._update_position_marks(row, raw, position)
        slots = config.get("max_positions", DEFAULT_SLOTS)
        exposure_scale, exposure_reason = month_position_rule(config, trade_day)
        execute_orders(
            state,
            rank_buys(
                self._eligible_opening_buys(
                    [row for row in rows if row.get("tracking_version_id") not in late_versions]
                ),
                config,
            ),
            str(signal_day),
            str(trade_day),
            quote,
            version,
            slots=slots,
            rebalance=(
                rebalance_targets(
                    state,
                    slots,
                    float(config.get("rebalance_band_pct", DEFAULT_REBALANCE_BAND_PCT)) / 100,
                )
                if exposure_scale >= 1
                else None
            ),
            exposure_scale=exposure_scale,
            exposure_reason=exposure_reason,
            reentry_pending=month_reentry_pending(state, config),
        )
        state["equity"].append(
            {
                "date": str(trade_day),
                "value": state["cash"]
                + sum(p["size"] * p["mark"] for p in state["positions"].values()),
            }
        )
        state["cursor"] = str(signal_day)

    def advance(self) -> None:
        if not self.lock.acquire(blocking=False):
            return
        try:
            accounts = [row for row in self._read() if not row[2]["paused"]]
            if not accounts:
                return
            now = shanghai_now()
            observed = self.store.read_completed_trading_dates()
            completed = {
                day
                for day in observed
                if day < now.date() or (day == now.date() and now.time() >= time(15))
            }
            days: list[date] = []
            if completed:
                earliest = min(
                    date.fromisoformat(state["minimum_signal_date"]) for _, _, state in accounts
                )
                days = self._replay_days(earliest, completed)
            for key, config, state in accounts:
                try:
                    self._advance_account(key, config, state, days, completed)
                except Exception:  # noqa: BLE001 - 单个盘的错误不挡其他模拟盘推进。
                    logger.exception("榜单模拟盘推进失败: %s", key)
                    _, _, saved = self._read(key)[0]
                    saved["warning"] = "本轮推进暂不可用，已保留上次成功成交与净值"
                    self._save(key, saved)
        finally:
            self.lock.release()

    def _advance_account(
        self,
        key: str,
        config: dict[str, Any],
        state: dict[str, Any],
        days: list[date],
        completed: set[date],
    ) -> None:
        cursor = state["cursor"] or ""
        last_valued_day = state["equity"][-1]["date"] if state["equity"] else ""
        # Older versions advanced the cursor on a late archive without recording equity.
        # Resume from the last valued day so the skipped tail can be replayed once.
        if cursor and last_valued_day <= cursor:
            cursor = ""
        steps = list(
            islice(
                (
                    (signal_day, trade_day)
                    for signal_day, trade_day in zip(days, days[1:])
                    if str(signal_day) >= state["minimum_signal_date"]
                    and str(signal_day) > cursor
                    and str(trade_day) > last_valued_day
                ),
                20,
            )
        )
        if not steps:
            return
        with STATE_WRITE_LOCK, self.store.state_read_session() as connection:
            rows = connection.execute(
                "SELECT trade_date, entries_json FROM pool_simulation_signals "
                "WHERE objective = ? AND trade_date BETWEEN ? AND ?",
                [config["objective"], steps[0][0], steps[-1][0]],
            ).fetchall()
        archives = dict(rows)
        for signal_day, trade_day in steps:
            if trade_day not in completed:
                state["warning"] = f"等待 {trade_day} 的完整行情，尚未模拟成交"
                self._save(key, state)
                return
            if signal_day not in archives:
                state["warning"] = f"缺少 {signal_day} 的完整历史信号，等待补齐后继续"
                self._save(key, state)
                return
            data = json.loads(archives[signal_day])
            if int(data.get("rank_version") or 0) < required_rank_version(config["ranking"]):
                state["warning"] = f"{signal_day} 的归档缺少该排序所需指标，无法推进"
                self._save(key, state)
                return
            cutoff = datetime.combine(trade_day, EXECUTION_OPEN_TIME)
            self._step(
                state,
                config,
                data["buys"],
                signal_day,
                trade_day,
                _pool_snapshot(data),
                _archived_versions(data),
                _archived_exits(data),
                self._late_versions(data, cutoff),
            )
            state["warning"] = None
            self._save(key, state)

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.advance)
            except Exception:  # noqa: BLE001 - 保留上次已提交的模拟盘状态，下一轮重试。
                logger.exception("榜单模拟盘推进失败")
            await asyncio.sleep(60)
