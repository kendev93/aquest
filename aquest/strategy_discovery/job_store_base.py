"""Shared store handle and transaction helpers for the strategy job store mixins."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from aquest.market_data.postgres_state import PostgresStateSession
from aquest.market_data.store import MarketDataStore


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
