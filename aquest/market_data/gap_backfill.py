"""从行情自身的除权跳空反推缺失的分红送转事件。

分红送配接口会漏记录：它覆盖的是"权益分派"，而重组、股改等导致的股本扩张
不在其中。漏掉的那一次会在 raw 价格上留下一个真实的跳空，被指标当成暴跌。

这些事件能补出来，因为"这次到底有没有除权"**不是猜测，而是市场自身的硬约束
推出来的**：主板跌停就是 -10.00%，所以跌幅超过 -10.5% 的 bar 不可能是市场
波动，只能发生过股本变化。真正需要估计的只有"除权幅度"，而除权日的**开盘价**
是它的最佳单一估计——除权参考价本就是按开盘集合竞价的基准算出来的。

在 5285 个已有真实事件上实测（这些事件的因子是已知的，可以当标准答案）：

===============  ==============  ===============  ==============
估计口径           中位误差          90 分位          误差 >5% 占比
===============  ==============  ===============  ==============
**开盘价**         **0.720%**     **2.869%**      **3.4%**
收盘价             2.162%          7.784%         20.3%
OHLC 均值          1.332%          4.488%          7.5%
VWAP（额/量）      1.751%          5.663%         44.5%
===============  ==============  ===============  ==============

所以只有开盘价口径够用，收盘价差三倍。

**跨停牌的跳空一律不推断。** 复牌后的累计跌幅不受涨跌幅约束，把 600733
"停牌 238 天后 -82%" 当成除权会写出荒谬的因子。这类跳空既不推断、也不改数据，
只在报告里列出——它们本来就该保留复牌跌幅，复权不该动它们。

但这留下一个口子：真除权**恰好发生在停牌期间**时，两边都不管，漏记就永久
留在库里（实测 270 个跨停牌跳空里有 48 个是真除权，见 2026-10-07 用 baostock
因子核对的结果）。所以这里另开一条通道：跨停牌的候选可以交给**外部权威因子**
去判定"这天到底除没除权"（见 :func:`backfill_inferred_actions` 的
``verify_halted_with``）。判定为真才补，且**用外部给的因子**，不用开盘价反推
—— 后者在复牌日有约 4.8% 的系统性偏差（开盘价不等于理论除权价），是推断
口径消不掉的，既然要补就补准的。
"""

from __future__ import annotations

import bisect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Protocol, cast

import pandas as pd

from .adjustment import CorporateAction

#: 推断因子的上限。10 转 190 相当于股本扩大 20 倍，A 股历史上没有这种操作；
#: 越过它说明这次跳空的成因不是送转（更可能是数据错误或我方识别错了），
#: 宁可留一个未复权的跳空，也不能写一条错因子去静默污染全部历史指标。
MAX_INFERRED_FACTOR = 20.0

#: 推断事件的类型与来源标记。刻意与 eastmoney 拉取的事件区分开：这些因子是
#: 估算的，审计时要能一眼看出哪些不是原始数据。
INFERRED_ACTION_TYPE = "inferred"
INFERRED_SOURCE = "inferred_from_open"
INFERRED_PROVIDER = "derived_from_open"

#: 经外部权威因子**确认**后补录的事件标记。与上面的"开盘价推断"分开标记：这类
#: 事件的因子不是估的，是外部源给的，精度高一个量级（实测 0.02% 对约 4.8%），
#: 审计时应当区别对待。
BAOSTOCK_ACTION_TYPE = "verified"
BAOSTOCK_SOURCE = "verified_from_baostock"
BAOSTOCK_PROVIDER = "baostock"


class _ActionStore(Protocol):
    def read_price_gap_candidates(self) -> pd.DataFrame: ...

    def read_authoritative_trading_dates(
        self,
        start_date: date,
        end_date: date,
    ) -> list[date]: ...

    def upsert_corporate_actions(
        self,
        actions: Sequence[CorporateAction],
        *,
        source: str = "online",
        provider: str = "eastmoney",
    ) -> int: ...


@dataclass(frozen=True)
class SkippedGap:
    """检出但不能安全补成事件的跳空，附不能补的原因。

    这些跳空会被原样留在行情里。对绝大多数情况这是正确的——复牌跌幅不是除权，
    复权不该去"修正"它。留一份清单是为了让"某个除权日仍有跳空"这种问题能
    被看见，而不是靠指标异常事后去猜。

    ``reason`` 是**固定分类**（聚合用的键），具体数值放 ``detail``。早期版本把
    "跨越 128 个交易日"直接当 reason，结果每个天数都成了独立键，聚合出来的
    分布毫无意义。
    """

    #: 前后两根 bar 之间夹着交易日 —— 停牌复牌的跌幅是跨期累计的，不适用跌停幅度。
    REASON_HALTED = "halted"
    #: 开盘价不低于前收盘，算不出大于 1 的因子 —— 多半是盘中跌停而非除权。
    REASON_IMPLAUSIBLE = "implausible_factor"
    #: 权威交易日历没覆盖到这一段，前后两根 bar 之间漏了几个交易日无从判定。
    #: 判定范围因此变小，但范围内的结论仍然可信。
    REASON_CALENDAR_UNCOVERED = "calendar_uncovered"

    market: str
    code: str
    trade_date: date
    close: float
    drop_pct: float
    reason: str
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {
            "market": self.market,
            "code": self.code,
            "trade_date": self.trade_date.isoformat(),
            "close": self.close,
            "drop_pct": self.drop_pct,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class InferredGap:
    """一条被判定为除权、并已用开盘价反推定因子的事件。

    刻意留清单：因子是估算的，审计时必须能一眼看出"哪些事件不是原始数据"，
    以及当时用了哪个价格估的。
    """

    market: str
    code: str
    ex_date: date
    prev_close: float
    open_price: float
    factor_ratio: float

    def to_dict(self) -> dict[str, object]:
        return {
            "market": self.market,
            "code": self.code,
            "ex_date": self.ex_date.isoformat(),
            "prev_close": self.prev_close,
            "open": self.open_price,
            "factor_ratio": self.factor_ratio,
        }


@dataclass(frozen=True)
class VerifiedGap:
    """一条经外部权威因子**确认**除权、并按该因子补录的事件。

    与 :class:`InferredGap` 的区别是关键性的：这里的 ``factor_ratio`` 不是从
    价格估出来的，而是外部因子源给出的实测值，所以没有"用了哪个价格"这回事，
    只保留审计要的"补了多少、当时行情跌了多少"。
    """

    market: str
    code: str
    ex_date: date
    factor_ratio: float
    drop_pct: float

    def to_dict(self) -> dict[str, object]:
        return {
            "market": self.market,
            "code": self.code,
            "ex_date": self.ex_date.isoformat(),
            "factor_ratio": self.factor_ratio,
            "drop_pct": self.drop_pct,
        }


@dataclass(frozen=True)
class BackfillReport:
    """一次补全的结果。"""

    inferred: int
    inferred_symbols: int
    written: int
    inferred_detail: tuple[InferredGap, ...]
    skipped: tuple[SkippedGap, ...]
    verified_detail: tuple[VerifiedGap, ...] = ()

    def to_dict(self) -> dict[str, object]:
        skipped_by_reason: dict[str, int] = {}
        for item in self.skipped:
            skipped_by_reason[item.reason] = skipped_by_reason.get(item.reason, 0) + 1
        return {
            "inferred": self.inferred,
            "inferred_symbols": self.inferred_symbols,
            "written": self.written,
            "inferred_detail": [item.to_dict() for item in self.inferred_detail],
            "skipped": len(self.skipped),
            "skipped_by_reason": skipped_by_reason,
            "skipped_detail": [item.to_dict() for item in self.skipped],
            "verified": len(self.verified_detail),
            "verified_detail": [item.to_dict() for item in self.verified_detail],
        }


def _as_date(value: object) -> date:
    """收敛成 ``datetime.date``。

    store 层把 ``trade_date`` 规范成 ``date`` 列并转成 datetime64，落到这里就是
    ``pandas.Timestamp``。它虽然是 ``date`` 的子类，却不能和纯 ``date`` 混在同一个
    有序容器里比较（``bisect`` 会抛 ``TypeError``），而交易日历那边是纯 ``date``，
    所以这里必须显式收敛，不靠子类蒙混过关。
    """

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _trading_days_between(
    earlier: date,
    later: date,
    calendar: Sequence[date],
) -> int:
    """两个日期之间夹着多少个交易日（不含两端）。

    用来判断"前后两根 bar 是否紧邻交易日"。停牌跨越的 bar 之间的返回值大于 0，
    那时跌幅是跨期累计的，不能拿跌停幅度去套。
    """

    if not calendar:
        return 0
    left = bisect.bisect_right(calendar, earlier)
    right = bisect.bisect_left(calendar, later)
    return max(right - left, 0)


def _calendar_window_text(calendar: Sequence[date]) -> str:
    """把日历实际覆盖到的范围写成人话，空日历也要能说清。"""

    return f"{calendar[0]} ~ {calendar[-1]}" if calendar else "（空）"


def _skipped_gap(
    row: Any,
    trade_date: date,
    close: float,
    drop_pct: float,
    *,
    reason: str,
    detail: str,
) -> SkippedGap:
    """构造一条跳过的跳空记录。"""

    return SkippedGap(
        market=str(row.market),
        code=str(row.code),
        trade_date=trade_date,
        close=close,
        drop_pct=drop_pct,
        reason=reason,
        detail=detail,
    )


def _calendar_or_halt_skip(
    row: Any,
    *,
    calendar: Sequence[date],
    prev_date: date,
    trade_date: date,
    close: float,
    drop_pct: float,
) -> SkippedGap | None:
    """检查日历覆盖与跨停牌，命中时返回对应的跳过记录。"""

    if not calendar or prev_date < calendar[0] or trade_date > calendar[-1]:
        return _skipped_gap(
            row,
            trade_date,
            close,
            drop_pct,
            reason=SkippedGap.REASON_CALENDAR_UNCOVERED,
            detail=(
                f"权威交易日历只覆盖 {_calendar_window_text(calendar)}，"
                f"无法判定 {prev_date} ~ {trade_date} 之间是否停牌"
            ),
        )

    missed = _trading_days_between(prev_date, trade_date, calendar)
    if missed:
        return _skipped_gap(
            row,
            trade_date,
            close,
            drop_pct,
            reason=SkippedGap.REASON_HALTED,
            detail=f"跨越 {missed} 个交易日",
        )
    return None


def infer_corporate_actions(
    candidates: pd.DataFrame,
    calendar: Sequence[date],
) -> tuple[list[CorporateAction], list[SkippedGap]]:
    """把跳空候选分成"可推断"与"不可推断"两堆。

    可推断的那堆用 ``factor = 前收盘价 / 当日开盘价`` 定因子，并折算成
    ``share_ratio = factor - 1``、``cash_per_share = 0``：这样
    :func:`~aquest.market_data.adjustment.compute_factor_ratio` 能从
    存进去的字段原样重算出同一个因子，事件表的自洽校验不会失败。

    ``calendar`` 是权威交易日历**实际覆盖到**的那几天。日历之外不做推断，也不报错：
    候选会被逐条记成 ``calendar_uncovered`` 交回调用方。以前这里覆盖不全就抛
    ``ValueError``，而唯一的写入方（自动同步）每次只声明 120 天，于是全历史候选
    几乎必然触发它 —— 接口 503，功能在真实库里等于没有。降级成"范围内的部分照判、
    范围外的部分点名"，判定面小了，但结论仍然可信。
    """

    if candidates.empty:
        return [], []
    actions: list[CorporateAction] = []
    skipped: list[SkippedGap] = []
    for row in candidates.itertuples(index=False):
        trade_date = _as_date(row.date)
        prev_date = _as_date(row.prev_date)
        close = float(cast(float, row.close))
        open_price = float(cast(float, row.open))
        prev_close = float(cast(float, row.prev_close))
        drop_pct = (close / prev_close - 1) * 100 if prev_close else 0.0

        skip = _calendar_or_halt_skip(
            row,
            calendar=calendar,
            prev_date=prev_date,
            trade_date=trade_date,
            close=close,
            drop_pct=drop_pct,
        )
        if skip is not None:
            skipped.append(skip)
            continue

        factor_ratio = prev_close / open_price
        if not (1.0 < factor_ratio <= MAX_INFERRED_FACTOR):
            skipped.append(
                _skipped_gap(
                    row,
                    trade_date,
                    close,
                    drop_pct,
                    reason=SkippedGap.REASON_IMPLAUSIBLE,
                    detail=f"开盘价隐含因子 {factor_ratio:.4f} 不可用",
                )
            )
            continue

        actions.append(
            CorporateAction(
                market=str(row.market),
                code=str(row.code),
                ex_date=trade_date,
                share_ratio=factor_ratio - 1.0,
                cash_per_share=0.0,
                factor_ratio=factor_ratio,
                action_type=INFERRED_ACTION_TYPE,
            )
        )
    return actions, skipped


def _merge_coverage(intervals: Sequence[tuple[date, date]]) -> list[tuple[date, date]]:
    """把请求窗口合并成互不相邻的连续区间。

    自动同步每天声明一段 120 天的覆盖，相邻（甚至重叠）的段必须接起来才能用；
    接不上就是中间真的断过（服务停了一个月），那一段就判不了。
    """

    merged: list[tuple[date, date]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _usable_calendar(
    store: _ActionStore,
    required_start: date,
    required_end: date,
) -> list[date]:
    """读出权威日历里真正落在候选范围之内的交易日。

    有覆盖表时按合并后的连续区间逐段读，读几段算几段；没有覆盖表的老式 store 只能
    整段要求（读不到就照旧抛错），因为那种 store 无法回答"到底覆盖了哪儿"。
    """

    reader = store.read_authoritative_trading_dates
    coverage = getattr(store, "read_authoritative_calendar_coverage", None)
    if not callable(coverage):
        return list(reader(required_start, required_end))
    dates: list[date] = []
    for span_start, span_end in _merge_coverage(coverage()):
        if span_start > required_end or span_end < required_start:
            continue
        dates.extend(reader(max(span_start, required_start), min(span_end, required_end)))
    return sorted(set(dates))


#: 权威因子查询的签名：给一批 ``(market, code, date)``，返回其中**确实除权**的
#: 那几条的因子。做成可调用而不是硬编码某个源，是为了让本模块不依赖网络，也让
#: "用谁当权威"由调用方决定、并且可测。
VerifyFactors = Callable[
    [Sequence[tuple[str, str, date]]],
    Mapping[tuple[str, str, date], float],
]


def _verify_halted(
    skipped: Sequence[SkippedGap],
    verifier: VerifyFactors,
) -> tuple[list[SkippedGap], list[CorporateAction], list[VerifiedGap]]:
    """把跨停牌的候选交给权威因子判定，只补"确实除权"的那些。

    返回 ``(仍然跳过的, 确认可补的事件, 审计明细)``。

    没有返回因子的候选仍留在跳过清单里。这个正向查询接口只返回确认除权的因子，
    因此缺项可能是没有除权，也可能是该标的查询没有结果；报告不能把缺项说成已确认
    无除权。
    """

    requests = [
        (item.market, item.code, item.trade_date)
        for item in skipped
        if item.reason == SkippedGap.REASON_HALTED
    ]
    if not requests:
        return list(skipped), [], []
    answers = verifier(requests)
    still: list[SkippedGap] = []
    actions: list[CorporateAction] = []
    gaps: list[VerifiedGap] = []
    for item in skipped:
        if item.reason != SkippedGap.REASON_HALTED:
            still.append(item)
            continue
        factor = answers.get((item.market, item.code, item.trade_date))
        if factor is None:
            still.append(replace(item, detail=f"{item.detail}；未取得可确认因子，无法确认是否除权"))
            continue
        if not (1.0 < factor <= MAX_INFERRED_FACTOR):
            still.append(replace(item, detail=f"{item.detail}；权威因子 {factor:.4f} 越界未采用"))
            continue
        actions.append(
            CorporateAction(
                market=item.market,
                code=item.code,
                ex_date=item.trade_date,
                share_ratio=factor - 1.0,
                cash_per_share=0.0,
                factor_ratio=factor,
                action_type=BAOSTOCK_ACTION_TYPE,
            )
        )
        gaps.append(
            VerifiedGap(
                market=item.market,
                code=item.code,
                ex_date=item.trade_date,
                factor_ratio=factor,
                drop_pct=item.drop_pct,
            )
        )
    return still, actions, gaps


def _inferred_gap_details(
    candidates: pd.DataFrame,
    actions: Sequence[CorporateAction],
) -> list[InferredGap]:
    """按推断出的事件回填审计明细（前收盘与开盘价）。"""

    detail: list[InferredGap] = []
    for item in candidates.itertuples(index=False):
        trade_date = _as_date(item.date)
        prev_close = float(cast(float, item.prev_close))
        open_price = float(cast(float, item.open))
        if any(
            action.ex_date == trade_date
            and action.market == str(item.market)
            and action.code == str(item.code)
            for action in actions
        ):
            detail.append(
                InferredGap(
                    market=str(item.market),
                    code=str(item.code),
                    ex_date=trade_date,
                    prev_close=prev_close,
                    open_price=open_price,
                    factor_ratio=prev_close / open_price,
                )
            )
    return detail


def _write_inferred_actions(
    store: _ActionStore,
    *,
    write: bool,
    actions: Sequence[CorporateAction],
    verified_actions: Sequence[CorporateAction],
) -> int:
    """按来源标记分别写入推断事件与权威确认事件，返回写入条数。"""

    written = 0
    if write and actions:
        written += store.upsert_corporate_actions(
            actions,
            source=INFERRED_SOURCE,
            provider=INFERRED_PROVIDER,
        )
    if write and verified_actions:
        written += store.upsert_corporate_actions(
            verified_actions,
            source=BAOSTOCK_SOURCE,
            provider=BAOSTOCK_PROVIDER,
        )
    return written


def backfill_inferred_actions(
    store: _ActionStore,
    *,
    write: bool = True,
    verify_halted_with: VerifyFactors | None = None,
) -> BackfillReport:
    """扫描全市场并补齐缺失的除权事件。

    ``write=False`` 只做体检、不落库，用来先看看能补出多少、哪些补不了。

    只判定**权威交易日历覆盖得到**的那部分历史：覆盖之外的候选逐条记成
    ``calendar_uncovered`` 进报告，不再像以前那样整批抛 ``ValueError``（表现为
    接口 503）。自动同步每天只声明 120 天的权威日历，所以缺口会随运行天数慢慢
    变宽；``skipped_by_reason`` 里能看到这次判了多宽、漏了多少。

    ``verify_halted_with`` 是给跨停牌候选的**权威判定通道**。默认 ``None``：
    跨停牌跳空一律跳过，行为与过去一致（宁可漏，也不能把复牌后的累计跌幅当成
    除权）。给了之后，跨停牌的候选会先交给它判定"这天到底除没除权"，只有返回
    因子的才补录，且**用返回的因子**而不是开盘价反推 —— 复牌日开盘价系统性偏离
    理论除权价约 4.8%，那是换成任何推断口径都消不掉的。

    它抛出的异常会向上传播：判定失败时写出半份结果（推断的写了、该补的没补）
    比不走这条通道更糟，调用方应当整体重试或明确降级。
    """

    candidates = store.read_price_gap_candidates()
    if candidates.empty:
        return BackfillReport(0, 0, 0, (), ())
    if not callable(getattr(store, "read_authoritative_trading_dates", None)):
        raise ValueError(
            "市场数据存储没有可验证的权威交易日历覆盖 API；"
            "需要持久化 provider 请求的完整覆盖区间，并按来源读取覆盖期内交易日"
        )
    calendar_start = min(_as_date(item) for item in candidates["prev_date"])
    calendar_end = max(_as_date(item) for item in candidates["date"])
    calendar = _usable_calendar(store, calendar_start, calendar_end)
    actions, skipped = infer_corporate_actions(candidates, calendar)
    verified: list[VerifiedGap] = []
    verified_actions: list[CorporateAction] = []
    if verify_halted_with is not None:
        skipped, verified_actions, verified = _verify_halted(skipped, verify_halted_with)
    detail = _inferred_gap_details(candidates, actions)
    symbols = {(item.market, item.code) for item in [*actions, *verified_actions]}
    written = _write_inferred_actions(
        store,
        write=write,
        actions=actions,
        verified_actions=verified_actions,
    )
    return BackfillReport(
        inferred=len(actions),
        inferred_symbols=len(symbols),
        written=written,
        inferred_detail=tuple(detail),
        skipped=tuple(skipped),
        verified_detail=tuple(verified),
    )


__all__ = [
    "BAOSTOCK_ACTION_TYPE",
    "BAOSTOCK_PROVIDER",
    "BAOSTOCK_SOURCE",
    "BackfillReport",
    "INFERRED_ACTION_TYPE",
    "INFERRED_PROVIDER",
    "INFERRED_SOURCE",
    "MAX_INFERRED_FACTOR",
    "InferredGap",
    "SkippedGap",
    "VerifiedGap",
    "VerifyFactors",
    "backfill_inferred_actions",
    "infer_corporate_actions",
]
