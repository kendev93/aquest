"""Process-pool worker bootstrap and risk-search pool holder for strategy discovery."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from aquest.indicators.cache import IndicatorCache
from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.store import MarketDataStore
from aquest.portfolio_backtest.service import PortfolioBacktestService

from .models import DiscoveryRequest, StrategyCandidate
from .snapshot import DiscoverySnapshot

if TYPE_CHECKING:
    from .service import StrategyDiscoveryService

_WORKER_DISCOVERY_SERVICE: StrategyDiscoveryService | None = None


def _init_discovery_worker(
    database_path: str,
    snapshot_path: str | None = None,
) -> None:
    global _WORKER_DISCOVERY_SERVICE
    from .service import StrategyDiscoveryService

    # 这里为每个 worker 独立创建只读存储会话，避免与主进程写事务互相等待，而
    # backend 的池表读写只能以读写模式打开（同锁语义实验见
    # docs/research-performance-log.md）。逐候选的查询已经由「公司行动按批次刷新」
    # 消掉，剩下的是每批一次开合，让出的窗口正是 backend 写进度用的。
    worker_store = MarketDataStore(database_path, read_only=True)
    market_adapter = StoreMarketDataAdapter(worker_store)
    worker_portfolio = PortfolioBacktestService(
        adapter=market_adapter,
        indicator_cache=IndicatorCache(),
    )
    _WORKER_DISCOVERY_SERVICE = StrategyDiscoveryService(
        portfolio_service=worker_portfolio,
        store=worker_store,
        market_data_adapter=market_adapter,
        discovery_snapshot=(DiscoverySnapshot(snapshot_path) if snapshot_path else None),
    )


def _evaluate_candidate_process(
    job: tuple[object, ...],
) -> Mapping[str, object]:
    # 旧版本在 database_path 之后还带一个外部共享行情库路径。那一整套共享
    # 行情集成已经移除，这里容忍历史元组形状并丢掉多余的字段。
    if len(job) == 7:
        job = (*job[:5], job[6])
    candidate, request, stage, fidelity, database_path, checkpoint = cast(
        tuple[
            StrategyCandidate,
            DiscoveryRequest,
            str,
            str | None,
            str,
            Mapping[str, object] | None,
        ],
        job,
    )
    if _WORKER_DISCOVERY_SERVICE is None:
        _init_discovery_worker(database_path)
    assert _WORKER_DISCOVERY_SERVICE is not None
    split = "search" if stage in {"coarse", "medium", "full"} else stage
    return _WORKER_DISCOVERY_SERVICE._evaluate_candidate(
        candidate,
        request,
        split,
        fidelity=fidelity,
        checkpoint=checkpoint,
    )


@dataclass
class _RiskEvaluationPool:
    requested_workers: int
    resources: ExitStack = field(default_factory=ExitStack)
    snapshot_path: str | None = None
    executor: ProcessPoolExecutor | None = None

    def close(self) -> None:
        self.executor = None
        self.snapshot_path = None
        self.resources.close()
