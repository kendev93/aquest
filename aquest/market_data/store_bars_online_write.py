"""Online daily-bar upsert operations that never overwrite local rows."""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

import pandas as pd

from .classification import classify_board
from .models import InstrumentBoard, InstrumentType
from .postgres_state import PostgresStateSession
from .store_bars_common import _BarsStoreBase
from .store_base import _BAR_COLUMNS, _FRAME_COLUMNS, _clean_name


class _BarsOnlineWriteMixin(_BarsStoreBase):
    """Online daily-bar upserts with local-row protection."""

    def _prepare_online_frame(
        self,
        frame: pd.DataFrame,
        provider: str,
    ) -> tuple[pd.DataFrame, dict[tuple[str, str], str | None]] | None:
        """校验并规范化一只标的的在线日线，返回（待写入帧, 名称映射）。"""

        if provider not in {"tdx", "eastmoney", "tencent"}:
            raise ValueError(f"在线行情数据源无效: {provider}")
        if frame.empty:
            return None
        incoming_frame = frame.copy(deep=True)
        names_by_key: dict[tuple[str, str], str | None] = {}
        if "name" in incoming_frame.columns:
            for market, code, name in (
                incoming_frame[["market", "code", "name"]]
                .drop_duplicates(subset=["market", "code"], keep="last")
                .itertuples(index=False, name=None)
            ):
                names_by_key[(str(market).strip().upper(), str(code).strip())] = _clean_name(name)
        if "board" not in incoming_frame.columns:
            incoming_frame["board"] = [
                classify_board(str(market), str(code))
                for market, code in incoming_frame[["market", "code"]].itertuples(
                    index=False, name=None
                )
            ]
        required = {"market", "code", "instrument_type", "board", *_FRAME_COLUMNS}
        missing = sorted(required - set(incoming_frame.columns))
        if missing:
            raise ValueError(f"在线行情数据缺少字段: {', '.join(missing)}")
        if incoming_frame[["market", "code", "instrument_type", "board"]].isna().any().any():
            raise ValueError("在线行情数据缺少标的身份字段")
        normalized_parts: list[pd.DataFrame] = []
        group_columns = ["market", "code", "instrument_type", "board"]
        if "provider" in incoming_frame.columns:
            if incoming_frame["provider"].isna().any():
                raise ValueError("在线行情数据缺少来源字段")
            valid_providers = {"tdx", "eastmoney", "tencent"}
            unknown = set(incoming_frame["provider"].dropna().astype(str)) - valid_providers
            if unknown:
                raise ValueError(f"在线行情数据源无效: {', '.join(sorted(unknown))}")
            group_columns.append("provider")
        for grouped in incoming_frame.groupby(group_columns, sort=False):
            keys, group = grouped
            market, code, instrument_type, board = keys[:4]
            group_provider = str(keys[4]) if len(keys) == 5 else provider
            normalized_parts.append(
                self._store._normalize_frame(
                    group,
                    market=str(market),
                    code=str(code),
                    instrument_type=cast(InstrumentType, str(instrument_type)),
                    board=cast(InstrumentBoard, str(board)),
                    source="online",
                    provider=group_provider,
                )
            )
        if not normalized_parts:
            return None
        incoming = pd.concat(normalized_parts, ignore_index=True)
        incoming = incoming.sort_values(
            ["market", "code", "trade_date"], kind="stable"
        ).reset_index(drop=True)
        # 同一只票可能被拆进两个 (instrument_type, board) 分组各写一次，concat 之后就
        # 出现重复键。daily_bars 上有 UNIQUE(market, code, trade_date, price_basis)，而
        # DELETE ... USING 对重复的 incoming 行只删一次 ⇒ 撞约束整批回滚，同批几百只票
        # 的在线数据一起丢。本地写路径（upsert_local_bars）本来就有这一步。
        incoming = incoming.drop_duplicates(
            subset=["market", "code", "trade_date", "price_basis"], keep="last"
        ).reset_index(drop=True)
        return incoming, names_by_key

    def _upsert_online_frame(
        self,
        connection: PostgresStateSession,
        incoming: pd.DataFrame,
        provider: str,
        names_by_key: dict[tuple[str, str], str | None],
    ) -> tuple[int, int]:
        """把一只标的的在线日线写进调用方的事务里，返回（新写入, 已有在线行）。

        保护规则与计数跟 ``upsert_online_bars`` 同一套，只是事务由调用方开——批量入口
        因此能把多只标的的写入合到一个事务里（提交一次约 11 ms，日更五千多只时这是最大
        的一块固定开销）。
        """
        connection.register("_incoming_online_bars", incoming)
        eligible_row = connection.execute(
            """
            SELECT COUNT(*)
            FROM _incoming_online_bars AS incoming
            WHERE NOT EXISTS (
                SELECT 1 FROM daily_bars AS local
                WHERE local.market = incoming.market
                  AND local.code = incoming.code
                  AND local.trade_date = incoming.trade_date
                  AND local.price_basis = incoming.price_basis
                  AND local.source = 'local'
            )
              -- 被 completed/provisional 保护跳过的行不会真正写入，不能计进
              -- written_bars，否则重放历史日线时报表虚高。
              AND NOT EXISTS (
                SELECT 1 FROM daily_bars AS existing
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
        existing_online_row = connection.execute(
            """
            SELECT COUNT(*)
            FROM _incoming_online_bars AS incoming
            INNER JOIN daily_bars AS existing
              ON existing.market = incoming.market
             AND existing.code = incoming.code
             AND existing.trade_date = incoming.trade_date
             AND existing.price_basis = incoming.price_basis
             AND existing.source = 'online'
            """
        ).fetchone()
        eligible_count = int(eligible_row[0] if eligible_row else 0)
        existing_online_count = int(existing_online_row[0] if existing_online_row else 0)
        changed_key_rows = connection.execute(
            """
            SELECT DISTINCT incoming.market, incoming.code
            FROM _incoming_online_bars AS incoming
            LEFT JOIN daily_bars AS existing
              ON existing.market = incoming.market
             AND existing.code = incoming.code
             AND existing.trade_date = incoming.trade_date
             AND existing.price_basis = incoming.price_basis
             AND existing.source = 'online'
            WHERE NOT EXISTS (
                SELECT 1 FROM daily_bars AS local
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
              -- completed → provisional 是下面刻意拒绝写入的差异：行情一个字节
              -- 都没变，不该 bump updated_at（那会作废该标的的全部指标缓存）。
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
            (str(market).strip().upper(), str(code).strip()) for market, code in changed_key_rows
        }
        connection.execute(
            """
            DELETE FROM daily_bars AS existing
            USING _incoming_online_bars AS incoming
            WHERE existing.market = incoming.market
              AND existing.code = incoming.code
              AND existing.trade_date = incoming.trade_date
              AND existing.price_basis = incoming.price_basis
              AND existing.source = 'online'
              -- 盘中重放（重试 / --as-of / 定时任务）不该把已收盘的行降级成
              -- provisional：所有读路径都只认 completed，覆盖之后这一天会对
              -- 选股、回测、画图整体消失。
              AND NOT (
                existing.bar_status = 'completed'
                AND incoming.bar_status = 'provisional'
              )
            """
        )
        connection.execute(
            f"""
            INSERT INTO daily_bars ({", ".join(_BAR_COLUMNS)})
            SELECT {", ".join(f"incoming.{column}" for column in _BAR_COLUMNS)}
            FROM _incoming_online_bars AS incoming
            WHERE NOT EXISTS (
                SELECT 1 FROM daily_bars AS local
                WHERE local.market = incoming.market
                  AND local.code = incoming.code
                  AND local.trade_date = incoming.trade_date
                  AND local.price_basis = incoming.price_basis
                  AND local.source = 'local'
            )
            AND NOT EXISTS (
                SELECT 1 FROM daily_bars AS existing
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
        provenance_by_key: dict[tuple[str, str], set[str]] = {}
        for row in incoming[["market", "code", "provider"]].itertuples(index=False, name=None):
            provenance_by_key.setdefault((str(row[0]), str(row[1])), set()).add(str(row[2]))
        for market, code, instrument_type, board in (
            incoming[["market", "code", "instrument_type", "board"]]
            .drop_duplicates()
            .itertuples(index=False, name=None)
        ):
            key = (str(market).strip().upper(), str(code).strip())
            source_providers = provenance_by_key.get(key, {provider})
            instrument_provider = (
                next(iter(source_providers)) if len(source_providers) == 1 else "mixed"
            )
            self._store._refresh_instrument(
                connection,
                market,
                code,
                instrument_type,
                board,
                name=names_by_key.get((str(market).upper(), str(code))),
                provider=instrument_provider,
                force_updated_at=key in changed_keys,
            )
        connection.unregister("_incoming_online_bars")
        return (eligible_count, existing_online_count)

    def upsert_online_bars(
        self,
        frame: pd.DataFrame,
        *,
        provider: str = "eastmoney",
    ) -> tuple[int, int]:
        """Upsert online rows without overwriting any local row."""

        self._store._require_writer()
        prepared = self._prepare_online_frame(frame, provider)
        if prepared is None:
            return (0, 0)
        incoming, names_by_key = prepared
        with self._store.locked_write_transaction() as connection:
            return self._upsert_online_frame(connection, incoming, provider, names_by_key)

    def upsert_online_bars_many(
        self,
        frames: Sequence[pd.DataFrame],
        *,
        provider: str = "eastmoney",
    ) -> list[tuple[int, int]]:
        """多只标的的在线日线合成一个事务写入，按传入顺序返回每只的计数。

        逐只写实测 42 ms（其中 11.4 ms 是事务本身），五千多只就是几分钟的写锁占用。
        这里把整批的删除、插入与覆盖区间刷新各压成一条语句：1,104 万行、200 只一批的
        临时库上实测 0.66 ms/只（逐只 23.2 ms），行与 instruments 覆盖逐位一致。
        同一批里重复的 (market, code, trade_date) 按「末次胜出」保留，与逐只写一致。
        """

        self._store._require_writer()
        prepared = [self._prepare_online_frame(frame, provider) for frame in frames]
        results: list[tuple[int, int]] = [(0, 0)] * len(frames)
        active = [(index, item) for index, item in enumerate(prepared) if item is not None]
        if not active:
            return results
        incoming = pd.concat([item[0] for _, item in active], ignore_index=True)
        incoming = incoming.drop_duplicates(
            subset=["market", "code", "trade_date", "price_basis"], keep="last"
        ).reset_index(drop=True)
        names_by_key: dict[tuple[str, str], str | None] = {}
        for _, item in active:
            names_by_key.update(item[1])
        with self._store.locked_write_transaction() as connection:
            connection.register("_incoming_online_bars", incoming)
            try:
                eligible_rows = connection.execute(
                    """
                    SELECT incoming.market, incoming.code, incoming.trade_date,
                        incoming.price_basis,
                        SUM(CASE WHEN NOT EXISTS (
                                SELECT 1 FROM daily_bars AS local
                                WHERE local.market = incoming.market
                                  AND local.code = incoming.code
                                  AND local.trade_date = incoming.trade_date
                                  AND local.price_basis = incoming.price_basis
                                  AND local.source = 'local')
                            AND NOT EXISTS (
                                SELECT 1 FROM daily_bars AS existing
                                WHERE existing.market = incoming.market
                                  AND existing.code = incoming.code
                                  AND existing.trade_date = incoming.trade_date
                                  AND existing.price_basis = incoming.price_basis
                                  AND existing.source = 'online'
                                  AND existing.bar_status = 'completed'
                                  AND incoming.bar_status = 'provisional')
                            THEN 1 ELSE 0 END)
                    FROM _incoming_online_bars AS incoming
                    GROUP BY incoming.market, incoming.code, incoming.trade_date,
                             incoming.price_basis
                    """
                ).fetchall()
                existing_rows = connection.execute(
                    """
                    SELECT incoming.market, incoming.code, incoming.trade_date,
                        incoming.price_basis, COUNT(*)
                    FROM _incoming_online_bars AS incoming
                    INNER JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                     AND existing.source = 'online'
                    GROUP BY incoming.market, incoming.code, incoming.trade_date,
                             incoming.price_basis
                    """
                ).fetchall()
                changed_rows = connection.execute(
                    """
                    SELECT DISTINCT incoming.market, incoming.code
                    FROM _incoming_online_bars AS incoming
                    LEFT JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                     AND existing.source = 'online'
                    WHERE NOT EXISTS (
                        SELECT 1 FROM daily_bars AS local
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
                    for market, code in changed_rows
                }
                connection.execute(
                    """
                    DELETE FROM daily_bars AS existing
                    USING _incoming_online_bars AS incoming
                    WHERE existing.market = incoming.market
                      AND existing.code = incoming.code
                      AND existing.trade_date = incoming.trade_date
                      AND existing.price_basis = incoming.price_basis
                      AND existing.source = 'online'
                      AND NOT (
                        existing.bar_status = 'completed'
                        AND incoming.bar_status = 'provisional'
                      )
                    """
                )
                connection.execute(
                    f"""
                    INSERT INTO daily_bars ({", ".join(_BAR_COLUMNS)})
                    SELECT {", ".join(f"incoming.{column}" for column in _BAR_COLUMNS)}
                    FROM _incoming_online_bars AS incoming
                    WHERE NOT EXISTS (
                        SELECT 1 FROM daily_bars AS local
                        WHERE local.market = incoming.market
                          AND local.code = incoming.code
                          AND local.trade_date = incoming.trade_date
                          AND local.price_basis = incoming.price_basis
                          AND local.source = 'local'
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM daily_bars AS existing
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
                meta_rows = connection.execute(
                    "SELECT market, code, ANY_VALUE(instrument_type), ANY_VALUE(board) "
                    "FROM _incoming_online_bars GROUP BY market, code"
                ).fetchall()
                provenance: dict[tuple[str, str], set[str]] = {}
                for market, code, row_provider in connection.execute(
                    "SELECT market, code, provider FROM _incoming_online_bars GROUP BY 1, 2, 3"
                ).fetchall():
                    provenance.setdefault(
                        (str(market).strip().upper(), str(code).strip()), set()
                    ).add(str(row_provider))
                entries = []
                for market, code, instrument_type, board in meta_rows:
                    key = (str(market).strip().upper(), str(code).strip())
                    providers = provenance.get(key, {provider})
                    entries.append(
                        (
                            market,
                            code,
                            instrument_type,
                            board,
                            names_by_key.get(key),
                            next(iter(providers)) if len(providers) == 1 else "mixed",
                            None,
                            "active",
                            key in changed_keys,
                        )
                    )
                self._store._refresh_instruments_batch(connection, entries)
            finally:
                connection.unregister("_incoming_online_bars")

        # 计数按 (市场, 代码, 交易日, 口径) 分组，按每个帧自己的行回填——同一只票的不同
        # 日期可能分属两个帧（例如一条历史行加一条盘中行），按代码汇总会把它们混在一起。
        # 同一个 (代码, 交易日) 出现在两个帧里时批量看到的是写入前的快照，与逐只顺序写的
        # 第二帧会计到 existing_online 不同；同步器每只只取一帧，不会触发。
        def row_key(
            market: object, code: object, day: object, basis: object
        ) -> tuple[str, str, object, str]:
            return (
                str(market).strip().upper(),
                str(code).strip(),
                pd.Timestamp(day).date(),
                str(basis),
            )

        eligible = {
            row_key(market, code, day, basis): int(count)
            for market, code, day, basis, count in eligible_rows
        }
        existing = {
            row_key(market, code, day, basis): int(count)
            for market, code, day, basis, count in existing_rows
        }
        for index, item in active:
            keys = {
                row_key(market, code, day, basis)
                for market, code, day, basis in item[0][
                    ["market", "code", "trade_date", "price_basis"]
                ]
                .drop_duplicates()
                .itertuples(index=False, name=None)
            }
            results[index] = (
                sum(eligible.get(key, 0) for key in keys),
                sum(existing.get(key, 0) for key in keys),
            )
        return results

    def _count_matching_keys(self, frame: pd.DataFrame) -> int:
        if frame.empty:
            return 0
        with self._store.read_session() as connection:
            connection.register("_keys", frame[["market", "code", "trade_date", "price_basis"]])
            value = connection.execute(
                """
                SELECT COUNT(*)
                FROM daily_bars AS bars
                INNER JOIN _keys AS keys
                  ON bars.market = keys.market
                 AND bars.code = keys.code
                 AND bars.trade_date = keys.trade_date
                 AND bars.price_basis = keys.price_basis
                """
            ).fetchone()
            connection.unregister("_keys")
        return int(value[0] if value else 0)
