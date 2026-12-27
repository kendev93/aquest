"""供榜单模拟盘回放使用的轻量信号归档。"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from aquest.market_data.pool_simulation_schema import ARCHIVE_DDL
from aquest.market_data.postgres_state import PostgresStateSession
from aquest.market_data.store import MarketDataStore
from aquest.market_data.sync_session import shanghai_now

from .signal_session import execution_cutoff
from .tracking_store import dumps

SIGNAL_METRICS = ("annual_return", "sharpe", "win_rate", "payoff_ratio")
RANK_FIELDS = ("postLaunchReturn", "benchmark", "excess", "holdingReturn", "createdReturn")

#: 归档版本：0 只有原始榜单顺序，1 增加上线后收益等排序字段，2 才带全区间四指标。
ARCHIVE_BASE = 0
ARCHIVE_RANK_FIELDS = 1
ARCHIVE_SIGNAL_METRICS = 2


def required_rank_version(ranking: str) -> int:
    """返回某个排序规则回放时需要的最低归档版本。

    默认顺序只依赖榜单原始顺序，旧版完整扫描（没有排名字段）也能用；
    上线后收益等字段需要版本 1；年化、夏普、胜率、盈亏比和综合排序
    需要版本 2，否则只能用未来才算出来的指标排序，回放会失真。

    Args:
        ranking: 模拟盘创建时选择的榜单键，空字符串表示不过滤。

    Returns:
        最低归档版本号，0 表示不限。
    """

    if ranking in (*SIGNAL_METRICS, "composite"):
        return ARCHIVE_SIGNAL_METRICS
    if ranking in RANK_FIELDS:
        return ARCHIVE_RANK_FIELDS
    return ARCHIVE_BASE


@dataclass(frozen=True)
class _ArchiveBoard:
    """单个目标榜单归档所需的条目、卖出、版本与持仓快照。"""

    entries: list[dict[str, object]]
    exits: list[dict[str, object]]
    archive_version: int
    reconstructed: bool
    snapshot: list[dict[str, object]] | None


def _archive_rank_version(
    result: Mapping[str, object],
    boards: Mapping[object, object],
    finished_at: datetime | None,
) -> int | None:
    """确定归档版本；旧结果无版本号时按是否带排名字段降级。"""

    rank_version = result.get("simulation_rank_version")
    if rank_version in (1, 2):
        return rank_version
    if finished_at is None:
        return None
    # 旧结果即使没有版本号，也可能已经带上排序字段；只有完全没有排序字段的
    # 榜单才降级成基础归档，否则仍按旧版规则尝试补全四指标。
    has_rank_fields = False
    for board in boards.values():
        if not isinstance(board, Mapping):
            continue
        rows = board.get("buy_signals")
        if not isinstance(rows, list):
            continue
        if any(
            isinstance(row, Mapping)
            and any(key in row for key in (*RANK_FIELDS, *SIGNAL_METRICS, "days"))
            for row in rows
        ):
            has_rank_fields = True
            break
    return ARCHIVE_RANK_FIELDS if has_rank_fields else ARCHIVE_BASE


def _follow_keys(connection: PostgresStateSession) -> set[tuple[object, object]]:
    return {
        (market, code)
        for market, code in connection.execute(
            "SELECT market, code FROM strategy_pool_focus "
            "UNION SELECT market, code FROM strategy_pool_focus_members"
        ).fetchall()
    }


def _board_entries(
    buys: list[object],
    sells: list[object],
    holdings: list[object],
    as_of: str,
) -> list[dict[str, object]]:
    """从买入信号里挑出可归档条目（排除已卖出与待离场持仓）。"""

    excluded = {(r.get("market"), r.get("code")) for r in sells if isinstance(r, Mapping)}
    excluded.update(
        (r.get("market"), r.get("code"))
        for r in holdings
        if isinstance(r, Mapping) and r.get("pending_exit_signal_date") == as_of
    )
    return [
        {
            key: row.get(key)
            for key in (
                "market",
                "code",
                "name",
                "tracking_version_id",
                "days",
                *RANK_FIELDS,
                *SIGNAL_METRICS,
            )
        }
        for row in buys
        if isinstance(row, Mapping)
        and row.get("tracking_version_id")
        and (row.get("market"), row.get("code")) not in excluded
    ]


def _board_exits(
    sells: list[object],
    holdings: list[object],
    as_of: str,
) -> list[dict[str, object]]:
    """汇总卖出信号与当日待离场持仓，生成归档卖出列表。"""

    exits = [
        {
            "market": row["market"],
            "code": row["code"],
            "tracking_version_id": row.get("tracking_version_id"),
            "reason": row.get("reason") or "卖出条件",
        }
        for row in sells
        if isinstance(row, Mapping) and "market" in row and "code" in row
    ]
    exits.extend(
        {
            "market": row.get("market"),
            "code": row.get("code"),
            "reason": row.get("pending_exit_reason"),
        }
        for row in holdings
        if isinstance(row, Mapping) and row.get("pending_exit_signal_date") == as_of
    )
    return exits


def _resolve_archive_version(
    connection: PostgresStateSession,
    entries: list[dict[str, object]],
    *,
    rank_version: int,
    finished_at: datetime | None,
    as_of: str,
) -> tuple[int, bool] | None:
    """确定归档版本与是否由跟踪摘要重建；无法归档时返回 None。"""

    if rank_version == ARCHIVE_SIGNAL_METRICS:
        return ARCHIVE_SIGNAL_METRICS, False
    if finished_at is None:
        return rank_version, False
    # 只能用信号当日的跟踪指标，不能用后来算出的表现回填历史排名。
    versions = [entry["tracking_version_id"] for entry in entries]
    snapshots: dict[object, Any] = {}
    if versions:
        snapshots = dict(
            connection.execute(
                "SELECT version_id, summary_json FROM pool_tracking_versions "
                "WHERE version_id = ANY(?::text[])",
                [versions],
            ).fetchall()
        )
    reconstructed = True
    for entry in entries:
        summary = json.loads(snapshots.get(entry["tracking_version_id"]) or "{}")
        full = summary.get("full_period")
        if summary.get("as_of_date") != as_of or not isinstance(full, Mapping):
            reconstructed = False
            break
        entry.update({key: full.get(key) for key in SIGNAL_METRICS})
    if reconstructed:
        return ARCHIVE_SIGNAL_METRICS, True
    if rank_version == ARCHIVE_BASE:
        # 没有任何排名字段的旧榜单补不出同日指标，但原始顺序仍可回放。
        return ARCHIVE_BASE, False
    return None


def _prepare_archive_board(
    connection: PostgresStateSession,
    board: Mapping[str, object],
    *,
    as_of: str,
    finished_at: datetime | None,
    rank_version: int,
    follow_keys: set[tuple[object, object]],
) -> _ArchiveBoard | None:
    """准备单个目标榜单的归档内容；数据不完整时返回 None。"""

    buys = board.get("buy_signals")
    sells = board.get("sell_signals")
    if not isinstance(buys, list) or not isinstance(sells, list):
        return None
    model = board.get("model_portfolio")
    holdings = model.get("holdings", []) if isinstance(model, Mapping) else []
    entries = _board_entries(buys, sells, holdings, as_of)
    resolved = _resolve_archive_version(
        connection,
        entries,
        rank_version=rank_version,
        finished_at=finished_at,
        as_of=as_of,
    )
    if resolved is None:
        return None
    archive_version, reconstructed = resolved
    # 保留首份已发布的完整信号，重复扫描不能改写历史模拟成交的依据。
    held_keys = {
        (row.get("market"), row.get("code"))
        for row in holdings
        if isinstance(row, Mapping) and row.get("market") and row.get("code")
    }
    for entry in entries:
        entry["followed"] = (entry["market"], entry["code"]) in follow_keys
        # 池内已持仓的买入信号是「延续」不是新开仓机会；模拟盘补位会跳过。
        entry["held"] = (entry["market"], entry["code"]) in held_keys
    return _ArchiveBoard(
        entries=entries,
        exits=_board_exits(sells, holdings, as_of),
        archive_version=archive_version,
        reconstructed=reconstructed,
        snapshot=_holding_snapshot(board),
    )


def _write_archive_row(
    connection: PostgresStateSession,
    *,
    job_id: str,
    day: date,
    objective: str,
    encoded: str,
    archived_at: datetime,
    as_of: str,
    payload: Mapping[str, object],
    result: Mapping[str, object],
    snapshot: list[dict[str, object]] | None,
    finished_at: datetime | None,
    late_refresh: bool,
) -> None:
    """写入（或在允许时更新）当日信号归档行。"""

    if (
        finished_at is None
        and not late_refresh
        and snapshot is not None
        and not result.get("skipped_symbols")
        and not payload.get("replayed")
    ):
        # 只更新内容，不刷新 archived_at：首次归档时间才是这个信号「何时可供
        # 交易」的凭据。后续重算把它改晚，模拟盘的时间闸就会把本来在窗口内
        # 生成的信号误判成开盘后才出现（实测 12-04 的信号被 12-07 的重算
        # 改坏了时间）。
        connection.execute(
            """
            UPDATE pool_simulation_signals
            SET source_job = ?, entries_json = ?
            WHERE trade_date = ? AND objective = ? AND archived_at <= ?
              AND NOT EXISTS (
                  SELECT 1 FROM pool_simulation_signals AS later
                  WHERE later.objective = ? AND later.trade_date > ?
              )
              AND NOT EXISTS (
                  SELECT 1 FROM pool_simulations
                  WHERE json_extract_string(config_json, '$.objective') = ?
                    AND json_extract_string(state_json, '$.cursor') >= ?
              )
            """,
            [
                job_id,
                encoded,
                day,
                objective,
                archived_at,
                objective,
                day,
                objective,
                as_of,
            ],
        )
    connection.execute(
        "INSERT INTO pool_simulation_signals VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
        [day, objective, job_id, encoded, archived_at],
    )


def _archive_boards(
    connection: PostgresStateSession,
    boards: Mapping[object, object],
    *,
    job_id: str,
    payload: Mapping[str, object],
    result: Mapping[str, object],
    as_of: str,
    finished_at: datetime | None,
    archived_at: datetime,
    late_refresh: bool,
    rank_version: int,
    follow_keys: set[tuple[object, object]],
    day: date,
) -> None:
    """逐个目标写入当日榜单归档。"""

    # 单目标扫描只写当前目标：另一套榜单由缓存摘要补全给页面看，但不能拿它
    # 覆盖上一次真实扫描的归档。
    objectives: tuple[str, ...] = ("annual_return", "sharpe")
    if payload.get("dual_objectives") is False:
        objectives = (str(payload.get("objective") or "annual_return"),)
    for objective in objectives:
        board = boards.get(objective)
        if not isinstance(board, Mapping):
            continue
        prepared = _prepare_archive_board(
            connection,
            board,
            as_of=as_of,
            finished_at=finished_at,
            rank_version=rank_version,
            follow_keys=follow_keys,
        )
        if prepared is None:
            continue
        entry_payload: dict[str, object] = {
            "buys": prepared.entries,
            "exits": prepared.exits,
            "rank_version": prepared.archive_version,
            "reconstructed": prepared.reconstructed,
            "replayed": bool(payload.get("replayed")),
            # 从历史任务补录的归档（启动恢复、旧任务回填）不是实时信号：它们的
            # archived_at 是补录时间，晚于原执行窗口也不能当成「错过开盘」。
            "backfilled": finished_at is not None,
        }
        # 当日收盘持仓快照：持仓等权基准从这里取锚点，模拟盘也据此判断策略池
        # 是否已不再持有某只票（换策后新版本可能直接清仓，不再另发卖出信号）。
        # 快照不完整（单只补跑、逐股回放有失败批次）时不写，避免误判全员清仓。
        if prepared.snapshot is not None:
            entry_payload["holdings"] = prepared.snapshot
        _write_archive_row(
            connection,
            job_id=job_id,
            day=day,
            objective=objective,
            encoded=dumps(entry_payload),
            archived_at=archived_at,
            as_of=as_of,
            payload=payload,
            result=result,
            snapshot=prepared.snapshot,
            finished_at=finished_at,
            late_refresh=late_refresh,
        )


def archive_simulation_signals(
    connection: PostgresStateSession,
    job_id: str,
    request: Mapping[str, Any],
    result: Mapping[str, object],
    *,
    finished_at: datetime | None = None,
    market_store: MarketDataStore | None = None,
) -> None:
    payload = request.get("payload")
    boards = result.get("results_by_objective")
    if (
        not isinstance(payload, Mapping)
        or payload.get("mode") != "signals"
        or payload.get("market")
        or not isinstance(boards, Mapping)
    ):
        return
    # 个股补跑不能代替当日完整榜单；没有排名字段的旧版结果只在启动补录时使用，
    # 作为基础归档保留当日原始榜单顺序。
    rank_version = _archive_rank_version(result, boards, finished_at)
    if rank_version is None or result.get("failed_symbols"):
        return
    as_of = payload.get("as_of_date")
    if not isinstance(as_of, str):
        return
    try:
        day = date.fromisoformat(as_of)
    except ValueError:
        return
    archived_at = (shanghai_now(finished_at) if finished_at else shanghai_now()).replace(
        tzinfo=None
    )
    if archived_at.date() < day or (archived_at.date() == day and archived_at.time() < time(15)):
        return
    cutoff = execution_cutoff(market_store, day) if market_store is not None else None
    # 过了执行窗口（下一交易日 09:15）才重算出来的结果，不能再覆盖已归档的
    # 老策略信号：实盘在那个时点已经无法按开盘价交易，覆盖只会把「错过」的
    # 新策略结果伪装成可执行的历史信号。
    late_refresh = cutoff is not None and archived_at >= cutoff
    connection.execute(ARCHIVE_DDL)
    follow_keys: set[tuple[object, object]] = set()
    if rank_version == 2:
        follow_keys = _follow_keys(connection)
    _archive_boards(
        connection,
        boards,
        job_id=job_id,
        payload=payload,
        result=result,
        as_of=as_of,
        finished_at=finished_at,
        archived_at=archived_at,
        late_refresh=late_refresh,
        rank_version=rank_version,
        follow_keys=follow_keys,
        day=day,
    )


def _holding_snapshot(board: Mapping[str, object]) -> list[dict[str, object]] | None:
    """榜单当日收盘持仓名单；快照不完整时返回 None（宁可不写，不能误清仓）。"""

    model = board.get("model_portfolio")
    if (
        board.get("holding_snapshot_complete") is not True
        or not isinstance(model, Mapping)
        or model.get("available") is False
        or not isinstance(model.get("holdings"), list)
    ):
        return None
    return [
        {"market": row.get("market"), "code": row.get("code")}
        for row in model["holdings"]
        if isinstance(row, Mapping) and row.get("market") and row.get("code")
    ]


def enrich_archive_holdings(connection: PostgresStateSession) -> None:
    """给近期旧归档补上当日持仓快照。

    模拟盘要从归档判断「策略池是否还持有」；本字段上线前写入的归档没有快照，
    但都记着产生它的任务，可从任务结果补齐。只补最近一段：更早的归档保持
    原样（没有快照就沿用旧逻辑，不强制离场），避免启动时解析大量历史结果。
    """

    connection.execute(ARCHIVE_DDL)
    rows = connection.execute(
        """
        SELECT s.trade_date, s.objective, s.entries_json, j.result_json
        FROM pool_simulation_signals s
        JOIN strategy_jobs j ON j.job_id = s.source_job
        WHERE j.result_json IS NOT NULL
          AND json_extract(s.entries_json, '$.holdings') IS NULL
          AND s.trade_date >= (
              (SELECT MAX(trade_date) FROM pool_simulation_signals) - INTERVAL '45 days'
          )
        """
    ).fetchall()
    for trade_date, objective, entries_json, result_json in rows:
        try:
            entries = json.loads(entries_json)
            result = json.loads(result_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(entries, dict) or not isinstance(result, dict):
            continue
        boards = result.get("results_by_objective")
        board = boards.get(objective) if isinstance(boards, dict) else None
        if not isinstance(board, Mapping):
            continue
        snapshot = _holding_snapshot(board)
        if snapshot is None:
            continue
        entries["holdings"] = snapshot
        connection.execute(
            "UPDATE pool_simulation_signals SET entries_json = ? "
            "WHERE trade_date = ? AND objective = ?",
            [dumps(entries), trade_date, objective],
        )


def backfill_simulation_signals(connection: PostgresStateSession) -> None:
    """启动时尝试恢复仍有完整结果和同日跟踪摘要的最近信号。"""

    rows = connection.execute(
        """
        WITH candidates AS (
            SELECT job_id, updated_at,
                   TRY_CAST(json_extract_string(request_json, '$.payload.as_of_date')
                            AS DATE) AS signal_date
            FROM strategy_jobs
            WHERE operation = 'market_strategy_pool_tracking' AND status = 'completed'
              AND has_result AND json_extract_string(request_json, '$.payload.mode') = 'signals'
              AND json_extract_string(request_json, '$.payload.market') IS NULL
        ), recent AS (
            SELECT job_id, signal_date,
                   row_number() OVER (PARTITION BY signal_date ORDER BY updated_at DESC) AS rank
            FROM candidates
            WHERE signal_date IS NOT NULL
        )
        SELECT j.job_id, j.request_json, j.state_json, j.result_json
        FROM (
            SELECT job_id FROM recent r WHERE rank = 1
              AND (SELECT count(*) FROM pool_simulation_signals s
                   WHERE s.trade_date = r.signal_date) < 2
            ORDER BY signal_date DESC LIMIT 10
        ) r JOIN strategy_jobs j USING (job_id)
        """
    ).fetchall()
    for job_id, request_json, state_json, result_json in rows:
        finished = json.loads(state_json).get("finished_at")
        if not isinstance(finished, (int, float)):
            continue
        archive_simulation_signals(
            connection,
            job_id,
            json.loads(request_json),
            json.loads(result_json),
            finished_at=datetime.fromtimestamp(finished, ZoneInfo("Asia/Shanghai")),
        )
