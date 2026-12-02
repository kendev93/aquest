"""过期任务清扫与「取消/接管后迟到结果」的联合验收。"""

from __future__ import annotations

import time

import pytest

from aquest.market_data.store import DuckDbMarketDataStore
from aquest.strategy_discovery.duckdb_job_store import DuckDbStrategyJobStore
from aquest.strategy_discovery.job_sweeper import StaleJobSweeper


def _store(tmp_path) -> DuckDbStrategyJobStore:
    return DuckDbStrategyJobStore(DuckDbMarketDataStore(tmp_path / "market.duckdb"))


def _sweeper(jobs: DuckDbStrategyJobStore) -> StaleJobSweeper:
    return StaleJobSweeper(jobs, stale_after_seconds=10)


def test_sweeper_does_not_touch_a_job_that_is_still_renewing(tmp_path) -> None:
    jobs = _store(tmp_path)
    jobs.create("job-renewing", operation="discovery", payload={}, description="续租中")
    assert jobs.claim_next("worker-a") == "job-renewing"
    jobs.update_from_worker("job-renewing", "worker-a", phase="searching", progress=0.1)
    jobs.heartbeat("job-renewing", "worker-a")

    jobs.create("job-dead", operation="discovery", payload={}, description="已停")
    assert jobs.claim_next("worker-b") == "job-dead"
    jobs.update("job-dead", heartbeat_at=time.time() - 600)

    assert _sweeper(jobs).sweep_once() == ["job-dead"]
    assert jobs.read_state("job-renewing")["status"] == "running"


def test_late_worker_result_cannot_override_a_job_requeued_by_the_sweeper(tmp_path) -> None:
    """回收 → 新 worker 接管 → 旧 worker 的迟到写入必须被 owner 守卫拒绝。"""

    jobs = _store(tmp_path)
    jobs.create("job-late", operation="discovery", payload={}, description="认领响应丢失")
    assert jobs.claim_next("worker-a") == "job-late"
    jobs.update("job-late", heartbeat_at=time.time() - 600)

    assert _sweeper(jobs).sweep_once() == ["job-late"]
    assert jobs.claim_next("worker-b") == "job-late"

    with pytest.raises(ValueError, match="不匹配|owner"):
        jobs.update_from_worker("job-late", "worker-a", phase="late")
    with pytest.raises(ValueError, match="不匹配|owner"):
        jobs.write_result_from_worker("job-late", "worker-a", {"history_id": "job-late"})

    completed = jobs.write_result_from_worker("job-late", "worker-b", {"history_id": "job-late"})
    assert completed["status"] == "completed"
    assert jobs.read_state("job-late")["status"] == "completed"


def test_sweeper_rejects_non_positive_intervals(tmp_path) -> None:
    jobs = _store(tmp_path)
    with pytest.raises(ValueError, match="必须大于 0"):
        StaleJobSweeper(jobs, interval_seconds=0)
    with pytest.raises(ValueError, match="必须大于 0"):
        StaleJobSweeper(jobs, stale_after_seconds=0)
