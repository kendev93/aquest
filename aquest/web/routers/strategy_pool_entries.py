"""Strategy-pool list projection, research settings and manual override routes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from time import monotonic
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.store import MarketDataStoreError
from aquest.strategy_pool.service import MarketStrategyPoolService
from aquest.strategy_pool.tracking_store import PoolTrackingStore

from ._errors import store_guard
from .strategy_pool_common import (
    DEFAULT_RESEARCH_BOARDS,
    VALID_RESEARCH_BOARDS,
    CodePath,
    MarketPath,
    PoolCandidateRequest,
    PoolJobRequest,
    ResearchSettingsRequest,
    _entry_or_404,
    _market_store,
    _objective,
    _pool_store,
)

router = APIRouter()

#: 列表页真正读的顶层字段。逐标的的完整内容另有出处：`/detail` 给两套策略的规则全文，
#: `/versions/{id}/curve|trades` 给曲线与成交。整份候选（config 与规则树）、跟踪快照里
#: 重复带的整套 candidate、分段切分元数据都只是带宽：拿 2026-10-18 的生产数据实测，
#: 3350 行一次刷新回 32.5 MB（每行 9.7 KB），其中 94% 的字节是页面一行都没读的候选与
#: 快照；按下表白名单投影后每行 2.9 KB（3.6 倍），nginx 再压缩上线约 1.2 MB。省掉的不
#: 只是等待——这些字节要让后端序列化、让代理落成临时文件、让浏览器解析，把进程和库
#: 一起占住，策略 worker 的逐标的落库请求正是被这类长读挤到超时的。
_LIST_ENTRY_FIELDS = frozenset(
    {
        "market",
        "code",
        "name",
        "status",
        "last_error",
        "active_source",
        "active_candidate",
        "benchmark",
        "tracking",
        "tracking_status",
        "tracking_as_of_date",
        "full_period_as_of_date",
        "created_return",
        "post_launch_return",
        "post_launch_benchmark_return",
        "post_launch_days",
        "post_launch_has_data",
        "latest_close",
        "latest_close_date",
    }
)
#: 候选里表格会读的键（`candidate_id`、是否可回放、有没有买卖规则、绩效、质量标记）。
_LIST_CANDIDATE_FIELDS = frozenset(
    {"candidate_id", "objective", "replayable", "buy_rule", "sell_rule", "metrics", "quality"}
)
#: 跟踪摘要里已经投影成顶层字段、或持仓风控线要用的键。
_LIST_SUMMARY_FIELDS = frozenset(
    {
        "as_of_date",
        "holding",
        "created_return",
        "post_launch_return",
        "post_launch_benchmark_return",
        "post_launch_days",
        "has_post_launch_data",
    }
)

#: 「最新收盘」的缓存时长：这个数一天只变一次（收盘后同步进来才变），而一次全市场重选里
#: 页面每 1.5 秒轮询一次、完成数一变就重取列表。生产库有 1105 万行日线，同规模合成表实测
#: 这次聚合冷读 0.41 秒、热读 0.05 秒（8 线程）——单次不贵，但按轮询节奏重复它就是在和
#: 正在逐标的落库的研究请求抢同一批查询线程。
_LATEST_CLOSE_TTL_SECONDS = 60.0


def _latest_closes(
    request: Request, symbols: frozenset[tuple[str, str]]
) -> dict[tuple[str, str], tuple[float, str]]:
    """每只标的最后一根已完成日线的收盘价与日期，带 60 秒缓存。

    不走跟踪摘要里的字段：摘要只有"跑过全量回放"的版本才有，而列表要求每一行都给价，
    包括还没有跟踪版本的标的。价和日期是配套的，日期本身就是这条数的时点。
    """

    state = request.app.state
    cached: (
        tuple[float, frozenset[tuple[str, str]], dict[tuple[str, str], tuple[float, str]]] | None
    ) = getattr(state, "latest_close_cache", None)
    now = monotonic()
    if cached is not None and cached[1] == symbols and now - cached[0] < _LATEST_CLOSE_TTL_SECONDS:
        return cached[2]
    try:
        closes = _market_store(request).latest_completed_closes(symbols)
    except (MarketDataStoreError, OSError, RuntimeError):
        # 读不到行情时宁可继续用上一轮那份（日期跟着一起给，不会假装是今天的价），
        # 也没有缓存就让整列留白——不能拿别的标的的价或旧的判定日期凑数。
        return {key: value for key, value in cached[2].items() if key in symbols} if cached else {}
    state.latest_close_cache = (now, symbols, closes)
    return closes


def _project_candidate_for_list(candidate: object) -> object:
    """列表用的候选：丢掉 config / 分段元数据，买卖规则只留「有没有」。"""

    if not isinstance(candidate, Mapping):
        return candidate
    projected = {key: value for key, value in candidate.items() if key in _LIST_CANDIDATE_FIELDS}
    for rule_key in ("buy_rule", "sell_rule"):
        # 表格只按 `buy_rule && sell_rule` 判定策略能否回放；空规则本来就不算有，
        # 所以留着键只把内容换成空对象，缺失与假值原样保留，不改变真值。
        if projected.get(rule_key):
            projected[rule_key] = {}
    return projected


def _project_tracking_for_list(tracking: object) -> object:
    """列表用的跟踪版本：持仓风控线要读的摘要留下，整份 candidate 不带。"""

    if not isinstance(tracking, Mapping):
        return tracking
    projected = {
        key: tracking[key]
        for key in ("version_id", "status", "objective", "launch_data_date", "summary")
        if key in tracking
    }
    summary = tracking.get("summary")
    if isinstance(summary, Mapping):
        projected["summary"] = {
            key: value for key, value in summary.items() if key in _LIST_SUMMARY_FIELDS
        }
    return projected


def _with_fresh_full_period(
    candidate: Mapping[str, object],
    fresh: Mapping[str, object],
) -> dict[str, object]:
    """列表里的全区间指标换成「回放到最新收盘」的那一份。

    规则、配置与分段指标都保持研究时的样子，只替换 ``metrics.full_period``——
    这一块每天由跟踪回放重算，表格的收益 / 年化 / 夏普 / 胜率 / 盈亏比 / 回撤 /
    持仓天数都从这里读。
    """

    metrics = candidate.get("metrics")
    merged = dict(metrics) if isinstance(metrics, Mapping) else {}
    merged["full_period"] = dict(fresh)
    return {**candidate, "metrics": merged}


def _project_benchmark_for_list(benchmark: object) -> object:
    """列表用的基准：只留表格会渲染的那一个数。

    ``label`` / ``method`` / ``caliber_version`` 对每一行都是同一段文字（2026-10-19 实测
    4439 行重复出 51 万字节，占整份响应 4.5%），口径说明在页面说明与使用手册里读得到，
    列头也写了是「全段基准」；这一列真正显示的只有 ``full_period.total_return``。缺失的
    标的照旧给「没有基准」而不是补 0。
    """

    if not isinstance(benchmark, Mapping):
        return benchmark
    full_period = benchmark.get("full_period")
    total_return = full_period.get("total_return") if isinstance(full_period, Mapping) else None
    return {"full_period": {"total_return": total_return}}


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    return any(part.strip() in {etag, "*"} for part in header.split(","))


def _entries_etag(
    selected: str,
    items: list[dict[str, object]],
    tracks: list[dict[str, Any]],
    closes: Mapping[tuple[str, str], tuple[Any, Any]],
) -> str:
    """按条目、跟踪版本与最新收盘价计算弱 ETag。"""

    # 弱 ETag：条目 updated_at + 跟踪版本 + 最新收盘价都参与，行情变了不能让
    # 浏览器继续拿旧价。只做条件请求，响应形状与分页行为都不变。
    fingerprint = {
        "objective": selected,
        "entries": [
            (
                str(item.get("market")),
                str(item.get("code")),
                str(item.get("status")),
                str(item.get("updated_at")),
            )
            for item in items
        ],
        "tracks": tracks,
        "closes": {f"{market}{code}": value for (market, code), value in closes.items()},
    }
    digest = hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:32]
    return f'W/"{digest}"'


def _apply_fresh_summary(
    item: dict[str, object],
    active: object,
    summary: object,
) -> tuple[object, bool, Mapping[str, object] | None]:
    """把跟踪摘要里的最新全区间指标与基准挂到条目上。"""

    # 全区间指标与基准：跟踪摘要里那份是「当前策略回放到最新收盘」的口径，
    # 每天跟着信号扫描刷新；没有这一块（升级前的老快照）就继续显示研究口径。
    item["full_period_as_of_date"] = None
    if not isinstance(summary, Mapping):
        return active, False, None
    benchmark_value = summary.get("benchmark")
    fresh_benchmark = benchmark_value if isinstance(benchmark_value, Mapping) else None
    fresh_value = summary.get("full_period")
    if isinstance(active, Mapping) and isinstance(fresh_value, Mapping):
        active = _with_fresh_full_period(active, fresh_value)
        item["active_candidate"] = active
        item["full_period_as_of_date"] = fresh_value.get("as_of_date")
        return active, True, fresh_benchmark
    return active, False, fresh_benchmark


def _project_entry_item(
    item: dict[str, object],
    selected: str,
    track_index: Mapping[tuple[Any, Any, Any, Any], Mapping[str, Any]],
    closes: Mapping[tuple[str, str], tuple[Any, Any]],
) -> dict[str, object]:
    """投影单条策略池条目：活跃候选、跟踪摘要、最新价与基准。"""

    automatic = item.get("automatic_candidates")
    overrides = item.get("manual_overrides")
    automatic_map = automatic if isinstance(automatic, Mapping) else {}
    override_map = overrides if isinstance(overrides, Mapping) else {}
    active = override_map.get(selected) or automatic_map.get(selected)
    if isinstance(active, Mapping) and isinstance(active.get("candidate_ref"), str):
        active = automatic_map.get(active["candidate_ref"])
    item["active_candidate"] = active
    item["active_source"] = "manual" if override_map.get(selected) is not None else "automatic"
    tracking = track_index.get((item["market"], item["code"], selected, item["active_source"]))
    summary = tracking["summary"] if tracking else {}
    active, use_fresh, fresh_benchmark = _apply_fresh_summary(item, active, summary)
    item["tracking"] = tracking
    item["created_at"] = tracking["created_at"] if tracking else None
    item["tracking_status"] = tracking["status"] if tracking else "unavailable"
    item["tracking_as_of_date"] = summary.get("as_of_date")
    item["created_return"] = summary.get("created_return")
    # 上线后窗口（从这一版策略的 launch_data_date 起算）单独投影：收益榜要在一次读取里
    # 同时比收益、同期买入持有基准和上线天数，靠这里给的就绪摘要，不去解压每个版本的
    # checkpoint。没有上线时间的老版本给不出窗口，has_post_launch_data 为假，不进榜。
    item["post_launch_return"] = summary.get("post_launch_return")
    item["post_launch_benchmark_return"] = summary.get("post_launch_benchmark_return")
    item["post_launch_days"] = summary.get("post_launch_days")
    item["post_launch_has_data"] = summary.get("has_post_launch_data")
    # 最新收盘：每一行都给，包括空仓、没有信号、甚至还没有跟踪版本的标的。价与日期
    # 配套，日期就是这条数的时点；风控三档线自己带着判定日期，两个日期不一致就说明
    # 跟踪落后于行情（停牌或落库失败），而不是这里算错了。
    price = closes.get((str(item["market"]), str(item["code"])))
    item["latest_close"] = price[0] if price else None
    item["latest_close_date"] = price[1] if price else None
    item["benchmark"] = _project_benchmark_for_list(
        fresh_benchmark
        if use_fresh and isinstance(fresh_benchmark, Mapping)
        else item.get("benchmark")
    )
    return {
        **{key: value for key, value in item.items() if key in _LIST_ENTRY_FIELDS},
        "active_candidate": _project_candidate_for_list(active),
        # 不再单回 automatic_candidates：active_candidate 已经是「手工覆盖优先于
        # 自动最优」算完的那一份，页面切目标时会重新取列表，剩下那两处读它的地方
        # 是永远走不到的兜底。这一整块在 2026-10-19 占 11.5 MB 响应的 31.3%。
        "tracking": _project_tracking_for_list(tracking),
    }


@router.get("/entries", response_model=None)
def list_strategy_pool_entries(
    request: Request,
    response: Response,
    objective: str = Query(default="annual_return"),
) -> dict[str, object] | Response:
    selected = _objective(objective)
    items = _pool_store(request).list_entries(objective=selected)
    # 列表只要摘要：candidate_json 读出来会在投影里整个丢掉，所以干脆不读、不解析。
    tracks = PoolTrackingStore(_market_store(request)).current_versions(
        with_candidate=False, objective=selected
    )
    track_index = {(v["market"], v["code"], v["objective"], v["source"]): v for v in tracks}
    closes = _latest_closes(
        request, frozenset((str(item["market"]), str(item["code"])) for item in items)
    )
    etag = _entries_etag(selected, items, tracks, closes)
    response.headers["ETag"] = etag
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})
    projected_items = [_project_entry_item(item, selected, track_index, closes) for item in items]
    return {"data": {"objective": selected, "items": projected_items}}


@router.post("/research-estimate")
def estimate_research_workload(payload: PoolJobRequest, request: Request) -> dict[str, object]:
    """点「增量更新策略池」之前，先给出这次真正要跑多少只标的。

    判定与任务预扫描同源（同一份研究口径指纹、同一个复用剔除函数，含弱策略到期与上线后
    衰减两道判定），所以这里算出的「待重算」就是点下去之后进度条上「需重算 N 只」那个数。
    """

    if payload.mode != "full":
        raise HTTPException(status_code=422, detail="只有全市场任务支持预先统计工作量")
    store = _market_store(request)
    service = MarketStrategyPoolService(
        store=store,
        adapter=StoreMarketDataAdapter(store),
        pool_store=_pool_store(request),
    )
    try:
        with store_guard("工作量统计暂时无法读取", include_runtime=False):
            return {"data": service.estimate_incremental(payload.model_dump())}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/research-settings")
def get_research_settings(request: Request) -> dict[str, object]:
    """研究范围偏好；从未保存过时返回默认（三个板块全选、不过滤 ST）。"""

    with store_guard("研究范围偏好暂时无法读取", include_runtime=False):
        saved = _pool_store(request).read_research_settings()
    if saved is None:
        return {"data": {"boards": list(DEFAULT_RESEARCH_BOARDS), "exclude_st": False}}
    raw_boards = saved["boards"]
    boards = [
        str(item)
        for item in (raw_boards if isinstance(raw_boards, list) else [])
        if str(item) in VALID_RESEARCH_BOARDS
    ]
    if not boards:
        return {"data": {"boards": list(DEFAULT_RESEARCH_BOARDS), "exclude_st": False}}
    return {"data": {"boards": boards, "exclude_st": bool(saved["exclude_st"])}}


@router.put("/research-settings")
def update_research_settings(
    payload: ResearchSettingsRequest, request: Request
) -> dict[str, object]:
    with store_guard("研究范围偏好暂时无法保存", include_runtime=False):
        saved = _pool_store(request).save_research_settings(
            boards=payload.boards, exclude_st=payload.exclude_st
        )
    return {"data": {"boards": saved["boards"], "exclude_st": saved["exclude_st"]}}


@router.post("/entries/{market}/{code}/overrides/{objective}")
def update_strategy_pool_override(
    market: MarketPath,
    code: CodePath,
    objective: str,
    payload: PoolCandidateRequest,
    request: Request,
) -> dict[str, object]:
    selected = _objective(objective)
    try:
        _pool_store(request).set_manual_override(
            market.upper(),
            code,
            selected,
            payload.candidate,
            benchmark=payload.benchmark,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"data": _entry_or_404(market.upper(), code, request)}


@router.delete("/entries/{market}/{code}/overrides/{objective}")
def clear_strategy_pool_override(
    market: MarketPath,
    code: CodePath,
    objective: str,
    request: Request,
) -> dict[str, object]:
    selected = _objective(objective)
    _entry_or_404(market.upper(), code, request)
    _pool_store(request).clear_manual_override(market.upper(), code, selected)
    return {"data": _entry_or_404(market.upper(), code, request)}
