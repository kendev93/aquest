from __future__ import annotations

import multiprocessing
import os
import queue
from concurrent.futures import Future, ProcessPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from aquest.adapters import market_data_sync_staged as market_data_sync_module
from aquest.adapters.market_data_sync import MarketDataSync
from aquest.adapters.market_sync import MarketDataCancelledError, MarketSyncConfig
from aquest.market_data.staging import (
    _DEFAULT_REQUEST_INTERVAL_SECONDS,
    CsvStageWriter,
    ProcessRateGate,
    ProviderStagePlan,
    StageTarget,
    StageWorkerRequest,
    StageWorkerResult,
    _target_range_label,
    cleanup_stale_staging,
    create_rate_state,
    rate_state_snapshot,
    run_stage_worker,
    staging_directory,
)
from aquest.market_data.store import MarketDataStore


def _target(code: str = "600000") -> StageTarget:
    return StageTarget(
        provider="eastmoney",
        market="SH",
        code=code,
        instrument_type="stock",
        board="main",
        name="浦发银行",
        requested_ranges=((date(2024, 1, 1), date(2024, 1, 31)),),
        existing_first_date=None,
        existing_last_date=None,
        existing_bar_count=0,
        existing_latest_rows=(),
    )


def _staged_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
            "open": [10.0, 11.0],
            "high": [11.0, 12.0],
            "low": [9.0, 10.0],
            "close": [10.5, 11.5],
            "volume": [1000.0, 1200.0],
            "amount": [10000.0, 13800.0],
            "bar_status": ["completed", "completed"],
        }
    )


def test_csv_stage_writer_writes_rows_for_copy(tmp_path: Path) -> None:
    main = MarketDataStore(tmp_path / "market-db")
    stage_path = tmp_path / "worker-0.csv"

    with CsvStageWriter(str(stage_path)) as writer:
        written = writer.write_target(
            _target(),
            _staged_frame(),
            status="updated",
            range_start="2024-01-02",
            range_end="2024-01-03",
            retries=0,
            history_source="eastmoney",
        )

    assert written == 2
    assert main.status().bar_count == 0
    assert stage_path.is_file()
    assert len(stage_path.read_text(encoding="utf-8").splitlines()) == 2


def test_stage_merge_preserves_local_rows_and_is_idempotent(tmp_path: Path) -> None:
    main = MarketDataStore(tmp_path / "market-db")
    local = _staged_frame()
    main.replace_local_bars("SH", "600000", "stock", local.iloc[[0]].copy())
    stage_path = tmp_path / "worker-0.csv"

    with CsvStageWriter(stage_path) as writer:
        writer.write_target(
            _target(),
            _staged_frame(),
            status="updated",
            range_start="2024-01-02",
            range_end="2024-01-03",
            retries=0,
            history_source="eastmoney",
        )

    first = main.merge_online_stage(stage_path)
    second = main.merge_online_stage(stage_path)
    bars = main.read_bars("SH", "600000")

    assert first.merged_rows == 1
    assert second.merged_rows == 1
    assert len(bars) == 2
    assert list(bars["source"]) == ["local", "online"]
    assert list(bars["close"]) == [10.5, 11.5]


def test_refresh_merge_rolls_back_replacement_when_cancelled_before_commit(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _staged_frame())
    before = store.read_bars("SH", "600000")
    stage = tmp_path / "refresh.csv"
    with CsvStageWriter(str(stage)) as writer:
        writer.write_target(_target(), _staged_frame().assign(close=12.0))

    def cancel_at_commit(done: int, total: int) -> None:
        if done == total:
            raise MarketDataCancelledError("cancelled")

    with pytest.raises(MarketDataCancelledError):
        store.merge_online_stages([stage], progress=cancel_at_commit, replace_history=True)
    pd.testing.assert_frame_equal(store.read_bars("SH", "600000"), before)


def test_stage_merge_does_not_downgrade_completed_bars_to_provisional(tmp_path: Path) -> None:
    """盘中重放（重试 / --as-of / 定时任务）不能把已收盘的行写成 provisional。

    所有读路径默认只认 completed，一旦被覆盖，这一天会从选股、回测、画图里
    整体消失。
    """

    store = MarketDataStore(tmp_path / "market-db")
    first_stage = tmp_path / "worker-0.csv"
    with CsvStageWriter(first_stage) as writer:
        writer.write_target(
            _target(),
            _staged_frame(),
            status="updated",
            range_start="2024-01-02",
            range_end="2024-01-03",
            retries=0,
            history_source="eastmoney",
        )
    assert store.merge_online_stage(first_stage).merged_rows == 2

    replay = _staged_frame()
    replay["bar_status"] = ["provisional", "provisional"]
    second_stage = tmp_path / "worker-1.csv"
    with CsvStageWriter(second_stage) as writer:
        writer.write_target(
            _target(),
            replay,
            status="updated",
            range_start="2024-01-02",
            range_end="2024-01-03",
            retries=0,
            history_source="eastmoney",
        )

    report = store.merge_online_stage(second_stage)
    bars = store.read_bars("SH", "600000")

    assert report.merged_rows == 0
    assert len(bars) == 2
    assert sorted(bars["bar_status"]) == ["completed", "completed"]
    assert list(bars["close"]) == [10.5, 11.5]


def test_stage_merge_preserves_each_fetched_bar_provider(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    stage_path = tmp_path / "worker-0.csv"
    incoming = _staged_frame()
    incoming["provider"] = ["tencent", "eastmoney"]

    with CsvStageWriter(stage_path) as writer:
        writer.write_target(
            _target(),
            incoming,
            status="updated",
            range_start="2024-01-02",
            range_end="2024-01-03",
            retries=0,
            history_source="tencent+eastmoney",
        )

    store.merge_online_stage(stage_path)
    bars = store.read_bars("SH", "600000")

    assert list(bars["provider"].astype(str)) == ["tencent", "eastmoney"]
    assert next(ref for ref in store.list_instruments() if ref.code == "600000").provider == "mixed"


def test_merging_all_stages_in_one_pass_keeps_every_instrument(tmp_path: Path) -> None:
    """8 个分片一次并进主库：行、覆盖区间与进度都要对。"""

    store = MarketDataStore(tmp_path / "market-db")
    codes = ("600000", "600001", "600002")
    paths = []
    for index, code in enumerate(codes):
        path = tmp_path / f"worker-{index}.csv"
        with CsvStageWriter(path) as writer:
            writer.write_target(
                _target(code),
                _staged_frame(),
                status="updated",
                range_start="2024-01-02",
                range_end="2024-01-03",
                retries=0,
                history_source="eastmoney",
            )
        paths.append(path)

    calls: list[tuple[int, int]] = []
    report = store.merge_online_stages(
        paths, progress=lambda done, total: calls.append((done, total))
    )

    assert report.staged_rows == len(codes) * 2
    assert report.merged_rows == len(codes) * 2
    assert report.affected_instruments == len(codes)
    # 每一步都回调一次：拖挂 3 个分片 + 建临时表 + 刷新覆盖区间。
    assert calls[0] == (1, len(paths) + 2)
    assert calls[-1] == (len(paths) + 2, len(paths) + 2)
    for code in codes:
        assert len(store.read_bars("SH", code)) == 2
    covered = {(item.code, item.bar_count) for item in store.list_instruments()}
    assert covered == {(code, 2) for code in codes}


def test_merging_stages_deduplicates_overlapping_keys(tmp_path: Path) -> None:
    """两个分片写同一 (market, code, date, basis) 时只能保留一行。

    ``DELETE ... USING`` 对重复的 incoming 只删一次，不去重就会让整批 INSERT
    撞唯一约束回滚——一次全市场同步的下载成果全部作废。
    """

    store = MarketDataStore(tmp_path / "market-db")
    paths = []
    for index, close in enumerate((10.5, 12.0)):
        path = tmp_path / f"worker-{index}.csv"
        frame = _staged_frame()
        frame["close"] = [close, close + 1]
        with CsvStageWriter(path) as writer:
            writer.write_target(
                _target(),
                frame,
                status="updated",
                range_start="2024-01-02",
                range_end="2024-01-03",
                retries=0,
                history_source="eastmoney",
            )
        paths.append(path)

    report = store.merge_online_stages(paths)
    bars = store.read_bars("SH", "600000")

    assert report.merged_rows == 2
    assert len(bars) == 2


def test_cleanup_stale_staging_removes_only_old_job_directories(tmp_path: Path) -> None:
    staging_root = tmp_path / ".sync-staging"
    old_job = staging_root / "old-job"
    fresh_job = staging_root / "fresh-job"
    old_job.mkdir(parents=True)
    fresh_job.mkdir(parents=True)
    old_timestamp = datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
    os.utime(old_job, (old_timestamp, old_timestamp))

    removed = cleanup_stale_staging(staging_root, max_age_seconds=60)

    assert removed == (old_job,)
    assert not old_job.exists()
    assert fresh_job.exists()


def test_range_label_clamps_the_right_end_to_a_real_session() -> None:
    """区间右端是「下载到今天为止」的自然日语义：周六那一段一只票都不会有日线。

    进度里把非交易日写成区间终点，会让人以为同步在下的一天根本不存在（2026-10-24 实测
    如此）。这里只改文案，``requested_ranges`` 本身不动——收盘前那一轮仍然要取当天的
    临时日线。
    """

    weekend = replace(_target(), requested_ranges=((date(2026, 10, 12), date(2026, 10, 24)),))
    config = MarketSyncConfig()

    assert _target_range_label(weekend, config) == "2026-10-12 → 2026-10-24"
    assert _target_range_label(weekend, config, date(2026, 10, 23)) == "2026-10-12 → 2026-10-23"
    assert weekend.requested_ranges == ((date(2026, 10, 12), date(2026, 10, 24)),)

    # 补齐历史的两段区间里只有尾段越界；头段本来就是历史上的交易日，不碰。
    split = replace(
        _target(),
        requested_ranges=(
            (date(1990, 12, 19), date(2016, 1, 4)),
            (date(2026, 10, 22), date(2026, 10, 24)),
        ),
    )
    assert _target_range_label(split, config, date(2026, 10, 23)) == (
        "1990-12-19 → 2016-01-04；2026-10-22 → 2026-10-23"
    )

    # 收端比区间起点还早时什么都不改，不能倒着写区间。
    assert _target_range_label(weekend, config, date(2026, 1, 1)) == "2026-10-12 → 2026-10-24"


def test_stage_worker_entrypoint_runs_in_a_spawned_process(tmp_path: Path) -> None:
    manager = multiprocessing.get_context("spawn").Manager()
    rate_state, rate_lock = create_rate_state(manager)
    request = StageWorkerRequest(
        worker_id=0,
        stage_path=str(tmp_path / "worker-0.csv"),
        provider="eastmoney",
        targets=(),
        config=MarketSyncConfig(),
        as_of=datetime(2026, 9, 12, 16, 0, tzinfo=timezone.utc),
        cancel_event=manager.Event(),
        rate_state=rate_state,
        rate_lock=rate_lock,
        event_queue=manager.Queue(),
    )
    try:
        with ProcessPoolExecutor(
            max_workers=1,
            mp_context=multiprocessing.get_context("spawn"),
        ) as executor:
            result = executor.submit(run_stage_worker, request).result(timeout=10)
    finally:
        manager.shutdown()

    assert result.processed == 0
    assert Path(result.stage_path).is_file()


def test_process_rate_gate_backoffs_and_recovers_per_provider() -> None:
    manager = multiprocessing.get_context("spawn").Manager()
    try:
        rate_state, rate_lock = create_rate_state(manager)
        from aquest.market_data.staging import ProcessRateGate

        gate = ProcessRateGate(rate_state, rate_lock)
        gate.report(provider="eastmoney", success=False, throttled=True)
        backed_off = rate_state_snapshot(rate_state)
        for _ in range(32):
            gate.report(provider="eastmoney", success=True)
        recovered = rate_state_snapshot(rate_state)
    finally:
        manager.shutdown()

    assert backed_off["rate_limit_events"] == 1
    assert backed_off["backoffs"] == 1
    assert (
        recovered["by_provider"]["eastmoney"]["request_interval_seconds"]
        < backed_off["by_provider"]["eastmoney"]["request_interval_seconds"]
    )


def test_process_rate_gate_tracks_the_tencent_source() -> None:
    """腾讯是日线主源，限流状态里必须有它那一份。

    只给东财建状态的话，worker 第一次请求就会 ``KeyError: next_allowed_tencent``，
    整个进程池同步一起失败——而且崩溃前还会把请求误记到东财的桶里。
    """

    manager = multiprocessing.get_context("spawn").Manager()
    try:
        rate_state, rate_lock = create_rate_state(manager)
        gate = ProcessRateGate(rate_state, rate_lock)
        gate.wait("tencent")
        gate.report(provider="tencent", success=False, throttled=True)
        gate.wait("tencent")
        snapshot = rate_state_snapshot(rate_state)
    finally:
        manager.shutdown()

    assert snapshot["rate_limit_events"] == 1
    assert snapshot["backoffs"] == 1
    tencent = snapshot["by_provider"]["tencent"]
    # 退避必须只作用在被限流的那个源上，东财的间隔不受影响。
    assert tencent["request_interval_seconds"] > _DEFAULT_REQUEST_INTERVAL_SECONDS
    assert (
        snapshot["by_provider"]["eastmoney"]["request_interval_seconds"]
        == _DEFAULT_REQUEST_INTERVAL_SECONDS
    )


def test_process_rate_gate_backfills_a_provider_missing_from_the_state() -> None:
    """旧进程传来的状态可能缺某个 provider，不能让它直接 KeyError。"""

    manager = multiprocessing.get_context("spawn").Manager()
    try:
        rate_state = manager.dict({"next_allowed_eastmoney": 0.0})
        gate = ProcessRateGate(rate_state, manager.Lock())
        gate.wait("tencent")
        gate.report(provider="tencent", success=True)
        interval = float(rate_state["interval_tencent"])
        successes = int(rate_state["successes_tencent"])
    finally:
        manager.shutdown()

    assert interval > 0
    assert successes == 1


def test_market_data_sync_merges_staged_worker_results(monkeypatch, tmp_path: Path) -> None:
    class StagedProvider:
        def supports_process_staging(self):
            return True

        def prepare_stage_plan(self, config):
            del config
            return ProviderStagePlan(
                provider="eastmoney",
                targets=(_target(),),
                listed_instruments=1,
                filtered_instruments=0,
                new_instruments=0,
                existing_instruments=1,
                target_source="test",
                provider_version="test",
                instrument_list_fingerprint="fingerprint",
                as_of=datetime(2026, 9, 12, 16, 0, tzinfo=timezone.utc),
            )

        def sync(self, *args, **kwargs):
            raise AssertionError("staged provider should not use direct sync")

    class ImmediateExecutor:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        def submit(self, function, request):
            future = Future()
            try:
                future.set_result(function(request))
            except Exception as exc:
                future.set_exception(exc)
            return future

        def shutdown(self, **kwargs):
            del kwargs

    def fake_worker(request: StageWorkerRequest) -> StageWorkerResult:
        with CsvStageWriter(request.stage_path) as writer:
            rows = writer.write_target(
                request.targets[0],
                _staged_frame(),
                status="updated",
                range_start="2024-01-02",
                range_end="2024-01-03",
                retries=0,
                history_source="eastmoney",
            )
        return StageWorkerResult(
            worker_id=request.worker_id,
            stage_path=request.stage_path,
            processed=1,
            updated_files=1,
            unchanged_files=0,
            staged_rows=rows,
            errors=0,
            failure_reasons={},
            history_sources={"eastmoney": 1},
        )

    monkeypatch.setattr(market_data_sync_module, "ProcessPoolExecutor", ImmediateExecutor)
    monkeypatch.setattr(market_data_sync_module, "run_stage_worker", fake_worker)
    store = MarketDataStore(tmp_path / "market-db")
    report = MarketDataSync(
        store=store,
        eastmoney_sync=StagedProvider(),
    ).sync(MarketSyncConfig(universe="sh", sync_workers=8))

    assert report.execution_mode == "process_pool_staging"
    assert report.worker_count == 1
    assert report.staged_rows == 2
    assert report.merged_rows == 2
    assert report.written_bars == 2
    assert store.status().bar_count == 2
    assert not any(staging_directory(store.database_path).glob("*/worker-*.csv"))


def test_merge_failure_keeps_staged_files_for_retry(monkeypatch, tmp_path: Path) -> None:
    """合并失败不能删分片：全市场一轮下载是几小时，重下不可接受。"""

    class StagedProvider:
        def supports_process_staging(self):
            return True

        def prepare_stage_plan(self, config):
            del config
            return ProviderStagePlan(
                provider="eastmoney",
                targets=(_target(),),
                listed_instruments=1,
                filtered_instruments=0,
                new_instruments=0,
                existing_instruments=1,
                target_source="test",
                provider_version="test",
                instrument_list_fingerprint="fingerprint",
                as_of=datetime(2026, 9, 12, 16, 0, tzinfo=timezone.utc),
            )

        def sync(self, *args, **kwargs):
            raise AssertionError("staged provider should not use direct sync")

    class ImmediateExecutor:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        def submit(self, function, request):
            future = Future()
            try:
                future.set_result(function(request))
            except Exception as exc:
                future.set_exception(exc)
            return future

        def shutdown(self, **kwargs):
            del kwargs

    def fake_worker(request: StageWorkerRequest) -> StageWorkerResult:
        with CsvStageWriter(request.stage_path) as writer:
            rows = writer.write_target(
                request.targets[0],
                _staged_frame(),
                status="updated",
                range_start="2024-01-02",
                range_end="2024-01-03",
                retries=0,
                history_source="eastmoney",
            )
        return StageWorkerResult(
            worker_id=request.worker_id,
            stage_path=request.stage_path,
            processed=1,
            updated_files=1,
            unchanged_files=0,
            staged_rows=rows,
            errors=0,
            failure_reasons={},
            history_sources={"eastmoney": 1},
        )

    monkeypatch.setattr(market_data_sync_module, "ProcessPoolExecutor", ImmediateExecutor)
    monkeypatch.setattr(market_data_sync_module, "run_stage_worker", fake_worker)
    store = MarketDataStore(tmp_path / "market-db")

    def fail_merge(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("merge boom")

    monkeypatch.setattr(store, "merge_online_stages", fail_merge)

    with pytest.raises(RuntimeError, match="merge boom"):
        MarketDataSync(store=store, eastmoney_sync=StagedProvider()).sync(
            MarketSyncConfig(universe="sh", sync_workers=8)
        )

    assert list(staging_directory(store.database_path).glob("*/worker-*.csv"))


def test_drain_stage_events_publishes_the_running_download_count() -> None:
    """分片下载只有父进程知道总数：不把计数并进 detail，UI 就永远停在 0 / 总数。

    子进程上报的是"我这只票下完了"，它不知道总共下完了多少只——于是进度条在涨、
    "已下载 N / 总数"却一直是 0，看上去像卡死。
    """

    class _Queue:
        def __init__(self, events: list[dict[str, object]]) -> None:
            self._events = events

        def get_nowait(self) -> dict[str, object]:
            if not self._events:
                raise queue.Empty
            return self._events.pop(0)

    details: list[dict[str, object]] = []
    progress: list[tuple[int, int]] = []
    pending = _Queue(
        [
            {
                "kind": "started",
                "worker_id": 0,
                "market": "SH",
                "code": "600000",
                "name": "浦发银行",
            },
            {"kind": "finished", "detail": {"range_start": "2024-01-02"}},
            {"kind": "finished", "detail": {"range_start": "2024-01-03"}},
        ]
    )

    downloaded = market_data_sync_module._drain_stage_events(
        pending,
        downloaded=0,
        total=2,
        progress_callback=lambda current, total: progress.append((current, total)),
        detail_callback=lambda detail: details.append(dict(detail)),
    )

    assert downloaded == 2
    assert progress == [(1, 2), (2, 2)]
    assert details[1]["downloaded_targets"] == 1
    assert details[2]["downloaded_targets"] == 2
    # started 只说明"轮到谁了"：上一只票的区间必须清掉，否则 UI 会把别人的区间
    # 挂在当前标的名下（标题是这只、区间是上一只）。
    assert details[0]["range_start"] is None
    assert details[0]["range_end"] is None
    assert details[0]["bar_count"] is None


def test_timeouts_are_not_counted_as_rate_limiting() -> None:
    """超时按普通失败重试，不该把请求间隔翻倍或计进限流报表。"""

    from aquest.market_data.staging import is_throttling_error

    assert is_throttling_error(RuntimeError("HTTP 429 Too Many Requests")) is True
    assert is_throttling_error(RuntimeError("请求过于频繁")) is True
    assert is_throttling_error(TimeoutError("connection timed out")) is False
    assert is_throttling_error(RuntimeError("请求超时")) is False
