"""Pool history, signal-day and risk-history queries for the strategy job store."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from aquest.market_data.postgres_state import PostgresStateSession
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import STATE_WRITE_LOCK
from aquest.market_data.sync_session import shanghai_now

from .job_store_codec import (
    POOL_SIGNAL_HISTORY_DAYS,
    _load_object,
)
from .job_store_summaries import (
    _pool_history_summary,
    _pool_mode_stats,
    _risk_optimization_history_summary,
)


class _JobStoreBase:
    """Shared attributes and connection helpers for strategy job store mixins."""

    _store: MarketDataStore

    @contextmanager
    def _read_connection(self) -> Iterator[PostgresStateSession]:
        """读策略只有一份：市场库的 `read_session`（只读优先 + 被自己打回就退回读写）。

        以前这里只重试、不退路：研究进程占着库时，池表读能退回读写继续服务，而任务
        表读等满预算直接抛错——同一个锁压力下两种行为。
        """

        with self._store.state_read_session() as connection:
            yield connection

    @contextmanager
    def _transaction(self) -> Iterator[PostgresStateSession]:
        with self._store.state_write_transaction() as connection:
            yield connection


class _JobPoolQueriesMixin(_JobStoreBase):
    """Read-only pool job history queries and signal result pruning."""

    def list_risk_optimization_history(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, object]:
        """List completed risk searches while leaving their full results in job rows."""

        if isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("风险寻优历史每页数量必须在 1 到 100 之间")
        if isinstance(offset, bool) or offset < 0:
            raise ValueError("风险寻优历史偏移量不能小于 0")
        with self._read_connection() as connection:
            total_row = connection.execute(
                """
                SELECT COUNT(*) FROM strategy_jobs
                WHERE operation = 'risk_optimization'
                  AND status = 'completed'
                  AND result_json IS NOT NULL
                """
            ).fetchone()
            rows = connection.execute(
                """
                SELECT job_id, request_json, state_json, result_json
                FROM strategy_jobs
                WHERE operation = 'risk_optimization'
                  AND status = 'completed'
                  AND result_json IS NOT NULL
                ORDER BY created_at DESC, job_id DESC
                LIMIT ? OFFSET ?
                """,
                [limit, offset],
            ).fetchall()
        items = [
            _risk_optimization_history_summary(
                str(row[0]),
                _load_object(row[1]),
                _load_object(row[2]),
                _load_object(row[3]),
            )
            for row in rows
        ]
        return {
            "items": items,
            "total": int(total_row[0]) if total_row else 0,
            "limit": limit,
            "offset": offset,
        }

    def latest_full_research_payload(self) -> dict[str, object] | None:
        """最近一次成功的手动全市场研究请求，供自动增量沿用研究参数。

        自动任务固定用默认参数的话，用户用非默认 ``risk_trials`` / ``max_hold_days``
        建出来的池会因为配置指纹不符而整池重研，等于悄悄换掉研究口径。这里只读
        任务信封，不解析结果；auto 任务自己带 ``automatic=true``，必须排除，否则
        第一次自动研究之后就会把默认参数固化下来。
        """

        with self._read_connection() as connection:
            row = connection.execute(
                """
                SELECT request_json FROM strategy_jobs
                WHERE operation = 'market_strategy_pool'
                  AND status = 'completed'
                  AND json_extract_string(request_json, '$.payload.mode') = 'full'
                  AND COALESCE(
                        TRY_CAST(
                            json_extract_string(request_json, '$.payload.automatic') AS BOOLEAN
                        ),
                        FALSE
                      ) = FALSE
                ORDER BY created_at DESC, job_id DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        request = _load_object(row[0])
        payload = request.get("payload") if isinstance(request, Mapping) else None
        return dict(payload) if isinstance(payload, Mapping) else None

    def latest_pool_signal_attempt(self, start: float, end: float) -> dict[str, object] | None:
        """Read any persisted signal attempt in a Shanghai calendar day, regardless of status."""

        with self._read_connection() as connection:
            row = connection.execute(
                """
                SELECT job_id, state_json FROM strategy_jobs
                WHERE operation IN ('market_strategy_pool','market_strategy_pool_tracking')
                  AND json_extract_string(request_json, '$.payload.mode') = 'signals'
                  AND created_at >= ? AND created_at < ?
                ORDER BY created_at DESC, job_id DESC LIMIT 1
                """,
                [start, end],
            ).fetchone()
        if row is None:
            return None
        return {"job_id": str(row[0]), "status": _load_object(row[1]).get("status")}

    def pool_signal_days(self, *, days: int = POOL_SIGNAL_HISTORY_DAYS) -> list[dict[str, object]]:
        """有信号结果可看的交易日：每个交易日取最后一次成功扫描，最多 ``days`` 天。

        给的是 ``as_of_date``（信号判定的那一天），不是任务提交时间——同一个交易日里跑的
        多轮扫描都归到同一天，页面上选到的日期和「买卖规则在那一天收盘后判定」是同一件事。
        日期取自提交时的 payload（回放的目标日），不解析结果本身：结果一份约 2 MB，全表
        2.58 GB，线上按结果解析会直接把查询内存吃爆。

        列表只收交易日：未来日期与周末是旧版本写入留下的脏行，放进下拉会被
        当成「最新」那一天，连带把默认视图和后续刷新都指错日子。
        """

        today = shanghai_now().date()
        with STATE_WRITE_LOCK, self._read_connection() as connection:
            rows = connection.execute(
                """
                WITH candidates AS (
                    SELECT job_id,
                        TRY_CAST(
                            json_extract_string(request_json, '$.payload.as_of_date') AS DATE
                        ) AS signal_date,
                        updated_at
                    FROM strategy_jobs
                    WHERE operation = 'market_strategy_pool_tracking'
                      AND status = 'completed'
                      AND has_result
                      AND json_extract_string(request_json, '$.payload.mode') = 'signals'
                      AND json_extract_string(request_json, '$.payload.market') IS NULL
                ), ranked AS (
                    SELECT job_id, signal_date,
                        ROW_NUMBER() OVER (
                            PARTITION BY signal_date ORDER BY updated_at DESC, job_id DESC
                        ) AS within_day
                    FROM candidates
                    WHERE signal_date IS NOT NULL
                      AND signal_date <= ?
                      AND isodow(signal_date) BETWEEN 1 AND 5
                )
                SELECT signal_date, job_id FROM ranked
                WHERE within_day = 1
                ORDER BY signal_date DESC LIMIT ?
                """,
                [today, days],
            ).fetchall()
        return [
            {
                "as_of_date": row[0].isoformat() if hasattr(row[0], "isoformat") else str(row[0]),
                "job_id": str(row[1]),
            }
            for row in rows
        ]

    def list_market_strategy_pool_history(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, object]:
        if isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("策略池任务历史每页数量必须在 1 到 100 之间")
        if isinstance(offset, bool) or offset < 0:
            raise ValueError("策略池任务历史偏移量不能小于 0")
        with self._read_connection() as connection:
            total_row = connection.execute(
                "SELECT COUNT(*) FROM strategy_jobs WHERE operation "
                "IN ('market_strategy_pool','market_strategy_pool_tracking')"
            ).fetchone()
            # 跟踪轮询每十分钟就写一条记录，纯按时间倒序的第一页很快全是
            # tracking 记录，跑了几小时的全市场研究会被挤出窗口。前端靠这份
            # 列表恢复运行中任务的进度，找不到就整个进度面板都不渲染。所以
            # 第一页先把非终态任务全部带上，剩余名额再按时间补终态历史。
            rows: list[tuple[object, ...]] = []
            history_limit = limit
            if offset == 0:
                active_rows = connection.execute(
                    """
                    SELECT job_id, request_json, state_json
                    FROM strategy_jobs WHERE operation
                    IN ('market_strategy_pool','market_strategy_pool_tracking')
                    AND status IN ('queued', 'running')
                    ORDER BY created_at DESC, job_id DESC LIMIT ?
                    """,
                    [limit],
                ).fetchall()
                rows.extend(active_rows)
                history_limit = limit - len(active_rows)
            if history_limit > 0:
                terminal_filter = " AND status NOT IN ('queued', 'running')" if offset == 0 else ""
                rows.extend(
                    connection.execute(
                        """
                        SELECT job_id, request_json, state_json
                        FROM strategy_jobs WHERE operation
                        IN ('market_strategy_pool','market_strategy_pool_tracking')
                        """
                        + terminal_filter
                        + """
                        ORDER BY created_at DESC, job_id DESC LIMIT ? OFFSET ?
                        """,
                        [history_limit, offset],
                    ).fetchall()
                )
        items = [
            _pool_history_summary(str(job_id), _load_object(raw_request), _load_object(raw_state))
            for job_id, raw_request, raw_state in rows
        ]
        return {
            "items": items,
            "total": int(total_row[0]) if total_row else 0,
            "limit": limit,
            "offset": offset,
        }

    def market_pool_job_stats(self) -> dict[str, object]:
        """Average and median durations of recent pool tasks, grouped by mode."""

        with self._read_connection() as connection:
            return _pool_mode_stats(connection)

    def _prune_signal_results(
        self, keep_job_id: str, *, days: int = POOL_SIGNAL_HISTORY_DAYS
    ) -> int:
        """把每个交易日重复的信号结果压到只剩最后一次，并且只留最近 ``days`` 个交易日。

        只摘 ``result_json``：任务行、状态与耗时统计全部留着，历史列表和平均值不受影响。
        ``keep_job_id`` 是刚写完的那一条，无论它落在哪个档位都保住，不会自裁。
        """

        with self._transaction() as connection:
            rows = connection.execute(
                """
                WITH candidates AS (
                    -- 交易日从提交时的 payload 读：那里写的就是这次回放的目标日，而且只有
                    -- 几十字节。早先版本这里解析 result_json（一份约 2 MB、全表 2.58 GB），
                    -- 线上第一次查询就把数据库内存吃爆了（500）。
                    SELECT job_id,
                        TRY_CAST(
                            json_extract_string(request_json, '$.payload.as_of_date') AS DATE
                        ) AS signal_date,
                        updated_at
                    FROM strategy_jobs
                    WHERE operation = 'market_strategy_pool_tracking'
                      AND status = 'completed'
                      AND result_json IS NOT NULL
                      AND json_extract_string(request_json, '$.payload.mode') = 'signals'
                      -- 只裁全市场那一份：个股级增量结果才几 KB，而且当天面板要把它们合并
                      -- 到全市场结果上，裁掉就把最新一天的显示弄坏了。
                      AND json_extract_string(request_json, '$.payload.market') IS NULL
                ), ranked AS (
                    SELECT job_id, signal_date,
                        DENSE_RANK() OVER (ORDER BY signal_date DESC NULLS LAST) AS day_rank,
                        ROW_NUMBER() OVER (
                            PARTITION BY signal_date ORDER BY updated_at DESC, job_id DESC
                        ) AS within_day,
                        ROW_NUMBER() OVER (ORDER BY updated_at DESC, job_id DESC) AS newest_rank
                    FROM candidates
                )
                UPDATE strategy_jobs AS jobs
                SET result_json = NULL, has_result = FALSE
                FROM ranked
                WHERE jobs.job_id = ranked.job_id
                  AND jobs.job_id <> ?
                  -- 最新那一条永远不裁：当天面板就靠它（它也刚被写进来，这道判断是兜底）。
                  AND ranked.newest_rank > 1
                  -- 解析不出目标日的记录不进列表也不裁（日期为空时 day_rank 也是空，
                  -- 下面的比较不成立），宁可留着也不误伤当天那份。
                  AND (ranked.day_rank > ? OR ranked.within_day > 1)
                RETURNING jobs.job_id
                """,
                [keep_job_id, days],
            ).fetchall()
        return len(rows)
