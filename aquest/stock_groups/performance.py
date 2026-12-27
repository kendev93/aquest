"""Basket observation maths: what a group of stocks did after it was saved.

口径（和组合回测的基准严格一致，见 ``portfolio_backtest/benchmark.py``）：

- **等权买入持有**：起点按收盘价每只各买等额金额，之后不动，一直拿到最后一天。
  不是每日再平衡——再平衡会让权重每天往回拉，那是另一种策略，不该混进观察里。
- **起点必须有价**：起点当天没有收盘价的标的直接出局（新股、停牌）。用后面才有的
  价格回填等于默认「停牌之前也买得到」，把幸存者偏差塞进结论。
- **缺失日沿用前收盘价**：停牌期间价格没动，收益就是 0，不是跳过。
- **不计摩擦**：这是观察标尺不是可交易策略，加佣金印花税只会让两条曲线的口径
  不一致。
- **价格按分红送转校正**（分红再投资口径）：持有者会收到现金分红，用不复权收盘
  价会把这部分收益全部抹掉，长期看基准被系统性低估，"跑赢基准"就失去意义。

全市场对照用的是同一个函数、同一套规则，所以两边的数字可以直接相减。这条不是
洁癖：两边各算一套的话，同一只票在「组合回测」和「股票组」两页上会给出不同的
最大回撤，而这种差异没人会去查。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Final, cast

import numpy as np
import pandas as pd

from aquest.market_data.adjustment import CorporateAction, build_factor_series
from aquest.market_data.models import InstrumentRef, MarketCode
from aquest.market_data.store_corporate_actions import corporate_actions_from_frame
from aquest.portfolio_backtest.benchmark import curve_performance

from .models import (
    MIN_TRADING_DAYS,
    PERMANENT_GAP_DAYS,
    BasketCurve,
    GroupMember,
    MemberSpread,
)

_INITIAL_CASH: Final = 1.0


def _symbol_keys(frame: pd.DataFrame) -> tuple[np.ndarray, list[str]]:
    """把行情行编码成「市场:代码」的整数分组号与唯一键列表。

    全市场两年日线有两百多万行，逐行拼字符串再做 factorize 要 0.6 秒以上。这里分别
    对市场和代码做因子化，用整数组合出 (市场, 代码) 对，只对唯一对拼字符串；市场
    统一转大写后再合并，保证 ``sh`` 与 ``SH`` 落到同一个键。

    Args:
        frame: 至少包含 ``market`` 与 ``code`` 两列的行情长表。

    Returns:
        ``(codes, keys)``：``codes`` 为每行的分组编号（空值为 ``-1``），``keys`` 为
        按首次出现顺序排列的唯一 ``市场:代码`` 字符串列表。
    """

    market_codes, market_values = pd.factorize(frame["market"])
    code_codes, code_values = pd.factorize(frame["code"])
    normalized: dict[str, int] = {}
    market_remap = np.empty(len(market_values), dtype=np.int64)
    market_names: list[str] = []
    for index, value in enumerate(market_values):
        text = str(value).upper()
        target = normalized.get(text)
        if target is None:
            target = len(market_names)
            normalized[text] = target
            market_names.append(text)
        market_remap[index] = target
    width = max(1, len(code_values))
    valid = (market_codes >= 0) & (code_codes >= 0)
    if bool(valid.all()):
        combined = market_remap[market_codes] * width + code_codes
        pair_codes, pair_values = pd.factorize(combined)
    else:
        valid_combined = market_remap[market_codes[valid]] * width + code_codes[valid]
        valid_codes, pair_values = pd.factorize(valid_combined)
        pair_codes = np.full(len(frame), -1, dtype=valid_codes.dtype)
        pair_codes[valid] = valid_codes
    pair_markets, pair_code_index = np.divmod(pair_values, width)
    keys = [
        f"{market_names[int(market_index)]}:{code_values[int(code_index)]}"
        for market_index, code_index in zip(pair_markets, pair_code_index)
    ]
    return pair_codes, keys


def adjust_closes_for_dividends(
    frame: pd.DataFrame,
    actions_by_key: Mapping[str, Sequence[CorporateAction]],
) -> pd.DataFrame:
    """把长表里的 close 按各自标的的除权事件校正（返回新的 frame）。

    为什么这里要复权：这一组曲线回答的是"这批票拿到现在是什么样"，而持有者会收到
    现金分红。用不复权收盘价会把这部分收益全部抹掉，长期来看基准被系统性低估——
    **必须与 ``portfolio_backtest/benchmark.py`` 同一口径**，否则同一批票在「组合
    回测」和「股票组」两页上会给出不同的收益。

    如果传入开盘价，也使用同一日的复权因子。
    没有事件的标的保持原值（``build_factor_series`` 返回全 1）。
    """

    if frame.empty or not actions_by_key:
        return frame
    date_column = "date" if "date" in frame.columns else "trade_date"
    if date_column not in frame.columns or "close" not in frame.columns:
        return frame
    codes, keys = _symbol_keys(frame)
    factors = np.ones(len(frame), dtype=float)
    date_values = frame[date_column].to_numpy()
    # 先按标的把所有行号排好，再只对带除权事件的标的分段计算因子。原来的写法对每个
    # 事件标的都做一次全表布尔掩码，全市场 5000 只 × 两年日线会退化成百亿次比较。
    order = np.argsort(codes, kind="stable")
    sorted_codes = codes[order]
    boundaries = np.searchsorted(sorted_codes, np.arange(len(keys) + 1))
    for index, key in enumerate(keys):
        actions = actions_by_key.get(key)
        if not actions:
            continue
        start, stop = int(boundaries[index]), int(boundaries[index + 1])
        if start >= stop:
            continue
        positions = order[start:stop]
        position_dates = date_values[positions]
        # build_factor_series 用 searchsorted 要求日期升序；read_close_matrix 不保证
        # 全表行序，这里只对确实乱序的标的补一次排序，已升序时零额外开销。
        if position_dates.size > 1 and np.any(position_dates[1:] < position_dates[:-1]):
            sort_order = np.argsort(position_dates, kind="stable")
            positions = positions[sort_order]
            position_dates = position_dates[sort_order]
        factors[positions] = build_factor_series(position_dates, tuple(actions))
    result = frame.copy()
    for column in ("open", "close"):
        if column in result:
            result[column] = pd.to_numeric(result[column], errors="coerce") * factors
    return result


def pivot_closes(frame: pd.DataFrame) -> pd.DataFrame:
    """Turn a long ``market/code/trade_date/close`` frame into a date x symbol matrix.

    列键用 ``市场:代码`` 拼成字符串而不是 MultiIndex：后面要按成员列表取子集、
    要跟成员的名字对上，字符串键比元组键省一堆转换。
    """

    # 存储层统一把 trade_date 重命名成 date（见 store_base._frame_from_query），
    # 两种名字都认，免得换了调用入口就静默返回空。
    if frame.empty:
        return pd.DataFrame()
    date_column = "date" if "date" in frame.columns else "trade_date"
    if date_column not in frame.columns:
        return pd.DataFrame()
    day_numbers = pd.to_numeric(_as_day_numbers(frame[date_column]), errors="coerce")
    codes, keys = _symbol_keys(frame)
    day_values = day_numbers.to_numpy(dtype="float64", na_value=np.nan)
    closes = pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype=float)
    valid = ~np.isnan(day_values) & (codes >= 0)
    if not bool(valid.any()):
        return pd.DataFrame()
    if not bool(valid.all()):
        day_values = day_values[valid]
        codes = codes[valid]
        closes = closes[valid]
    days, day_codes = np.unique(day_values.astype(np.int64), return_inverse=True)
    # 列按字典序排，和原来 groupby(sort=True).unstack() 的列顺序保持一致。
    key_order = np.argsort(np.asarray(keys, dtype=object), kind="stable")
    column_order = np.empty(len(keys), dtype=np.int64)
    column_order[key_order] = np.arange(len(keys))
    columns = [keys[int(index)] for index in key_order]
    width = len(keys)
    flat = day_codes.astype(np.int64) * width + column_order[codes]
    size = len(days) * width
    # 同一 (交易日, 标的) 理论上唯一，这里仍按均值口径处理重复行，与旧实现一致。
    close_valid = ~np.isnan(closes)
    sums = np.bincount(flat[close_valid], weights=closes[close_valid], minlength=size)
    counts = np.bincount(flat[close_valid], minlength=size)
    values = np.full(size, np.nan, dtype=float)
    filled = counts > 0
    values[filled] = sums[filled] / counts[filled]
    return pd.DataFrame(
        values.reshape(len(days), width),
        index=pd.Index(days, dtype="Int64"),
        columns=pd.Index(columns, dtype="str"),
    )


#: 批量查事件时一次带多少只标的。全市场约 5000 只，一次性拼成 OR 条件会让 SQL
#: 又长又慢，拆开走反而更快，单批失败也不会拖垮整批。
_ACTION_BATCH_SIZE: Final = 500
#: 标的数达到这个量级时改读整张事件表：拆批查询与构造标的引用的固定开销
#: 会超过整表一次取回（事件表本身只有几万行）。
_ALL_ACTIONS_MIN_SYMBOLS: Final = 1500


def actions_by_key(
    store: Any,
    frame: pd.DataFrame,
) -> dict[str, tuple[CorporateAction, ...]]:
    """按 ``市场:代码`` 取出这批标的的除权事件，供 ``adjust_closes_for_dividends`` 用。

    取不到就返回空字典，调用方退化成不复权——少一个校正不该让整个观察页打不开。
    """

    if frame.empty or "market" not in frame.columns or "code" not in frame.columns:
        return {}
    grouped: dict[str, list[CorporateAction]] = {}
    try:
        all_reader = getattr(store, "read_all_corporate_actions", None)
        if callable(all_reader) and int(frame["code"].nunique()) >= _ALL_ACTIONS_MIN_SYMBOLS:
            for action in corporate_actions_from_frame(all_reader()):
                grouped.setdefault(f"{action.market}:{action.code}", []).append(action)
            return {key: tuple(value) for key, value in grouped.items()}
        unique = frame[["market", "code"]].drop_duplicates()
        refs = [
            InstrumentRef(
                market=cast(MarketCode, str(row.market)),
                code=str(row.code),
                instrument_type="stock",
            )
            for row in unique.itertuples(index=False)
        ]
        for offset in range(0, len(refs), _ACTION_BATCH_SIZE):
            batch = store.read_corporate_actions_batch(refs[offset : offset + _ACTION_BATCH_SIZE])
            for action in corporate_actions_from_frame(batch):
                grouped.setdefault(f"{action.market}:{action.code}", []).append(action)
    except Exception:  # noqa: BLE001 - 事件取不到要退化而不是中断整个观察
        return {}
    return {key: tuple(value) for key, value in grouped.items()}


def adjusted_close_matrix(store: Any, frame: pd.DataFrame) -> pd.DataFrame:
    """读取的长表 → 复权 → 透视成日期 x 标的宽表。

    股票组与模拟盘基准都从这里进口径，保证「股票组概览」「组内表现」与模拟盘
    的持仓等权线三者数字一致。
    """

    return pivot_closes(adjust_closes_for_dividends(frame, actions_by_key(store, frame)))


def equal_weight_curve(prices: pd.DataFrame, label: str) -> BasketCurve | None:
    """等权买入持有曲线。算不出来（无可用标的 / 窗口太短）返回 None。"""

    ratios = price_ratios(prices)
    if ratios.empty or len(ratios.index) < MIN_TRADING_DAYS:
        return None
    totals = ratios.mean(axis=1).to_numpy(dtype=float) * _INITIAL_CASH
    return BasketCurve(
        label=label,
        instrument_count=int(ratios.shape[1]),
        dates=tuple(int(value) for value in ratios.index),
        totals=tuple(float(value) for value in totals),
        performance=curve_performance(totals),
    )


def price_ratios(prices: pd.DataFrame) -> pd.DataFrame:
    """每只票的价格归一化成「相对起点收盘价的倍数」，并剔除起点无价的。"""

    if prices.empty or len(prices.index) < MIN_TRADING_DAYS:
        return pd.DataFrame()
    first = prices.iloc[0]
    usable = first.notna() & (first > 0)
    if not bool(usable.any()):
        return pd.DataFrame()
    kept = prices.loc[:, usable]
    # 缺失日沿用前一个有效价：停牌期间价格不变，不是收益为零也不是跳过。
    filled = kept.ffill()
    return filled.divide(kept.iloc[0], axis=1)


def member_spread(
    prices: pd.DataFrame,
    members: Sequence[GroupMember],
) -> MemberSpread | None:
    """组内每只票区间涨跌幅的分布。"""

    ratios = price_ratios(prices)
    if ratios.empty:
        return None
    names = {f"{member.market}:{member.code}": member.name for member in members}
    last = ratios.iloc[-1]
    returns = (last - 1.0).dropna()
    if returns.empty:
        return None
    best_key = str(returns.idxmax())
    worst_key = str(returns.idxmin())
    return MemberSpread(
        counted=int(returns.size),
        advanced=int((returns > 0).sum()),
        declined=int((returns < 0).sum()),
        median_return=_finite(float(returns.median())),
        best=_extreme(best_key, names, float(returns.max())),
        worst=_extreme(worst_key, names, float(returns.min())),
    )


def stalled_members(
    prices: pd.DataFrame,
    members: Sequence[GroupMember],
) -> tuple[dict[str, object], ...]:
    """末次有价之后连续缺失 ``PERMANENT_GAP_DAYS`` 个交易日以上的标的。

    曲线**不因此改数**：摘牌的票按末次收盘价挂着是「那笔钱还在里面、且变现不了」
    的诚实写法，改写成「按末次价卖出、份额转给剩下的票」等于替用户做了一笔他没
    做的交易——这和「起点无价就出局」是同一条原则的镜像（不假设没发生的成交）。
    自由度只在披露：让「这组里有 2 只是已经没有价的」这件事看得见，要不要把它们
    移出组由用户决定。

    只判末段：中间的长空档是停牌，价格确实没动，沿用前收盘价是对的。
    """

    if prices.empty:
        return ()
    has_price = np.asarray(prices.notna().to_numpy(dtype=bool))
    total_rows = has_price.shape[0]
    names = {f"{member.market}:{member.code}": member.name for member in members}
    found: list[dict[str, object]] = []
    for column, key in enumerate(prices.columns):
        rows = np.flatnonzero(has_price[:, column])
        if rows.size == 0:
            # 整段都没有价：那是「起点无价」，归 excluded 管，不是这里的事。
            continue
        missing = total_rows - 1 - int(rows[-1])
        if missing < PERMANENT_GAP_DAYS:
            continue
        market, _, code = str(key).partition(":")
        found.append(
            {
                "market": market,
                "code": code,
                "name": names.get(str(key)),
                "last_date": format_day(prices.index[int(rows[-1])]),
                "missing_days": missing,
            }
        )
    return tuple(found)


def excess_return(
    group_curve: BasketCurve | None,
    market_curve: BasketCurve | None,
) -> float | None:
    """组相对全市场的超额，**用差值不是比值**。

    两条曲线的累计收益都可能为负：负 5% 与负 10% 相除会读出「差两倍」这种毫无
    意义甚至符号翻转的结论，相减才是「多赚/少亏了 5 个百分点」。
    """

    if group_curve is None or market_curve is None:
        return None
    group_total = group_curve.performance.get("total_return")
    market_total = market_curve.performance.get("total_return")
    if group_total is None or market_total is None:
        return None
    return _finite(float(group_total) - float(market_total))


def format_day(day: object) -> str | None:
    """统一成 ``YYYY-MM-DD``。

    入参有两种来源：行情矩阵的索引是 YYYYMMDD 整数，窗口计算出来的起止却是
    ``date``。只认前者会让后者一律变成 ``None``——页面上就少一段日期，看不出观察
    的是哪一段，所以两种都得认。
    """

    if isinstance(day, datetime):
        return day.date().isoformat()
    if isinstance(day, date):
        return day.isoformat()
    text = str(day).strip()
    if not text.isdigit():
        return None
    padded = text.zfill(8)
    return f"{padded[:4]}-{padded[4:6]}-{padded[6:8]}"


def _extreme(key: str, names: Mapping[str, str | None], value: float) -> dict[str, object]:
    market, _, code = key.partition(":")
    return {
        "market": market,
        "code": code,
        "name": names.get(key),
        "return": _finite(value),
    }


def _finite(value: float) -> float | None:
    return value if np.isfinite(value) else None


def _as_day_numbers(values: pd.Series) -> pd.Series:
    """把各种日期形态统一成 YYYYMMDD 整数，跟其他页面的曲线轴保持一致。"""

    if pd.api.types.is_numeric_dtype(values):
        return pd.to_numeric(values, errors="coerce")
    parsed = pd.to_datetime(values, errors="coerce")
    return (parsed.dt.year * 10000 + parsed.dt.month * 100 + parsed.dt.day).astype("Int64")


__all__ = [
    "equal_weight_curve",
    "excess_return",
    "format_day",
    "member_spread",
    "pivot_closes",
    "price_ratios",
    "stalled_members",
]
