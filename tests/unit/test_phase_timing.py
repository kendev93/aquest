"""任务级分段耗时只做观测，不参与任何回测数值。"""

from __future__ import annotations

from aquest.strategy_pool.phase_timing import PHASES, PhaseTimings


def test_snapshot_reports_p50_p95_and_caches_until_new_samples() -> None:
    timings = PhaseTimings()
    for value in (10.0, 20.0, 30.0, 40.0, 100.0):
        timings.record("persist_wait_ms", value)

    snapshot = timings.snapshot()
    assert snapshot["persist_wait_ms"]["count"] == 5
    assert snapshot["persist_wait_ms"]["p50_ms"] == 30.0
    assert snapshot["persist_wait_ms"]["p95_ms"] == 100.0
    assert timings.snapshot() is not None  # 快照可重复读取
    assert set(snapshot) == {"persist_wait_ms"}


def test_measure_records_even_when_the_body_raises() -> None:
    timings = PhaseTimings()
    try:
        with timings.measure("progress_report_ms"):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert timings.snapshot()["progress_report_ms"]["count"] == 1


def test_invalid_samples_are_ignored() -> None:
    timings = PhaseTimings()
    timings.record("risk_search_ms", -1)
    timings.record("risk_search_ms", float("nan"))
    timings.record("unknown_phase", 5)
    assert timings.snapshot() == {}
    assert set(PHASES) == {
        "risk_search_ms",
        "replacement_review_ms",
        "progress_report_ms",
        "persist_wait_ms",
    }
