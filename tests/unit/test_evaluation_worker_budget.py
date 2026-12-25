from __future__ import annotations

import os
from concurrent.futures.process import BrokenProcessPool

import pytest

from aquest.screening.jobs import TaskCancelledError
from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget


def test_evaluation_budget_shares_processes_and_releases_leases_on_errors() -> None:
    budget = EvaluationWorkerBudget(8)
    with budget.stock():
        with budget.lease(8) as first:
            assert first == 8
            assert budget.available_workers == 0
        with budget.stock():
            with budget.lease(8) as first, budget.lease(8) as second:
                assert (first, second) == (4, 4)
                assert budget.available_workers == 0
            with pytest.raises(RuntimeError), budget.lease(8):
                raise RuntimeError("failed simulation")
            assert budget.available_workers == 8
    assert budget.available_workers == 8


def test_waiting_for_evaluation_capacity_is_cancellable() -> None:
    budget = EvaluationWorkerBudget(1)
    with budget.stock(), budget.lease(1):
        with pytest.raises(TaskCancelledError), budget.lease(1, abort_check=lambda: True):
            pytest.fail("must not enter cancelled work")
    with budget.lease(1) as workers:
        assert workers == 1


def test_discovery_executor_uses_shared_lease_and_restores_requested_workers(
    tmp_path, monkeypatch
) -> None:
    from aquest.market_data.store import MarketDataStore
    from aquest.strategy_discovery.service import StrategyDiscoveryService

    created = []

    class FakeExecutor:
        def __init__(self, **kwargs):
            created.append(kwargs["max_workers"])

        def shutdown(self, **kwargs):
            assert kwargs == {"wait": True, "cancel_futures": True}

    monkeypatch.setattr("aquest.strategy_discovery.service.ProcessPoolExecutor", FakeExecutor)
    budget = EvaluationWorkerBudget(4)
    store = MarketDataStore(tmp_path / "market-db")
    first = StrategyDiscoveryService(
        store=store, evaluation_workers=8, evaluation_worker_budget=budget
    )
    second = StrategyDiscoveryService(
        store=store, evaluation_workers=8, evaluation_worker_budget=budget
    )
    with budget.stock(), budget.stock():
        with first._evaluation_executor(), second._evaluation_executor():
            assert created == [2, 2]
            assert first._evaluation_workers == second._evaluation_workers == 2
            assert budget.available_workers == 0
    assert first._evaluation_workers == second._evaluation_workers == 8
    assert budget.available_workers == 4


def test_executor_start_failure_does_not_leak_shared_process_capacity(
    tmp_path, monkeypatch
) -> None:
    from aquest.market_data.store import MarketDataStore
    from aquest.strategy_discovery.service import StrategyDiscoveryService

    def fail(**kwargs):
        raise OSError("failed to start process")

    monkeypatch.setattr("aquest.strategy_discovery.service.ProcessPoolExecutor", fail)
    budget = EvaluationWorkerBudget(2)
    service = StrategyDiscoveryService(
        store=MarketDataStore(tmp_path / "market-db"),
        evaluation_workers=8,
        evaluation_worker_budget=budget,
    )
    with pytest.raises(OSError), budget.stock(), service._evaluation_executor():
        pytest.fail("executor must not start")
    assert budget.available_workers == 2
    assert service._evaluation_workers == 8


def test_reduced_budget_drains_running_processes_before_granting_more() -> None:
    budget = EvaluationWorkerBudget(8)
    with budget.lease(8) as workers:
        assert workers == 8
        budget.set_capacity(2)
        assert budget.available_workers == 0
        assert budget.in_use_workers == 8
        with pytest.raises(TaskCancelledError), budget.lease(1, abort_check=lambda: True):
            pytest.fail("must not start under pressure")
    assert budget.available_workers == 2
    with budget.lease(8) as workers:
        assert workers == 2
    budget.set_capacity(16)
    assert budget.available_workers == 16


@pytest.fixture
def scoped_discovery(tmp_path, monkeypatch):
    from aquest.market_data.store import MarketDataStore
    from aquest.strategy_discovery.service import StrategyDiscoveryService
    from aquest.strategy_discovery.snapshot import DiscoverySnapshotCache

    created = []

    class FakeExecutor:
        def __init__(self, *, max_workers, initargs, **kwargs):
            self.workers = max_workers
            self.snapshot = initargs[1]
            self.closed = False
            created.append(self)

        def shutdown(self, *, wait, cancel_futures):
            assert wait and cancel_futures and not self.closed
            self.closed = True

    monkeypatch.setattr("aquest.strategy_discovery.service.ProcessPoolExecutor", FakeExecutor)
    budget = EvaluationWorkerBudget(2)
    cache = DiscoverySnapshotCache(tmp_path / "snapshots")
    service = StrategyDiscoveryService(
        store=MarketDataStore(tmp_path / "market-db"),
        evaluation_workers=2,
        evaluation_worker_budget=budget,
        discovery_snapshot_cache=cache,
    )
    return service, cache, budget, created


def test_risk_pool_reuses_snapshot_and_closes_before_cache_replacement(scoped_discovery) -> None:
    service, cache, budget, created = scoped_discovery

    def build(path):
        (path / "manifest.json").write_text("{}")

    with service.reuse_risk_evaluation_pool():
        scope = service._risk_evaluation_pool.get()
        root, _ = cache.get_or_build("first", build)
        for _ in range(2):
            with service._snapshot_evaluation_executor(str(root), scope, abort_check=None) as pool:
                assert pool is created[0]
            assert len(created) == 1
            assert budget.in_use_workers == 2

        def before_replace():
            assert root.exists()
            scope.close()
            assert created[0].closed
            assert budget.in_use_workers == 0

        second, hit = cache.get_or_build("second", build, before_replace=before_replace)
        assert not hit and not root.exists()
        with service._snapshot_evaluation_executor(str(second), scope, abort_check=None) as pool:
            assert pool is created[1]
            assert pool.snapshot == str(second)
    assert all(pool.closed for pool in created)
    assert budget.available_workers == 2


def test_risk_pool_releases_on_worker_failure_and_cancellation(scoped_discovery) -> None:
    service, _, budget, created = scoped_discovery
    with service.reuse_risk_evaluation_pool():
        scope = service._risk_evaluation_pool.get()
        with (
            pytest.raises(BrokenProcessPool),
            service._snapshot_evaluation_executor("snapshot", scope, abort_check=None),
        ):
            raise BrokenProcessPool("worker stopped")
        assert created[0].closed and budget.available_workers == 2
        with service._snapshot_evaluation_executor("snapshot", scope, abort_check=None) as pool:
            assert pool is created[1]
        with (
            pytest.raises(TaskCancelledError),
            service._snapshot_evaluation_executor("snapshot", scope, abort_check=lambda: True),
        ):
            pytest.fail("must not reuse pool for cancelled work")
        assert created[1].closed and budget.available_workers == 2


def test_retained_risk_pool_yields_to_waiting_stock(scoped_discovery) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    service, _, budget, created = scoped_discovery
    waiting = Event()
    retry = Event()

    def other_stock():
        def check_cancelled():
            waiting.set()
            return retry.is_set()

        with budget.stock(), budget.lease(2, check_cancelled) as share:
            return share

    with ThreadPoolExecutor(max_workers=1) as thread, budget.stock():
        try:
            with service.reuse_risk_evaluation_pool():
                scope = service._risk_evaluation_pool.get()
                with service._snapshot_evaluation_executor("snapshot", scope, abort_check=None):
                    waiter = thread.submit(other_stock)
                    assert waiting.wait(timeout=5)
                    assert budget.in_use_workers == 2
                assert created[0].closed
                assert waiter.result(timeout=5) == 1
        finally:
            retry.set()
    assert budget.available_workers == 2


def _test_worker_initializer(database_path: str, snapshot_path: str | None) -> None:
    del database_path, snapshot_path


def _exit_worker() -> None:
    os._exit(7)


def test_spawned_risk_worker_crash_allows_next_rule_group(tmp_path, monkeypatch) -> None:
    from aquest.market_data.store import MarketDataStore
    from aquest.strategy_discovery.service import StrategyDiscoveryService
    from aquest.strategy_discovery.snapshot import DiscoverySnapshotCache

    monkeypatch.setattr(
        "aquest.strategy_discovery.service._init_discovery_worker", _test_worker_initializer
    )
    budget = EvaluationWorkerBudget(1)
    service = StrategyDiscoveryService(
        store=MarketDataStore(tmp_path / "market-db"),
        evaluation_workers=1,
        evaluation_worker_budget=budget,
        discovery_snapshot_cache=DiscoverySnapshotCache(tmp_path / "snapshots"),
    )

    with service.reuse_risk_evaluation_pool():
        scope = service._risk_evaluation_pool.get()
        with service._snapshot_evaluation_executor("snapshot", scope, abort_check=None) as first:
            first_pid = first.submit(os.getpid).result(timeout=20)
        with (
            pytest.raises(BrokenProcessPool),
            service._snapshot_evaluation_executor("snapshot", scope, abort_check=None) as reused,
        ):
            assert reused is first
            reused.submit(_exit_worker).result(timeout=20)
        assert budget.available_workers == 1
        with service._snapshot_evaluation_executor("snapshot", scope, abort_check=None) as new:
            assert new is not first
            assert new.submit(os.getpid).result(timeout=20) != first_pid
    assert budget.available_workers == 1
