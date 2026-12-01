from __future__ import annotations

import pytest
from pydantic import ValidationError

from aquest.web.routers.strategy_pool import MAX_CANDIDATE_BYTES, PoolCandidateRequest
from aquest.web.routers.strategy_worker import (
    MAX_SNAPSHOT_BLOB_BYTES,
    WorkerPoolCheckpoint,
    WorkerPoolTrackingBatch,
)


def test_checkpoint_rejects_an_oversized_snapshot() -> None:
    with pytest.raises(ValidationError, match="跟踪快照内容过大"):
        WorkerPoolCheckpoint(
            worker_id="worker-1",
            entry={"snapshot_blob": "x" * (MAX_SNAPSHOT_BLOB_BYTES + 1)},
        )


def test_tracking_batch_rejects_an_oversized_entry() -> None:
    with pytest.raises(ValidationError, match="跟踪快照内容过大"):
        WorkerPoolTrackingBatch(
            worker_id="worker-1",
            entries=[{"snapshot_blob": "x" * (MAX_SNAPSHOT_BLOB_BYTES + 1)}],
        )


def test_manual_override_rejects_an_oversized_candidate() -> None:
    with pytest.raises(ValidationError, match="策略候选内容过大"):
        PoolCandidateRequest(
            candidate={
                "buy_rule": {"conditions": []},
                "sell_rule": {"conditions": []},
                "payload": "x" * (MAX_CANDIDATE_BYTES + 1),
            }
        )


def test_normal_sized_payloads_are_accepted() -> None:
    WorkerPoolCheckpoint(worker_id="worker-1", entry={"snapshot_blob": "{}"})
    PoolCandidateRequest(
        candidate={"buy_rule": {"conditions": []}, "sell_rule": {"conditions": []}}
    )
