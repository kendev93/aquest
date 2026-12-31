"""模拟盘对比基准：510300（沪深300ETF）、563300（中证2000ETF）与 159941（纳指ETF）前复权日线。

基准不进个股行情表：ETF 价格 3 位小数，和按 0.01 系数解析的个股日线不是
同一套口径，混进去会污染选股范围与指标。这里只存收盘价，全量覆盖写入；
前复权按最新除权基准重算，整表替换才不会留下两个基准拼接的历史。
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from aquest.market_data.market_caps import sync_market_cap_daily
from aquest.market_data.store import MarketDataStore

#: 前复权含分红再投资，口径接近沪深300全收益，仍扣 ETF 管理费与跟踪误差。
BENCHMARK_SYMBOL = "510300"
BENCHMARK_LABEL = "沪深300ETF 510300 · 前复权"
#: 小盘对比基准：中证2000 更贴近策略池综合榜的小市值暴露。
SMALLCAP_BENCHMARK_SYMBOL = "563300"
SMALLCAP_BENCHMARK_LABEL = "中证2000ETF 563300 · 前复权"
#: 纳斯达克100的境内 ETF 对比线；同样取前复权收盘。
NASDAQ_BENCHMARK_SYMBOL = "159941"
NASDAQ_BENCHMARK_LABEL = "纳指ETF 159941 · 前复权"
BENCHMARK_START_DATE = date(2015, 1, 1)
BENCHMARK_FETCH_TIMEOUT_SECONDS = 30.0
#: 最近一次基准同步结果写进行情库 ``data_meta``；行情页据此常驻展示成功/失败，
#: 不再只留在那条同步任务的结果字段里被下一次刷新盖掉。
BENCHMARK_SYNC_META_KEY = "benchmark_sync_last_result"
#: 全 A 股流通市值快照（亿元）缓存；模拟盘详情据此展示持仓市值分布。
MARKET_CAP_SNAPSHOT_META_KEY = "market_cap_snapshot"


@dataclass(frozen=True)
class BenchmarkSpec:
    """一条模拟盘对比基准：证券代码与展示名称。"""

    symbol: str
    label: str


#: 需要同步和展示的全部外部基准，顺序即页面展示顺序。
BENCHMARK_SPECS: tuple[BenchmarkSpec, ...] = (
    BenchmarkSpec(symbol=BENCHMARK_SYMBOL, label=BENCHMARK_LABEL),
    BenchmarkSpec(symbol=SMALLCAP_BENCHMARK_SYMBOL, label=SMALLCAP_BENCHMARK_LABEL),
    BenchmarkSpec(symbol=NASDAQ_BENCHMARK_SYMBOL, label=NASDAQ_BENCHMARK_LABEL),
)


class BenchmarkFetcher(Protocol):
    def __call__(
        self,
        start_date: date,
        end_date: date,
        *,
        timeout: float = BENCHMARK_FETCH_TIMEOUT_SECONDS,
        symbol: str = BENCHMARK_SYMBOL,
    ) -> Sequence[tuple[date, float]]: ...


class BenchmarkSyncError(RuntimeError):
    """基准取不到或落库失败；调用方决定是报错还是只记日志。"""


def refresh_benchmark_bars(
    store: MarketDataStore,
    fetcher: BenchmarkFetcher,
    *,
    today: date,
    timeout: float = BENCHMARK_FETCH_TIMEOUT_SECONDS,
    symbol: str = BENCHMARK_SYMBOL,
) -> int:
    """拉取 2015 至今指定基准的前复权日线并整表替换；返回写入根数。"""

    try:
        fetched = fetcher(BENCHMARK_START_DATE, today, timeout=timeout, symbol=symbol)
    except Exception as exc:
        raise BenchmarkSyncError(f"基准行情下载失败：{exc}") from exc
    closes: dict[date, float] = {}
    for bar_date, close in fetched:
        if not isinstance(bar_date, date) or not BENCHMARK_START_DATE <= bar_date <= today:
            continue
        value = float(close)
        if not math.isfinite(value) or value <= 0:
            continue
        closes[bar_date] = value
    if not closes:
        raise BenchmarkSyncError("基准行情没有返回有效日线")
    rows = sorted(closes.items())
    try:
        return store.replace_benchmark_bars(symbol, rows)
    except Exception as exc:
        raise BenchmarkSyncError(f"基准行情写入失败：{exc}") from exc


def refresh_market_cap_snapshot(
    store: MarketDataStore,
    source: object,
    *,
    as_of: date,
) -> int:
    """刷新全 A 股流通市值快照并写入 ``data_meta``；失败只记日志，不影响基准同步。"""

    fetcher = getattr(source, "fetch_market_caps", None)
    if not callable(fetcher):
        return 0
    try:
        raw = fetcher()
    except Exception as exc:  # noqa: BLE001 - 市值快照是附加展示信息，失败不拖垮行情同步
        logging.getLogger(__name__).warning("市值快照刷新失败：%s", str(exc)[:200])
        return 0
    if not isinstance(raw, dict):
        return 0
    caps: dict[str, float] = {}
    for symbol, value in raw.items():
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if isinstance(symbol, str) and symbol and math.isfinite(number) and number > 0:
            caps[symbol] = round(number, 4)
    if not caps:
        return 0
    payload = {"as_of": as_of.isoformat(), "float_mv": caps}
    try:
        store.set_meta(
            MARKET_CAP_SNAPSHOT_META_KEY,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
    except Exception:  # noqa: BLE001 - 附加快照写失败不影响主流程
        logging.getLogger(__name__).warning("市值快照写入失败", exc_info=True)
        return 0
    return len(caps)


def sync_benchmark(
    store: MarketDataStore,
    source: object,
    *,
    now: datetime,
    end_date: date | None = None,
) -> dict[str, object]:
    """刷新全部模拟盘基准并记录行情页使用的同步结果。"""

    fetcher = getattr(source, "fetch_benchmark_bars", None)
    series: dict[str, dict[str, object]] = {}
    if not callable(fetcher):
        for spec in BENCHMARK_SPECS:
            series[spec.symbol] = {
                "symbol": spec.symbol,
                "label": spec.label,
                "status": "skipped",
                "message": "当前行情源不支持基准行情",
            }
        result: dict[str, object] = {
            "status": "skipped",
            "message": "当前行情源不支持基准行情",
            "series": series,
        }
    else:
        total_bars = 0
        failures: list[str] = []
        for spec in BENCHMARK_SPECS:
            try:
                rows = refresh_benchmark_bars(
                    store,
                    fetcher,
                    today=end_date or now.date(),
                    symbol=spec.symbol,
                )
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "基准行情刷新失败（%s）：%s", spec.symbol, str(exc)[:200]
                )
                failures.append(f"{spec.label}：{exc}")
                series[spec.symbol] = {
                    "symbol": spec.symbol,
                    "label": spec.label,
                    "status": "failed",
                    "message": str(exc),
                }
            else:
                total_bars += rows
                series[spec.symbol] = {
                    "symbol": spec.symbol,
                    "label": spec.label,
                    "status": "ok",
                    "bars": rows,
                }
        result = {
            "status": "failed" if failures else "ok",
            "bars": total_bars,
            "series": series,
        }
        if failures:
            result["message"] = "基准行情刷新失败：" + "；".join(failures)
    refresh_market_cap_snapshot(store, source, as_of=end_date or now.date())
    resolved_cap_date = end_date or store.latest_trade_date() or now.date()
    result["market_cap"] = sync_market_cap_daily(
        store, source, trade_date=resolved_cap_date, now=now
    )
    try:
        store.set_meta(
            BENCHMARK_SYNC_META_KEY,
            json.dumps({**result, "finished_at": now.isoformat()}, ensure_ascii=False),
        )
    except Exception:
        logging.getLogger(__name__).debug("记录基准同步结果失败", exc_info=True)
    return result
