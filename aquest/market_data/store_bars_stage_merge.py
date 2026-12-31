"""Staged online-sync merge operations for the daily-bar repository."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from .postgres_state import PostgresStateSession
from .staging import StageMergeReport
from .store_bars_common import _BarsStoreBase

_STAGED_COLUMNS = (
    "market, code, instrument_type, board, trade_date,"
    " open, high, low, close, volume, amount, source,"
    " provider, price_basis, bar_status, imported_at"
)

_CREATE_STAGE_INPUT_SQL = (
    f"CREATE TEMP TABLE _postgres_stage_input AS "
    f"SELECT {_STAGED_COLUMNS} FROM daily_bars WITH NO DATA"
)

# daily_bars 的唯一键是 (market, code, trade_date, price_basis)，
# 而 DELETE ... USING 对重复的 incoming 行只删一次：不去重的话，
# 上游目标列表或跨 provider 出现重复键就会让整批 INSERT 撞约束回滚，
# 几个小时的下载成果全部作废。逐只写入路径早已 drop_duplicates，
# 合并路径也必须先收敛到每键一行（保留最后导入的那条）。
_CREATE_STAGED_ONLINE_SQL = f"""
    CREATE TEMP TABLE _staged_online AS
    SELECT {_STAGED_COLUMNS} FROM (
        SELECT *, row_number() OVER (
            PARTITION BY market, code, trade_date, price_basis
            ORDER BY imported_at DESC NULLS LAST
        ) AS _rn
        FROM (SELECT {_STAGED_COLUMNS} FROM _postgres_stage_input)
    ) WHERE _rn = 1
    """

_EXISTING_ONLINE_COUNT_SQL = """
    SELECT COUNT(*)
    FROM _staged_online AS incoming
    INNER JOIN daily_bars AS existing
      ON existing.market = incoming.market
     AND existing.code = incoming.code
     AND existing.trade_date = incoming.trade_date
     AND existing.price_basis = incoming.price_basis
     AND existing.source = 'online'
    """

_CHANGED_KEYS_SQL = """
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

_GROUPED_KEYS_SQL = """
    SELECT market, code, instrument_type, board,
           CASE WHEN COUNT(DISTINCT provider) > 1 THEN 'mixed'
                ELSE MIN(provider) END AS provider
    FROM _staged_online
    GROUP BY market, code, instrument_type, board
    ORDER BY market, code
    """

_MERGED_COUNT_SQL = """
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

_DELETE_ONLINE_SQL = """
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

_DELETE_REPLACED_LOCAL_SQL = """
    DELETE FROM daily_bars AS existing
    USING _staged_online AS incoming
    WHERE existing.market = incoming.market
      AND existing.code = incoming.code
      AND existing.trade_date = incoming.trade_date
      AND existing.price_basis = incoming.price_basis
      AND existing.source = 'local'
      AND incoming.bar_status = 'completed'
    """

_INSERT_ONLINE_SQL = """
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
        replace_history: bool = False,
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
            try:
                done = self._load_stage_shards(connection, paths, progress=progress, steps=steps)
                connection.execute("BEGIN")
                try:
                    if replace_history:
                        connection.execute(_DELETE_REPLACED_LOCAL_SQL)
                    staged_rows, existing_online_rows, changed_keys, keys = (
                        self._stage_merge_summary(connection)
                    )
                    merged_rows = self._stage_merge_merged_count(connection)
                    connection.execute(_DELETE_ONLINE_SQL)
                    connection.execute(_INSERT_ONLINE_SQL)
                    # 逐只刷新覆盖区间是 5,227 条 SQL（每条都要按 key 回表聚合一次）；
                    # 合成一条批量语句后只剩一次分组扫描。
                    self._refresh_merged_instruments(connection, changed_keys, keys)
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
            staged_rows=staged_rows,
            merged_rows=merged_rows,
            existing_online_rows=existing_online_rows,
            affected_instruments=len(keys),
        )

    @staticmethod
    def _load_stage_shards(
        connection: PostgresStateSession,
        paths: Sequence[Path],
        *,
        progress: Callable[[int, int], None] | None,
        steps: int,
    ) -> int:
        """建临时输入表并拖挂全部分片，去重后生成 _staged_online，返回已完成步数。"""

        connection.execute(_CREATE_STAGE_INPUT_SQL)
        done = 0
        for path in paths:
            connection.copy_csv("_postgres_stage_input", path)
            done += 1
            if progress is not None:
                progress(done, steps)
        connection.execute(_CREATE_STAGED_ONLINE_SQL)
        done += 1
        if progress is not None:
            progress(done, steps)
        return done

    @staticmethod
    def _stage_merge_summary(
        connection: PostgresStateSession,
    ) -> tuple[int, int, set[tuple[str, str]], list[tuple[object, ...]]]:
        """统计暂存行数、已有在线行数、变更标的集合与涉及标的列表。"""

        staged_row = connection.execute("SELECT COUNT(*) FROM _staged_online").fetchone()
        existing_online_row = connection.execute(_EXISTING_ONLINE_COUNT_SQL).fetchone()
        changed_key_rows = connection.execute(_CHANGED_KEYS_SQL).fetchall()
        changed_keys = {
            (str(market).strip().upper(), str(code).strip()) for market, code in changed_key_rows
        }
        keys = connection.execute(_GROUPED_KEYS_SQL).fetchall()
        return (
            int(staged_row[0] if staged_row else 0),
            int(existing_online_row[0] if existing_online_row else 0),
            changed_keys,
            keys,
        )

    @staticmethod
    def _stage_merge_merged_count(connection: PostgresStateSession) -> int:
        """统计本次真正写入的暂存行数（排除本地保护与降级保护）。"""

        merged_row = connection.execute(_MERGED_COUNT_SQL).fetchone()
        return int(merged_row[0] if merged_row else 0)

    def _refresh_merged_instruments(
        self,
        connection: PostgresStateSession,
        changed_keys: set[tuple[str, str]],
        keys: Sequence[tuple[object, ...]],
    ) -> None:
        """批量刷新合并涉及标的的覆盖区间与变更标记。"""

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
