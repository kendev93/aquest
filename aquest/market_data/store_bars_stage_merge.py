"""Staged online-sync merge operations for the daily-bar repository."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from .staging import StageMergeReport
from .store_bars_common import _BarsStoreBase


class _BarsStageMergeMixin(_BarsStoreBase):
    """Merge staged online-sync shards into the main daily_bars table."""

    def merge_online_stage(self, stage_path: str | Path) -> StageMergeReport:
        """单个分片就是「多分片合并」的特例。"""

        return self.merge_online_stages([stage_path])

    def merge_online_stages(
        self,
        stage_paths: Sequence[str | Path],
        *,
        progress: Callable[[int, int], None] | None = None,
    ) -> StageMergeReport:
        """一次把所有分片合并进主库。

        逐片合并会把 1,100 万行的 ``daily_bars`` 按「计数、变更键、删除、写入」重复扫
        8 遍；一次并进来只扫一遍。``progress`` 按步骤回调（拖挂分片、建临时表、刷新
        覆盖区间），不按分片号。
        """

        self._store._require_writer()
        paths = [Path(item).expanduser().resolve() for item in stage_paths]
        if not paths:
            return StageMergeReport(
                staged_rows=0,
                merged_rows=0,
                existing_online_rows=0,
                affected_instruments=0,
            )
        for path in paths:
            if not path.is_file():
                raise FileNotFoundError(f"行情分片数据库不存在: {path}")
        steps = len(paths) + 2
        done = 0
        with self._store.locked_write_connection() as connection:
            staged_columns = (
                "market, code, instrument_type, board, trade_date,"
                " open, high, low, close, volume, amount, source,"
                " provider, price_basis, bar_status, imported_at"
            )
            try:
                connection.execute(
                    f"CREATE TEMP TABLE _postgres_stage_input AS "
                    f"SELECT {staged_columns} FROM daily_bars WITH NO DATA"
                )
                for path in paths:
                    connection.copy_csv("_postgres_stage_input", path)
                    done += 1
                    if progress is not None:
                        progress(done, steps)
                union = f"SELECT {staged_columns} FROM _postgres_stage_input"
                # daily_bars 的唯一键是 (market, code, trade_date, price_basis)，
                # 而 DELETE ... USING 对重复的 incoming 行只删一次：不去重的话，
                # 上游目标列表或跨 provider 出现重复键就会让整批 INSERT 撞约束回滚，
                # 几个小时的下载成果全部作废。逐只写入路径早已 drop_duplicates，
                # 合并路径也必须先收敛到每键一行（保留最后导入的那条）。
                connection.execute(
                    f"""
                    CREATE TEMP TABLE _staged_online AS
                    SELECT {staged_columns} FROM (
                        SELECT *, row_number() OVER (
                            PARTITION BY market, code, trade_date, price_basis
                            ORDER BY imported_at DESC NULLS LAST
                        ) AS _rn
                        FROM ({union})
                    ) WHERE _rn = 1
                    """
                )
                done += 1
                if progress is not None:
                    progress(done, steps)
                staged_row = connection.execute("SELECT COUNT(*) FROM _staged_online").fetchone()
                existing_online_row = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM _staged_online AS incoming
                    INNER JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                     AND existing.source = 'online'
                    """
                ).fetchone()
                changed_key_rows = connection.execute(
                    """
                    SELECT DISTINCT incoming.market, incoming.code
                    FROM _staged_online AS incoming
                    LEFT JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                     AND existing.source = 'online'
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM daily_bars AS local
                        WHERE local.market = incoming.market
                          AND local.code = incoming.code
                          AND local.trade_date = incoming.trade_date
                          AND local.price_basis = incoming.price_basis
                          AND local.source = 'local'
                    )
                      AND (
                          existing.market IS NULL
                          OR existing.instrument_type IS DISTINCT FROM incoming.instrument_type
                          OR existing.board IS DISTINCT FROM incoming.board
                          OR existing.open IS DISTINCT FROM incoming.open
                          OR existing.high IS DISTINCT FROM incoming.high
                          OR existing.low IS DISTINCT FROM incoming.low
                          OR existing.close IS DISTINCT FROM incoming.close
                          OR existing.volume IS DISTINCT FROM incoming.volume
                          OR existing.amount IS DISTINCT FROM incoming.amount
                          OR existing.provider IS DISTINCT FROM incoming.provider
                          OR existing.bar_status IS DISTINCT FROM incoming.bar_status
                      )
                      -- completed → provisional 的差异正是下面刻意拒绝写入的那类；一行都
                      -- 没变就不该 bump updated_at（它会作废该标的的全部指标缓存）。
                      AND (
                          existing.market IS NULL
                          OR NOT (
                              existing.bar_status = 'completed'
                              AND incoming.bar_status = 'provisional'
                          )
                      )
                    """
                ).fetchall()
                changed_keys = {
                    (str(market).strip().upper(), str(code).strip())
                    for market, code in changed_key_rows
                }
                keys = connection.execute(
                    """
                    SELECT market, code, instrument_type, board,
                           CASE WHEN COUNT(DISTINCT provider) > 1 THEN 'mixed'
                                ELSE MIN(provider) END AS provider
                    FROM _staged_online
                    GROUP BY market, code, instrument_type, board
                    ORDER BY market, code
                    """
                ).fetchall()
                merged_row = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM _staged_online AS incoming
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM daily_bars AS local
                        WHERE local.market = incoming.market
                          AND local.code = incoming.code
                          AND local.trade_date = incoming.trade_date
                          AND local.price_basis = incoming.price_basis
                          AND local.source = 'local'
                    )
                      -- 被 completed/provisional 保护跳过的行不算真正写入。
                      AND NOT EXISTS (
                        SELECT 1
                        FROM daily_bars AS existing
                        WHERE existing.market = incoming.market
                          AND existing.code = incoming.code
                          AND existing.trade_date = incoming.trade_date
                          AND existing.price_basis = incoming.price_basis
                          AND existing.source = 'online'
                          AND existing.bar_status = 'completed'
                          AND incoming.bar_status = 'provisional'
                      )
                    """
                ).fetchone()
                connection.execute("BEGIN")
                try:
                    connection.execute(
                        """
                        DELETE FROM daily_bars AS existing
                        USING _staged_online AS incoming
                        WHERE existing.market = incoming.market
                          AND existing.code = incoming.code
                          AND existing.trade_date = incoming.trade_date
                          AND existing.price_basis = incoming.price_basis
                          AND existing.source = 'online'
                          -- 与 upsert_online_bars 同口径：盘中重放不该把已收盘的行降级
                          -- 成 provisional，否则这一天会从所有默认读路径上整体消失。
                          AND NOT (
                            existing.bar_status = 'completed'
                            AND incoming.bar_status = 'provisional'
                          )
                        """
                    )
                    connection.execute(
                        """
                        INSERT INTO daily_bars (
                            market, code, instrument_type, board, trade_date,
                            open, high, low, close, volume, amount, source,
                            provider, price_basis, bar_status, imported_at
                        )
                        SELECT incoming.market, incoming.code, incoming.instrument_type,
                               incoming.board, incoming.trade_date, incoming.open,
                               incoming.high, incoming.low, incoming.close, incoming.volume,
                               incoming.amount, incoming.source, incoming.provider,
                               incoming.price_basis, incoming.bar_status, incoming.imported_at
                        FROM _staged_online AS incoming
                        WHERE NOT EXISTS (
                            SELECT 1
                            FROM daily_bars AS local
                            WHERE local.market = incoming.market
                              AND local.code = incoming.code
                              AND local.trade_date = incoming.trade_date
                              AND local.price_basis = incoming.price_basis
                              AND local.source = 'local'
                        )
                          -- 上面没删掉（completed/provisional 保护），这里就不能再插，
                          -- 否则撞 (market, code, trade_date, price_basis) 唯一约束。
                          AND NOT EXISTS (
                            SELECT 1
                            FROM daily_bars AS existing
                            WHERE existing.market = incoming.market
                              AND existing.code = incoming.code
                              AND existing.trade_date = incoming.trade_date
                              AND existing.price_basis = incoming.price_basis
                              AND existing.source = 'online'
                              AND existing.bar_status = 'completed'
                              AND incoming.bar_status = 'provisional'
                        )
                        """
                    )
                    # 逐只刷新覆盖区间是 5,227 条 SQL（每条都要按 key 回表聚合一次）；
                    # 合成一条批量语句后只剩一次分组扫描。
                    self._store._refresh_instruments_batch(
                        connection,
                        [
                            (
                                str(market),
                                str(code),
                                str(instrument_type),
                                str(board),
                                None,
                                str(provider),
                                None,
                                "active",
                                (str(market).strip().upper(), str(code).strip()) in changed_keys,
                            )
                            for market, code, instrument_type, board, provider in keys
                        ],
                    )
                    done += 1
                    if progress is not None:
                        progress(done, steps)
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
            finally:
                connection.execute("DROP TABLE IF EXISTS _staged_online")
                connection.execute("DROP TABLE IF EXISTS _postgres_stage_input")
        return StageMergeReport(
            staged_rows=int(staged_row[0] if staged_row else 0),
            merged_rows=int(merged_row[0] if merged_row else 0),
            existing_online_rows=int(existing_online_row[0] if existing_online_row else 0),
            affected_instruments=len(keys),
        )
