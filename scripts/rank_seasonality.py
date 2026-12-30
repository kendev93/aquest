"""按榜单排名回放策略池轮换组合，统计月度季节性与空仓月份粗测。

这是策略池月度规律分析的固化脚本，面向每年年底复盘：

1. 在策略池中按指定目标取每只股票的当前生效策略，过滤掉不可回放、全区间四项
   指标不完整或已平仓少于阈值的候选；
2. 按榜单指标（综合 / 年化 / 夏普 / 胜率 / 盈亏比）取前 N 个策略；
3. 交给产品自己的组合回测引擎做 TopK 轮换回放（2015 年至今，次日开盘成交，
   按策略自己的买卖规则与风控退出）；
4. 用组合月末净值计算各自然月收益分布，并粗测若干“空仓月份”组合对累计收益、
   年化和月末最大回撤的影响。

口径与限制（读结果前必须知道）：

- 排名使用当前的全区间指标，历史上也沿用这份顺序，属于事后选样；绝对收益不能
  当作未来预期，只适合同一脚本口径下的相对比较。
- 空仓粗测是在月末净值上把该月收益替换成 0、下月继续按原月末净值计算，不是
  逐笔 Replay，也没有扣佣金、印花税与滑点。
- 综合榜按年化、夏普、胜率、盈亏比四项指标在候选全集内的名次求和排序，与策略池
  页面的“综合”排序同一口径。

用法（在项目根目录、只读访问本地行情库）：

    PYTHONPATH=. .venv/bin/python -m scripts.rank_seasonality

    # 只跑综合榜和胜率榜，前 100 / 500
    PYTHONPATH=. .venv/bin/python -m scripts.rank_seasonality \\
        --rankings composite,win_rate --limits 100,500

    # 指定空仓组合并保存 JSON
    PYTHONPATH=. .venv/bin/python -m scripts.rank_seasonality \\
        --skip-months "1+4+12,4+12,7" --json-out /tmp/seasonality.json

容器内运行（与 scripts/rotation_backtest.py 相同的数据目录）：

    docker cp scripts/rotation_backtest.py scripts/rank_seasonality.py \\
        aquest-backend-1:/tmp/
    docker exec -e PYTHONPATH=/app -w /tmp aquest-backend-1 \\
        python /tmp/rank_seasonality.py --rankings composite,win_rate --limits 100,500
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from aquest.indicators.cache import IndicatorCache
from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.store import MarketDataStore
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.strategy_pool.candidate_rules import _active_candidate, _pool_portfolio_config
from aquest.strategy_pool.store import StrategyPoolStore

try:
    from scripts.rotation_backtest import _strategy_from_candidate
except ImportError:  # 兼容直接执行 python scripts/rank_seasonality.py
    from rotation_backtest import _strategy_from_candidate  # type: ignore[no-redef]

METRIC_KEYS = ("annual_return", "sharpe", "win_rate", "payoff_ratio")
RANKING_ORDER = ("composite", "annual_return", "sharpe", "win_rate", "payoff_ratio")
RANKING_LABELS = {
    "composite": "综合榜",
    "annual_return": "年化榜",
    "sharpe": "夏普榜",
    "win_rate": "胜率榜",
    "payoff_ratio": "盈亏比榜",
}
DEFAULT_LIMITS = (100, 200, 500, 1000)
DEFAULT_SKIP_SETS: tuple[tuple[int, ...], ...] = (
    (4,),
    (12,),
    (1, 4),
    (4, 12),
    (1, 4, 12),
    (4, 7, 11),
    (7,),
    (11,),
    (1, 4, 7, 10, 12),
)


@dataclass(frozen=True)
class StrategySpec:
    """一只股票的候选策略及其全区间指标，供排序与组合回放使用。"""

    market: str
    code: str
    symbol: str
    closed_trades: int
    metrics: Mapping[str, float]
    strategy: Mapping[str, object]


@dataclass(frozen=True)
class MonthStat:
    """某个自然月跨年份的收益统计。"""

    month: int
    samples: int
    mean: float
    median: float
    win_rate: float
    worst: float


@dataclass(frozen=True)
class SkipResult:
    """某个空仓月份组合的粗测结果。"""

    months: tuple[int, ...]
    label: str
    total_return: float
    annual_return: float
    max_drawdown: float


@dataclass(frozen=True)
class RotationResult:
    """一个榜单、一个策略数量下的完整回放结果。"""

    ranking: str
    limit: int
    top_n: int
    start: date
    latest: date
    performance: Mapping[str, float | None]
    month_stats: tuple[MonthStat, ...]
    skip_results: tuple[SkipResult, ...]
    sample_months: int


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def eligible_strategies(
    store: MarketDataStore,
    *,
    objective: str,
    min_trades: int,
) -> list[StrategySpec]:
    """收集策略池中可参与回放和排序的当前生效策略。"""

    pool = StrategyPoolStore(store)
    specs: list[StrategySpec] = []
    for entry in pool.list_entries():
        candidate = _active_candidate(entry, objective)
        if candidate is None or candidate.get("replayable") is False:
            continue
        metrics_payload = candidate.get("metrics")
        if not isinstance(metrics_payload, Mapping):
            continue
        full = metrics_payload.get("full_period")
        if not isinstance(full, Mapping):
            continue
        metrics: dict[str, float] = {}
        for key in METRIC_KEYS:
            value = _finite_number(full.get(key))
            if value is None:
                break
            metrics[key] = value
        if len(metrics) != len(METRIC_KEYS):
            continue
        trades = _finite_number(full.get("closed_trades"))
        if trades is None or trades < min_trades:
            continue
        strategy = _strategy_from_candidate(candidate)
        if strategy is None:
            continue
        market = str(entry["market"])
        code = str(entry["code"])
        specs.append(
            StrategySpec(
                market=market,
                code=code,
                symbol=f"{market}{code}",
                closed_trades=int(trades),
                metrics=metrics,
                strategy=strategy,
            )
        )
    return specs


def rank_strategies(
    specs: Sequence[StrategySpec],
    ranking: str,
    limit: int,
) -> list[tuple[StrategySpec, float]]:
    """按榜单规则返回前 limit 个策略及排序值；limit 超出候选数时返回全部。"""

    if limit < 1:
        raise ValueError("策略数量必须大于 0")
    if ranking == "composite":
        rank_maps: list[dict[float, int]] = []
        for key in METRIC_KEYS:
            unique = sorted({spec.metrics[key] for spec in specs})
            rank_maps.append({value: index for index, value in enumerate(unique)})
        scored = [
            (
                sum(rank_maps[index][spec.metrics[key]] for index, key in enumerate(METRIC_KEYS)),
                spec,
            )
            for spec in specs
        ]
        scored.sort(key=lambda item: (-item[0], item[1].symbol))
        return [(spec, float(score)) for score, spec in scored[:limit]]
    if ranking not in METRIC_KEYS:
        raise ValueError(f"未知榜单：{ranking}")
    ordered = sorted(specs, key=lambda spec: (-spec.metrics[ranking], spec.symbol))
    return [(spec, spec.metrics[ranking]) for spec in ordered[:limit]]


def month_end_values(curve: Sequence[Mapping[str, object]]) -> dict[tuple[int, int], float]:
    """从净值曲线提取每个月最后一个有效净值点。"""

    values: dict[tuple[int, int], float] = {}
    for point in curve:
        raw_day = str(point.get("date", ""))[:10]
        value = _finite_number(point.get("total"))
        if len(raw_day) < 7 or value is None:
            continue
        try:
            year = int(raw_day[:4])
            month = int(raw_day[5:7])
        except ValueError:
            continue
        if 1 <= month <= 12:
            values[(year, month)] = value
    return values


def monthly_returns(values: Mapping[tuple[int, int], float]) -> dict[int, list[float]]:
    """把月末净值转换成按自然月分组的月度收益。"""

    keys = sorted(values)
    grouped: dict[int, list[float]] = defaultdict(list)
    for index in range(1, len(keys)):
        (previous_year, previous_month), (year, month) = keys[index - 1], keys[index]
        if (year - previous_year) * 12 + (month - previous_month) != 1:
            continue
        previous = values[keys[index - 1]]
        if previous > 0:
            grouped[month].append(values[keys[index]] / previous - 1)
    return grouped


def summarize_months(returns: Mapping[int, Sequence[float]]) -> tuple[MonthStat, ...]:
    """汇总各自然月的均值、中位数、胜率和最差月份。"""

    stats: list[MonthStat] = []
    for month in range(1, 13):
        values = list(returns.get(month, ()))
        if not values:
            continue
        stats.append(
            MonthStat(
                month=month,
                samples=len(values),
                mean=statistics.fmean(values),
                median=statistics.median(values),
                win_rate=sum(1 for value in values if value > 0) / len(values),
                worst=min(values),
            )
        )
    return tuple(stats)


def max_drawdown(values: Sequence[float]) -> float:
    """计算净值序列的最大回撤。"""

    high = values[0] if values else 0.0
    drawdown = 0.0
    for value in values:
        high = max(high, value)
        if high > 0:
            drawdown = max(drawdown, 1 - value / high)
    return drawdown


def skip_month_performance(
    values: Mapping[tuple[int, int], float],
    skip_months: set[int],
) -> tuple[float, float, float]:
    """在月末净值上近似跳过指定月份，返回（累计收益, 年化, 月末最大回撤）。"""

    keys = sorted(values)
    if len(keys) < 2 or values[keys[0]] <= 0:
        return 0.0, 0.0, 0.0
    adjusted: list[float] = []
    previous: float | None = None
    for index, (_, month) in enumerate(keys):
        value = values[keys[index]]
        if previous is None:
            adjusted.append(value)
        elif month in skip_months:
            adjusted.append(adjusted[-1])
        else:
            adjusted.append(adjusted[-1] * (value / previous))
        previous = value
    years = len(keys) / 12
    total_return = adjusted[-1] / adjusted[0] - 1
    annual_return = (
        (1 + total_return) ** (1 / years) - 1 if total_return > -1 and years > 0 else 0.0
    )
    return total_return, annual_return, max_drawdown(adjusted)


def _skip_label(months: tuple[int, ...]) -> str:
    if not months:
        return "基准"
    return f"{'+'.join(str(month) for month in months)}月空仓"


def _progress_printer(started: float) -> Callable[[int, int], None]:
    last = [0.0]

    def report(current: int, total: int) -> None:
        now = time.monotonic()
        if current == total or now - last[0] >= 20:
            last[0] = now
            print(f"[{now - started:6.1f}s] {current}/{total}", file=sys.stderr, flush=True)

    return report


def run_rotation(
    store: MarketDataStore,
    ranked: Sequence[tuple[StrategySpec, float]],
    *,
    ranking: str,
    limit: int,
    top_n: int,
    start: date,
    skip_sets: Sequence[tuple[int, ...]],
) -> RotationResult:
    """按已排好序的策略列表运行一次 TopK 轮换回放并生成月度统计。"""

    latest_days = store.read_completed_trading_dates()
    if not latest_days:
        raise RuntimeError("行情库没有已完成交易日")
    latest = max(latest_days)
    strategies = {spec.symbol: dict(spec.strategy) for spec, _ in ranked}
    priorities = {spec.symbol: float(len(ranked) - index) for index, (spec, _) in enumerate(ranked)}
    adapter = StoreMarketDataAdapter(store, cache_stock_reads=True)
    service = PortfolioBacktestService(
        adapter=adapter,
        indicator_cache=IndicatorCache(store, max_memory_entries=64),
    )
    refs = [
        ref
        for ref in adapter.list_stock_refs("", "all", instrument_types=("stock",))
        if f"{ref.market}{ref.code}" in strategies
    ]
    if not refs:
        raise RuntimeError("排序后的策略没有可回放的本地行情标的")
    print(
        f"开始回放 ranking={ranking} limit={limit} refs={len(refs)} start={start} latest={latest}",
        file=sys.stderr,
        flush=True,
    )
    config = _pool_portfolio_config(
        refs,
        strategies,
        priorities,
        start_date=start,
        end_date=latest,
        max_positions=top_n,
        initial_cash=1_000_000.0,
    )
    report = service.run(config, _progress_printer(time.monotonic()))
    values = month_end_values(report.equity_curve)
    returns = monthly_returns(values)
    skip_results: list[SkipResult] = []
    for months in ((), *skip_sets):
        total_return, annual_return, drawdown = skip_month_performance(values, set(months))
        skip_results.append(
            SkipResult(
                months=months,
                label=_skip_label(months),
                total_return=total_return,
                annual_return=annual_return,
                max_drawdown=drawdown,
            )
        )
    return RotationResult(
        ranking=ranking,
        limit=limit,
        top_n=top_n,
        start=start,
        latest=latest,
        performance={
            key: _finite_number(report.performance.get(key))
            for key in ("total_return", "annual_return", "max_drawdown", "sharpe")
        },
        month_stats=summarize_months(returns),
        skip_results=tuple(skip_results),
        sample_months=len(values),
    )


def _month_stat(result: RotationResult, month: int) -> MonthStat | None:
    return next((stat for stat in result.month_stats if stat.month == month), None)


def _format_percent(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:+.2f}%"


def _format_ratio(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def render_report(results: Sequence[RotationResult]) -> str:
    """把回放结果渲染成适合终端和年度记录查看的纯文本表格。"""

    lines: list[str] = []
    if not results:
        return "没有回放结果"
    first = results[0]
    lines.append(f"== 榜单季节效应回放总览（回放区间 {first.start} ~ {first.latest}）==")
    lines.append(
        "榜单      前N  有效月  年化(报告)  最大回撤(报告)  Sharpe  "
        "12月均值  12月胜率  4月均值  4月胜率"
    )
    for result in results:
        performance = result.performance
        month12 = _month_stat(result, 12)
        month4 = _month_stat(result, 4)
        lines.append(
            f"{RANKING_LABELS.get(result.ranking, result.ranking):<8} "
            f"{result.limit:>4}  {result.sample_months:>5}  "
            f"{_format_percent(performance.get('annual_return')):>10}  "
            f"{_format_percent(performance.get('max_drawdown')):>13}  "
            f"{_format_ratio(performance.get('sharpe')):>6}  "
            f"{_format_percent(month12.mean if month12 else None):>8}  "
            f"{(f'{month12.win_rate * 100:.1f}%' if month12 else '—'):>8}  "
            f"{_format_percent(month4.mean if month4 else None):>7}  "
            f"{(f'{month4.win_rate * 100:.1f}%' if month4 else '—'):>7}"
        )
    for result in results:
        performance = result.performance
        lines.append("")
        lines.append(
            f"== {RANKING_LABELS.get(result.ranking, result.ranking)} 前 {result.limit} "
            f"策略轮换 Top{result.top_n} =="
        )
        lines.append(
            f"报告口径：年化 {_format_percent(performance.get('annual_return'))} · "
            f"最大回撤 {_format_percent(performance.get('max_drawdown'))} · "
            f"Sharpe {_format_ratio(performance.get('sharpe'))} · "
            f"有效月末 {result.sample_months} 个"
        )
        lines.append("月份  样本  平均收益  中位收益   胜率    最差")
        for stat in result.month_stats:
            lines.append(
                f"{stat.month:>2}月 {stat.samples:>4}  "
                f"{_format_percent(stat.mean):>8}  "
                f"{_format_percent(stat.median):>8}  "
                f"{stat.win_rate * 100:>5.1f}%  "
                f"{_format_percent(stat.worst):>8}"
            )
        lines.append("空仓粗测（月末净值近似，不含交易成本）：")
        lines.append("方案              累计收益       年化    月末回撤")
        for skip in result.skip_results:
            lines.append(
                f"{skip.label:<14}  {_format_percent(skip.total_return):>10}  "
                f"{_format_percent(skip.annual_return):>8}  "
                f"{_format_percent(skip.max_drawdown):>8}"
            )
    return "\n".join(lines)


def _parse_rankings(value: str) -> tuple[str, ...]:
    text = value.strip()
    if text == "all":
        return RANKING_ORDER
    rankings = tuple(item.strip() for item in text.split(",") if item.strip())
    if not rankings:
        raise ValueError("榜单列表不能为空")
    unknown = [item for item in rankings if item not in RANKING_ORDER]
    if unknown:
        raise ValueError(f"未知榜单：{', '.join(unknown)}；可选：{', '.join(RANKING_ORDER)}")
    return rankings


def _parse_limits(value: str) -> tuple[int, ...]:
    if value.strip() == "all":
        return DEFAULT_LIMITS
    limits: list[int] = []
    for item in value.split(","):
        text = item.strip()
        if not text:
            continue
        try:
            limit = int(text)
        except ValueError as exc:
            raise ValueError(f"策略数量不是整数：{text}") from exc
        if limit < 1:
            raise ValueError(f"策略数量必须大于 0：{limit}")
        limits.append(limit)
    if not limits:
        raise ValueError("策略数量列表不能为空")
    return tuple(limits)


def _parse_skip_sets(value: str | None) -> tuple[tuple[int, ...], ...]:
    if not value:
        return DEFAULT_SKIP_SETS
    sets: list[tuple[int, ...]] = []
    for token in value.split(","):
        text = token.strip()
        if not text:
            continue
        months: set[int] = set()
        for part in text.split("+"):
            part = part.strip()
            try:
                month = int(part)
            except ValueError as exc:
                raise ValueError(f"月份组合格式无效：{text}") from exc
            if not 1 <= month <= 12:
                raise ValueError(f"月份必须在 1–12 之间：{month}")
            months.add(month)
        if months:
            sets.append(tuple(sorted(months)))
    if not sets:
        raise ValueError("空仓月份组合不能为空")
    return tuple(sets)


def _result_to_json(result: RotationResult) -> dict[str, object]:
    return {
        "ranking": result.ranking,
        "limit": result.limit,
        "top_n": result.top_n,
        "start": result.start.isoformat(),
        "latest": result.latest.isoformat(),
        "sample_months": result.sample_months,
        "performance": dict(result.performance),
        "month_stats": [
            {
                "month": stat.month,
                "samples": stat.samples,
                "mean": stat.mean,
                "median": stat.median,
                "win_rate": stat.win_rate,
                "worst": stat.worst,
            }
            for stat in result.month_stats
        ],
        "skip_results": [
            {
                "months": list(skip.months),
                "label": skip.label,
                "total_return": skip.total_return,
                "annual_return": skip.annual_return,
                "max_drawdown": skip.max_drawdown,
            }
            for skip in result.skip_results
        ],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--rankings",
        default="all",
        help="逗号分隔的榜单：composite,annual_return,sharpe,win_rate,payoff_ratio；all 表示全部",
    )
    parser.add_argument(
        "--limits",
        default="all",
        help="逗号分隔的策略数量，如 100,200,500,1000；all 表示默认四档",
    )
    parser.add_argument("--top-n", type=int, default=5, help="组合同时持仓数量，默认 5")
    parser.add_argument(
        "--objective",
        choices=("annual_return", "sharpe"),
        default="annual_return",
        help="取哪套策略池目标下的当前生效策略，默认 annual_return",
    )
    parser.add_argument(
        "--start",
        type=date.fromisoformat,
        default=date(2015, 1, 1),
        help="回放起始日，默认 2015-01-01",
    )
    parser.add_argument(
        "--min-trades",
        type=int,
        default=20,
        help="候选策略全区间已平仓笔数下限，默认 20",
    )
    parser.add_argument(
        "--skip-months",
        default=None,
        help="空仓月份组合，逗号分隔并用 + 连接月份，如 1+4+12,4+12,7",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="可选：行情库根目录；默认使用应用配置的数据目录",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="可选：把结构化回放结果写入 JSON 文件",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        rankings = _parse_rankings(args.rankings)
        limits = _parse_limits(args.limits)
        skip_sets = _parse_skip_sets(args.skip_months)
    except ValueError as exc:
        parser.error(str(exc))
    if args.top_n < 1:
        parser.error("--top-n 必须大于 0")
    if args.min_trades < 0:
        parser.error("--min-trades 不能为负数")
    store = (
        MarketDataStore(args.data_dir, read_only=True)
        if args.data_dir is not None
        else MarketDataStore(read_only=True)
    )
    eligible = eligible_strategies(store, objective=args.objective, min_trades=args.min_trades)
    if not eligible:
        print("没有满足条件的策略，请先完成策略池研究并同步行情", file=sys.stderr)
        return 1
    print(f"满足条件的策略共 {len(eligible)} 只（目标 {args.objective}）", file=sys.stderr)
    results: list[RotationResult] = []
    max_limit = max(limits)
    for ranking in rankings:
        ranked_all = rank_strategies(eligible, ranking, max_limit)
        print(
            f"榜单 {RANKING_LABELS.get(ranking, ranking)} 前10："
            + str([(spec.symbol, round(score, 2)) for spec, score in ranked_all[:10]]),
            file=sys.stderr,
        )
        for limit in limits:
            ranked = ranked_all[:limit]
            if len(ranked) < limit:
                print(
                    f"提示：{RANKING_LABELS.get(ranking, ranking)} 只有 {len(ranked)} 只可用策略，"
                    f"按实际数量回放",
                    file=sys.stderr,
                )
            results.append(
                run_rotation(
                    store,
                    ranked,
                    ranking=ranking,
                    limit=len(ranked),
                    top_n=args.top_n,
                    start=args.start,
                    skip_sets=skip_sets,
                )
            )
    print(render_report(results))
    if args.json_out is not None:
        payload: dict[str, Any] = {
            "objective": args.objective,
            "top_n": args.top_n,
            "start": args.start.isoformat(),
            "min_trades": args.min_trades,
            "results": [_result_to_json(result) for result in results],
        }
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"JSON 已写入 {args.json_out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
