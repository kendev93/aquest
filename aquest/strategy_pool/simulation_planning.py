"""Next-day action preview and per-position exit planning for pool simulations."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.models import InstrumentRef, MarketCode
from aquest.market_data.risk_warning import is_risk_warning_name
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import STATE_WRITE_LOCK
from aquest.portfolio_backtest.context import _StockSeries
from aquest.portfolio_backtest.models import PortfolioBacktestConfig
from aquest.portfolio_backtest.risk import _risk_trigger, _risk_trigger_label
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.portfolio_backtest.simulation_models import _Position
from aquest.web.schemas import PortfolioBacktestRequest

from .signal_session import execution_cutoff
from .simulation_archive import required_rank_version
from .simulation_orders import (
    DEFAULT_REBALANCE_BAND_PCT,
    DEFAULT_SLOTS,
    MONTH_EMPTY_REASON,
    MONTH_REDUCED_REASON,
    STRATEGY_REPLACED_REASON,
    _archived_exits,
    _archived_versions,
    _fresh_buys,
    _pool_snapshot,
    _strategy_replaced,
    _symbol,
    month_position_rule,
    month_reentry_pending,
    rank_buys,
    rebalance_targets,
)
from .store import StrategyPoolStore

logger = logging.getLogger(__name__)

#: 归档卖出只带中文原因：风控退出按原因找回同一版本生效配置里的冷却天数。
_ARCHIVED_RISK_COOLDOWN_FIELDS: dict[str, str] = {
    _risk_trigger_label("stop_loss"): "stop_loss_cooldown_days",
    _risk_trigger_label("take_profit"): "take_profit_cooldown_days",
    _risk_trigger_label("trailing_stop"): "trailing_stop_cooldown_days",
}


def _archived_exit_cooldown(reason: str, pinned: PortfolioBacktestConfig) -> int:
    """按归档卖出原因还原风控冷却天数；非风控退出返回 0。

    策略池逐股账户的持仓起点与模拟盘不同，模拟盘直接执行归档卖出时不会再跑
    本地风控判定；若不从原因还原，归档路径上的风控冷却期会恒为 0 天，止损后
    下一交易日就能重新买回同一只标的。

    Args:
        reason: 归档里的中文卖出原因（如「止损」「止盈」「移动止盈」）。
        pinned: 该持仓建仓版本当前生效的风控配置。

    Returns:
        对应的冷却交易日数；非风控退出或未配置冷却时为 0。
    """

    field = _ARCHIVED_RISK_COOLDOWN_FIELDS.get(reason)
    if field is None:
        return 0
    return max(0, int(getattr(pinned, field, 0) or 0))


class _SimulationPlanningMixin:
    """Order preview and exit planning shared by the pool simulation engine."""

    store: MarketDataStore
    adapter: StoreMarketDataAdapter
    engine: PortfolioBacktestService

    def _next_actions_safe(
        self, config: dict[str, Any], state: dict[str, Any]
    ) -> dict[str, object] | None:
        try:
            return self._next_actions(config, state)
        except Exception:  # noqa: BLE001 - 操作预览失败不影响持仓与成交
            logger.exception("下个交易日操作预览失败")
            return None

    def _next_actions(
        self, config: dict[str, Any], state: dict[str, Any]
    ) -> dict[str, object] | None:
        """基于下一份还没消化的收盘信号，列出下一交易日开盘会执行的操作。

        与 ``_step`` 用同一套离场判定和榜单排序；只做预览，不改任何状态。
        """

        with STATE_WRITE_LOCK, self.store.state_read_session() as connection:
            row = connection.execute(
                "SELECT trade_date, entries_json FROM pool_simulation_signals "
                "WHERE objective = ? AND trade_date >= ? AND trade_date > ? "
                "ORDER BY trade_date ASC LIMIT 1",
                [
                    config["objective"],
                    state["minimum_signal_date"],
                    state.get("cursor") or "1900-01-01",
                ],
            ).fetchone()
        if row is None:
            return None
        signal_day = row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0])[:10])
        try:
            data = json.loads(row[1])
        except (TypeError, ValueError):
            return None
        if int(data.get("rank_version") or 0) < required_rank_version(config["ranking"]):
            return {
                "signal_date": signal_day.isoformat(),
                "actions": [],
                "warning": "该日的信号归档缺少当前排序所需的指标，暂时无法推进",
            }
        slots = int(config.get("max_positions", DEFAULT_SLOTS))
        cutoff = execution_cutoff(self.store, signal_day)
        trade_day = cutoff.date() if cutoff is not None else signal_day + timedelta(days=1)
        exposure_scale, exposure_reason = month_position_rule(config, trade_day)
        self.engine._refresh_corporate_action_cache()
        snapshot = _pool_snapshot(data)
        archived_versions = _archived_versions(data)
        archived_exits = _archived_exits(data)
        late_versions = self._late_versions(data, cutoff)
        if exposure_scale <= 0:
            reason = exposure_reason or MONTH_EMPTY_REASON
            actions = [
                {
                    "direction": "SELL",
                    "symbol": symbol,
                    "name": position.get("name"),
                    "reason": reason,
                    "kind": "exit",
                }
                for symbol, position in state["positions"].items()
            ]
            warning = (
                "模拟盘已暂停，恢复后才会执行"
                if state["paused"]
                else f"月份规则：{trade_day.month}月空仓，本月不执行买入"
            )
            return {
                "signal_date": signal_day.isoformat(),
                "actions": actions,
                "warning": warning,
            }
        actions, remaining, sold = self._plan_position_exits(
            state,
            signal_day=signal_day,
            snapshot=snapshot,
            archived_versions=archived_versions,
            archived_exits=archived_exits,
            late_versions=late_versions,
        )
        available = min(
            slots - len(remaining),
            slots if not state["started"] or month_reentry_pending(state, config) else len(sold),
        )
        actions.extend(
            self._plan_entry_actions(
                data,
                state,
                config,
                available=available,
                held=set(remaining),
                sold=sold,
                late_versions=late_versions,
            )
        )
        actions.extend(
            self._plan_rebalance_actions(
                state,
                config,
                slots,
                signal_day,
                sold,
                exposure_scale=exposure_scale,
                exposure_reason=exposure_reason,
            )
        )
        return {
            "signal_date": signal_day.isoformat(),
            "actions": actions,
            "warning": "模拟盘已暂停，恢复后才会执行" if state["paused"] else None,
        }

    def _plan_position_exits(
        self,
        state: dict[str, Any],
        *,
        signal_day: date,
        snapshot: set[str] | None,
        archived_versions: dict[str, str],
        archived_exits: dict[str, str],
        late_versions: set[str],
    ) -> tuple[list[dict[str, object]], dict[str, dict[str, Any]], set[str]]:
        """生成持仓的卖出预览，返回（卖出动作, 保留持仓, 已卖出集合）。"""

        actions: list[dict[str, object]] = []
        remaining: dict[str, dict[str, Any]] = {}
        sold: set[str] = set()
        for symbol, position in state["positions"].items():
            if symbol in archived_exits:
                reason: str | None = archived_exits[symbol]
            elif _strategy_replaced(symbol, position, snapshot, archived_versions, late_versions):
                reason = STRATEGY_REPLACED_REASON
            else:
                reason = self._plan_exit(position, signal_day)
            if reason is None:
                remaining[symbol] = position
                continue
            actions.append(
                {
                    "direction": "SELL",
                    "symbol": symbol,
                    "name": position.get("name"),
                    "reason": reason,
                    "kind": "exit",
                }
            )
            sold.add(symbol)
        return actions, remaining, sold

    def _plan_entry_actions(
        self,
        data: Mapping[str, Any],
        state: dict[str, Any],
        config: dict[str, Any],
        *,
        available: int,
        held: set[str],
        sold: set[str],
        late_versions: set[str],
    ) -> list[dict[str, object]]:
        """按买入榜与剩余名额生成建仓预览。"""

        actions: list[dict[str, object]] = []
        for rank, candidate in enumerate(
            rank_buys(
                self._eligible_opening_buys(
                    [
                        row
                        for row in (data.get("buys") or [])
                        if row.get("tracking_version_id") not in late_versions
                    ]
                ),
                config,
            ),
            start=1,
        ):
            if available <= 0:
                break
            symbol = _symbol(candidate)
            if symbol in held or symbol in sold or state["cooldown"].get(symbol, 0):
                continue
            actions.append(
                {
                    "direction": "BUY",
                    "symbol": symbol,
                    "name": candidate.get("name"),
                    "reason": f"买入榜第 {rank} 名",
                    "kind": "entry",
                }
            )
            available -= 1
        return actions

    def _plan_rebalance_actions(
        self,
        state: dict[str, Any],
        config: dict[str, Any],
        slots: int,
        signal_day: date,
        sold: set[str],
        *,
        exposure_scale: float = 1.0,
        exposure_reason: str | None = None,
    ) -> list[dict[str, object]]:
        """用信号日收盘价重算再平衡目标并生成调仓预览。"""

        # 再平衡也用信号日收盘价重算权重，和执行时的判定同一口径：已排队卖出的仓位
        # 仍留在总权益里，只是不参与再平衡（直接把它的市值从分母拿掉会误判其余超配）。
        plan_positions = {symbol: dict(position) for symbol, position in state["positions"].items()}
        refs = [
            InstrumentRef(market=position["market"], code=position["code"], instrument_type="stock")
            for position in plan_positions.values()
        ]
        bars = self.store.read_many_bars(refs, start_date=signal_day, end_date=signal_day)
        for bar in bars.itertuples(index=False):
            symbol = f"{bar.market}{bar.code}"
            plan_positions[symbol]["mark"] = float(bar.close)
        if exposure_scale < 1:
            equity = state["cash"] + sum(
                position["size"] * position["mark"] for position in plan_positions.values()
            )
            targets = {
                symbol: equity * exposure_scale / slots
                for symbol in plan_positions
                if symbol not in sold
            }
        else:
            targets = rebalance_targets(
                {
                    "positions": plan_positions,
                    "pending": dict.fromkeys(sold, {}),
                    "cash": state["cash"],
                },
                slots,
                float(config.get("rebalance_band_pct", DEFAULT_REBALANCE_BAND_PCT)) / 100,
            )
        actions: list[dict[str, object]] = []
        for symbol, target in targets.items():
            position = plan_positions[symbol]
            value = position["size"] * position["mark"]
            overweight = value > target
            if exposure_scale < 1:
                if not overweight and target - value <= max(1.0, target * 0.02):
                    continue
                reason = exposure_reason or MONTH_REDUCED_REASON if overweight else "再平衡补仓"
            else:
                reason = "再平衡减仓" if overweight else "再平衡补仓"
            actions.append(
                {
                    "direction": "SELL" if overweight else "BUY",
                    "symbol": symbol,
                    "name": position.get("name"),
                    "reason": reason,
                    "kind": "rebalance",
                }
            )
        return actions

    def _eligible_opening_buys(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        candidates = _fresh_buys(rows)
        if not candidates:
            return candidates
        settings = StrategyPoolStore(self.store).read_research_settings()
        if not (settings or {}).get("exclude_st"):
            return candidates
        names = self.store.instrument_names((row["market"], row["code"]) for row in candidates)
        return [
            row
            for row in candidates
            if not is_risk_warning_name(names.get((row["market"], row["code"])) or row.get("name"))
        ]

    def _plan_exit(self, row: dict[str, Any], signal_day: date) -> str | None:
        pinned = self._version(row, signal_day)
        if pinned is None:
            return None
        ref = self.adapter.stock_ref("", cast(MarketCode, row["market"]), row["code"])
        raw = self.store.read_bars(row["market"], row["code"], end_date=signal_day)
        if raw.empty:
            return None
        context = self.engine._build_context(
            ref, replace(pinned, end_date=signal_day), None, frame=raw
        )
        if context is None:
            return None
        idx = context.date_to_index.get(int(signal_day.strftime("%Y%m%d")))
        if idx is None:
            return None
        position = _Position(
            market=row["market"],
            code=row["code"],
            instrument_type="stock",
            board=context.board,
            size=row["size"],
            entry_price=row["entry_price"],
            entry_date=int(str(row["entry_date"]).replace("-", "")),
            highest_price=row["highest_price"],
            buy_commission=0,
            buy_slippage=0,
            applied_corporate_actions=set(row["applied_corporate_actions"]),
        )
        reason, _ = self._position_exit(
            context,
            idx,
            position,
            pinned,
            opened_today=str(row.get("entry_date")) == str(signal_day),
        )
        return reason

    def _position_exit(
        self,
        context: _StockSeries,
        idx: int,
        position: _Position,
        pinned: PortfolioBacktestConfig,
        *,
        opened_today: bool,
    ) -> tuple[str | None, int]:
        # A position opened today can match its sell rule, but cannot trigger risk exits yet.
        if not opened_today:
            trigger = _risk_trigger(context, idx, position, pinned)
            if trigger:
                return _risk_trigger_label(trigger[0]), trigger[1]
        if bool(context.sell_mask[idx]):
            return "卖出条件", 0
        if pinned.max_hold_days and self.engine._held_enough_bars(
            context, position, idx, pinned.max_hold_days
        ):
            return "持有到期", 0
        return None, 0

    def _late_versions(
        self,
        data: dict[str, Any],
        cutoff: datetime | None,
    ) -> set[str]:
        """归档里在执行时点之后才创建的策略版本。

        版本更新只限制「当天更新的策略版本」：它在执行日 09:15 之后创建时，不能
        用于该日开盘的买入或换策，下个交易日才生效。补历史信号（版本在窗口前
        就已存在）不受影响。
        """

        if cutoff is None:
            return set()
        version_ids = {
            row["tracking_version_id"]
            for key in ("buys", "exits")
            for row in (data.get(key) or [])
            if isinstance(row, dict) and isinstance(row.get("tracking_version_id"), str)
        }
        if not version_ids:
            return set()
        placeholders = ",".join("?" for _ in version_ids)
        with STATE_WRITE_LOCK, self.store.state_read_session() as connection:
            rows = connection.execute(
                f"SELECT version_id, created_at FROM pool_tracking_versions "
                f"WHERE version_id IN ({placeholders})",
                list(version_ids),
            ).fetchall()
        late: set[str] = set()
        for version_id, created_at in rows:
            try:
                created = datetime.fromisoformat(str(created_at))
            except ValueError:
                continue
            if created.tzinfo is not None:
                created = created.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
            if created >= cutoff:
                late.add(str(version_id))
        return late

    def _version(self, row: dict[str, Any], day: date) -> PortfolioBacktestConfig | None:
        with STATE_WRITE_LOCK, self.store.state_read_session() as connection:
            found = connection.execute(
                "SELECT candidate_json FROM pool_tracking_versions "
                "WHERE version_id = ? AND market = ? AND code = ?",
                [row["tracking_version_id"], row["market"], row["code"]],
            ).fetchone()
        if found is None:
            return None
        candidate = json.loads(found[0])
        payload = dict(candidate["config"])
        payload.update(
            universe="codes",
            codes=[f"{row['market']}:{row['code']}"],
            selected_signals=[],
            ranking_value=None,
            max_positions=1,
            single_security_mode=True,
            date_mode="custom",
            start_date=row.get("entry_date", str(day)),
            end_date=str(day),
            buy_rule=candidate.get("buy_rule") or payload.get("buy_rule"),
            sell_rule=candidate.get("sell_rule") or payload.get("sell_rule"),
        )
        fields = PortfolioBacktestRequest.model_fields
        return PortfolioBacktestRequest.model_validate(
            {key: value for key, value in payload.items() if key in fields}
        ).to_config()
