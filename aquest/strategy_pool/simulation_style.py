"""模拟盘持仓的流通市值分布统计。"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Mapping, Sequence
from typing import Any

from aquest.market_data.benchmark import MARKET_CAP_SNAPSHOT_META_KEY

#: 市值分桶（亿元，左闭右开），与策略池小盘暴露分析口径一致。
MARKET_CAP_BUCKETS: tuple[tuple[str, str, float, float], ...] = (
    ("lt20", "<20亿", 0.0, 20.0),
    ("20_50", "20-50亿", 20.0, 50.0),
    ("50_100", "50-100亿", 50.0, 100.0),
    ("100_300", "100-300亿", 100.0, 300.0),
    ("ge300", "≥300亿", 300.0, math.inf),
)


def read_market_cap_snapshot(
    store: Any,
    symbols: Sequence[tuple[str, str]] | None = None,
) -> tuple[str | None, dict[str, float]]:
    """读取行情库里的流通市值：优先按日历史表最新一天，缺失时回退旧快照。

    Args:
        store: 行情数据存储对象；新库提供 ``read_latest_market_caps``，
            旧库或测试替身只提供 ``get_meta``。
        symbols: 需要查询的 ``(market, code)`` 列表；不传时读取全市场最新一天。

    Returns:
        ``(as_of, {symbol: 流通市值亿元})``；无数据或格式损坏时返回 ``(None, {})``。
    """

    reader = getattr(store, "read_latest_market_caps", None)
    if callable(reader):
        try:
            raw_date, raw_caps = reader(symbols)
        except Exception:  # noqa: BLE001 - 展示数据失败时退回旧快照
            raw_date, raw_caps = None, {}
        if isinstance(raw_caps, Mapping) and raw_caps:
            caps: dict[str, float] = {}
            for symbol, value in raw_caps.items():
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    continue
                if isinstance(symbol, str) and symbol and math.isfinite(number) and number > 0:
                    caps[symbol] = number
            if caps:
                as_of = (
                    raw_date.isoformat()
                    if hasattr(raw_date, "isoformat")
                    else raw_date
                    if isinstance(raw_date, str)
                    else None
                )
                return as_of, caps

    try:
        raw = store.get_meta(MARKET_CAP_SNAPSHOT_META_KEY)
    except Exception:  # noqa: BLE001 - 快照是可选的展示数据
        return None, {}
    if not raw:
        return None, {}
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None, {}
    if not isinstance(payload, Mapping):
        return None, {}
    raw_as_of = payload.get("as_of")
    as_of = raw_as_of if isinstance(raw_as_of, str) else None
    items = payload.get("float_mv")
    caps = {}
    if isinstance(items, Mapping):
        for symbol, value in items.items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if isinstance(symbol, str) and symbol and math.isfinite(number) and number > 0:
                caps[symbol] = number
    return as_of, caps


def position_market_cap_style(
    positions: Sequence[Mapping[str, Any]],
    snapshot: tuple[str | None, Mapping[str, float]],
) -> dict[str, object] | None:
    """计算当前持仓的流通市值分布。

    Args:
        positions: 模拟盘当前持仓列表（含 ``market``、``code``、``name``）。
        snapshot: ``read_market_cap_snapshot`` 返回的日期与市值映射。

    Returns:
        包含中位数、均值、分桶与逐仓市值的字典；无有效持仓或快照时返回 None。
    """

    as_of, caps = snapshot
    matched: list[tuple[float, dict[str, object]]] = []
    for position in positions:
        symbol = f"{position.get('market', '')}{position.get('code', '')}"
        value = caps.get(symbol)
        if value is None:
            continue
        matched.append(
            (
                value,
                {"symbol": symbol, "name": position.get("name"), "float_mv": round(value, 2)},
            )
        )
    if not matched:
        return None
    values = sorted(value for value, _ in matched)
    count = len(values)
    buckets = []
    for key, label, lower, upper in MARKET_CAP_BUCKETS:
        hits = sum(1 for value in values if lower <= value < upper)
        buckets.append(
            {
                "key": key,
                "label": label,
                "count": hits,
                "ratio": round(hits / count, 4),
            }
        )
    rows = [row for _, row in sorted(matched, key=lambda item: item[0], reverse=True)]
    return {
        "as_of": as_of,
        "count": count,
        "covered": count,
        "total_positions": len(positions),
        "median_mv": round(float(statistics.median(values)), 2),
        "mean_mv": round(float(statistics.fmean(values)), 2),
        "buckets": buckets,
        "positions": rows,
    }
