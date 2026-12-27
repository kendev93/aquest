import json
import zlib

import pytest

from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.store import MarketDataStore
from aquest.strategy_discovery.worker_api_client import TransientWorkerApiError
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking_store import PoolTrackingStore
from tests.integration.pool_tracking_replay_support import bars, candidate


def test_tracking_runner_reports_phase_timing_and_reuse(tmp_path):
    """计时埋点要能回答「慢在哪一段」：同一份数据第二次扫描必须全命中复用。

    每天全市场重放只多处理一个交易日，但单只的成本是按整段历史付的：读行情、建上下文、
    前缀校验、账户回放、全历史报告、存档哈希、快照编码各占多少，只有分开记才知道下次该
    动哪边；解压上一份检查点也在 compute 之外，同样要单独有一份账。复用那一轮的确定性
    最高：零回放、零检查点读取、零写库，连回放进程都不该起。
    """

    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import REPLAY_PHASE_KEYS, PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    codes = ("600000", "600001")
    for code in codes:
        store.replace_local_bars("SH", code, "stock", bars(3))
    pool = StrategyPoolStore(store)
    for code in codes:
        pool.upsert_automatic(
            market="SH",
            code=code,
            name="test",
            annual_candidate=candidate(),
            sharpe_candidate=None,
            data_fingerprint="a",
            config_fingerprint="b",
            source_job_id="job",
        )
    tracks = PoolTrackingStore(store)

    def save(item):
        return {
            "saved": tracks.save_snapshots(
                [(item["version_id"], item["signature"], item["snapshot_blob"], item["summary"])]
            )[0]
        }

    def run() -> dict:
        return PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
            {"objective": "annual_return", "as_of_date": "2026-09-03"},
            progress=lambda *args: None,
            abort_check=lambda: False,
            writer=save,
            batch_writer=lambda items: [save(item) for item in items],
        )

    first = run()["timing"]
    assert first["replayed_symbols"] == 2
    assert first["reused_symbols"] == 0
    assert first["replay_compute_s"] > 0
    assert first["write_s"] > 0
    assert first["total_s"] >= first["replay_wall_s"] > 0
    # 「慢在哪一段」要能直接读出来：除解压之外的阶段之和必须铺满 compute，
    # 漏计的那一段会在这里露出来（比如以前没人记的检查点解压）。
    assert first["decode_s"] == 0  # 第一轮没有上一份检查点可解压
    covered = sum(first[key] for key in REPLAY_PHASE_KEYS if key != "decode_s")
    assert covered == pytest.approx(first["replay_compute_s"], abs=0.1)

    second = run()["timing"]
    assert second["reused_symbols"] == 2
    assert second["replayed_symbols"] == 0
    assert second["replay_compute_s"] == 0
    assert second["snapshot_load_s"] == 0
    assert second["write_s"] == 0
    assert all(second[key] == 0 for key in REPLAY_PHASE_KEYS)
    # 全命中复用不该为一件不干的事去 spawn 进程：建 slot 要 spawn + import。
    assert second["worker_starts"] == 0


def test_tracking_runner_keeps_idle_slots_under_cpu_pressure(tmp_path, monkeypatch):
    """CPU 压力只该限制「还开几个」，不该拆掉已经建好的 slot。

    并发拉起来之后，抬高分位数的就是我们自己那批 worker：按 CPU 压力回收 slot，下一批
    又要重新 spawn + import（实测一轮 101 次启动，有效并行只有 2.4/8）。内存告警才是
    该回收的信号，那时每个活着的 slot 都真的占着那份常驻内存。
    """

    from aquest.concurrency import visible_cpu_count
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool import tracking_runner as runner_module
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    high_water = min(3, visible_cpu_count())
    monkeypatch.setenv("AQUEST_STRATEGY_POOL_MAX_WORKERS", str(high_water))
    # 爬坡间隔归零：压力一解除就立刻允许补 slot，回收过的实现一定会在这里多建进程。
    monkeypatch.setattr(runner_module, "TRACKING_RAMP_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(runner_module, "REPLAY_CHUNK_SIZE", 1)
    # 前两轮放开建满，中间三轮按高压压到「只剩在跑的那些」，之后一直放开。
    loads = iter([0.0] * 2 + [1e6] * 3 + [0.0] * 400)
    monkeypatch.setattr(runner_module, "get_cpu_load_average_1m", lambda: next(loads, 0.0))

    store = MarketDataStore(tmp_path / "market-db")
    codes = tuple(f"60000{i}" for i in range(8))
    for code in codes:
        store.replace_local_bars("SH", code, "stock", bars(3))
    pool = StrategyPoolStore(store)
    for code in codes:
        pool.upsert_automatic(
            market="SH",
            code=code,
            name="test",
            annual_candidate=candidate(),
            sharpe_candidate=None,
            data_fingerprint="a",
            config_fingerprint="b",
            source_job_id="job",
        )
    tracks = PoolTrackingStore(store)

    def save(item):
        return {
            "saved": tracks.save_snapshots(
                [(item["version_id"], item["signature"], item["snapshot_blob"], item["summary"])]
            )[0]
        }

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(high_water)).run(
        {"objective": "annual_return", "as_of_date": "2026-09-03"},
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=save,
        batch_writer=lambda items: [save(item) for item in items],
    )
    timing = result["timing"]
    assert timing["replayed_symbols"] == len(codes)
    assert result["failed_symbols"] == 0
    # 建过的进程数不得超过并发上限：拆掉再重建就会在这里超。
    assert timing["worker_starts"] <= high_water


def test_tracking_runner_waits_out_a_locked_state_db_before_starting(tmp_path, monkeypatch):
    """开跑第一把状态库读撞上 backend 的写事务时，等一等重试，而不是整单判死。

    2026-11-05 实测：扫描开跑 20 秒内 `current_versions()` 撞上「状态库当前被其它进程
    占用」，一轮就没了，用户只能再点一次。状态库的锁是秒级的，门口的读值得多等十几秒。
    """

    from aquest.market_data.store import MarketDataStoreError
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool import tracking_runner as runner_module
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    monkeypatch.setattr(runner_module, "_STATE_READ_RETRY_DELAYS_SECONDS", (0.0, 0.0))

    store = MarketDataStore(tmp_path / "market-db")
    codes = ("600000", "600001")
    for code in codes:
        store.replace_local_bars("SH", code, "stock", bars(3))
    pool = StrategyPoolStore(store)
    for code in codes:
        pool.upsert_automatic(
            market="SH",
            code=code,
            name="test",
            annual_candidate=candidate(),
            sharpe_candidate=None,
            data_fingerprint="a",
            config_fingerprint="b",
            source_job_id="job",
        )
    tracks = PoolTrackingStore(store)
    original = PoolTrackingStore.current_versions
    attempts = {"count": 0}

    def flaky_current_versions(self):
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise MarketDataStoreError("状态库当前被其它进程占用，请稍后重试")
        return original(self)

    monkeypatch.setattr(PoolTrackingStore, "current_versions", flaky_current_versions)

    def save(item):
        return {
            "saved": tracks.save_snapshots(
                [(item["version_id"], item["signature"], item["snapshot_blob"], item["summary"])]
            )[0]
        }

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        {"objective": "annual_return", "as_of_date": "2026-09-03"},
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=save,
        batch_writer=lambda items: [save(item) for item in items],
    )
    assert attempts["count"] == 3
    assert result["completed_symbols"] == 2


def test_tracking_runner_keeps_version_status_when_snapshot_transport_is_transient(tmp_path):
    """后端繁忙/网络抖动只是快照没落库：本轮信号照常产出，版本状态不能被标成 failed。"""

    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    pool = StrategyPoolStore(store)
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=candidate(),
        sharpe_candidate=None,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    tracks = PoolTrackingStore(store)
    snapshot_attempts: list[dict] = []
    errors: list[dict] = []

    def write_one(item):
        if "error" in item:
            errors.append(item)
            return {"saved": False}
        snapshot_attempts.append(item)
        raise TransientWorkerApiError("策略 worker API 响应超时或暂不可用")

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        {"objective": "annual_return", "as_of_date": "2026-09-03"},
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write_one,
    )

    assert len(snapshot_attempts) == 1
    assert errors == []
    assert result["failed_symbols"] == 0
    assert result["skipped_symbols"] == 1
    assert result["holding_snapshot_complete"] is True
    assert any(row["symbol"] == "SH600000" for row in result["states"])
    assert tracks.current_versions()[0]["status"] == "pending"


def test_tracking_runner_reuses_snapshot_until_market_data_changes(tmp_path, monkeypatch):
    """同一行情日、同一份数据不重放；同日数据被修正（修订号变化）必须重放。"""

    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    pool = StrategyPoolStore(store)
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=candidate(),
        sharpe_candidate=None,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    tracks = PoolTrackingStore(store)
    writes: list[dict] = []

    def save_one(item):
        writes.append(item)
        saved = tracks.save_snapshot(
            item["version_id"], item["signature"], item["snapshot_blob"], item["summary"]
        )
        return {"saved": saved}

    def run_once(writer) -> dict:
        return PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
            {"objective": "annual_return", "as_of_date": "2026-09-03"},
            progress=lambda *args: None,
            abort_check=lambda: False,
            writer=writer,
        )

    first = run_once(save_one)
    assert first["completed_symbols"] == 1
    assert len(writes) == 1
    version = tracks.current_versions()[0]
    assert version["summary"]["engine_version"] == "pool-account-v5"
    assert version["summary"]["data_revision"]
    assert version["summary"]["as_of_date"] == "2026-09-03"

    # 数据没变：第二轮直接复用上一份快照，不再逐只回放/落库。
    writes.clear()
    second = run_once(save_one)
    assert second["completed_symbols"] == 1
    assert second["skipped_symbols"] == 0
    assert second["failed_symbols"] == 0
    assert writes == []
    assert any(row["symbol"] == "SH600000" for row in second["states"])

    # 同一天的数据被修正：修订号变了，必须重放并写回新快照。
    corrected = bars(3)
    corrected.loc[2, ["close", "high", "low"]] = [16.0, 17.0, 13.0]
    store.replace_local_bars("SH", "600000", "stock", corrected)
    writes.clear()
    # 回放要读检查点，但按窗口成批取，不再一只一条连接。
    single_reads = {"count": 0}
    single_snapshot = tracks.snapshot

    def counting_snapshot(version_id: str) -> dict:
        single_reads["count"] += 1
        return single_snapshot(version_id)

    tracks.snapshot = counting_snapshot  # type: ignore[method-assign]
    from aquest.market_data.store import MarketDataStoreError
    from aquest.screening.jobs import TaskUserError
    from aquest.strategy_pool import tracking_runner as runner_module

    monkeypatch.setattr(runner_module, "_STATE_READ_RETRY_DELAYS_SECONDS", (0.0, 0.0))
    original_read = PoolTrackingStore.snapshot_blobs
    attempts = 0
    available = False

    def read_checkpoints(self, version_ids):
        nonlocal attempts
        attempts += 1
        if not available or attempts == 4:
            raise MarketDataStoreError("状态库暂时被占用")
        return original_read(self, version_ids)

    monkeypatch.setattr(PoolTrackingStore, "snapshot_blobs", read_checkpoints)
    with pytest.raises(TaskUserError, match="暂时无法读取策略跟踪检查点"):
        run_once(save_one)
    assert attempts == 3
    assert writes == []
    assert tracks.current_versions()[0]["summary"] == version["summary"]

    available = True
    third = run_once(save_one)
    assert attempts == 5
    assert single_reads["count"] == 0
    assert third["completed_symbols"] == 1
    assert len(writes) == 1
    assert (
        tracks.current_versions()[0]["summary"]["data_revision"]
        != version["summary"]["data_revision"]
    )


def test_batch_snapshot_read_matches_single_reads(tmp_path):
    """成批取检查点与逐只取结果一致，不存在的 id 直接漏掉。"""

    from aquest.strategy_pool.tracking_store import PoolTrackingStore

    store = MarketDataStore(tmp_path / "market-db")
    tracks = PoolTrackingStore(store)
    payloads = {
        "v1": {"summary": {"as_of_date": "2026-09-03"}, "checkpoint": {"cash": 1.0}},
        "v2": {"summary": {"as_of_date": "2026-09-03"}, "checkpoint": {"cash": 2.0}},
    }
    with store.state_write_transaction() as connection:
        for version_id, payload in payloads.items():
            connection.execute(
                """
                INSERT INTO pool_tracking_versions (
                    version_id, market, code, objective, source, signature,
                    candidate_json, created_at, is_current, summary_json, snapshot,
                    status, last_error, updated_at
                ) VALUES (?, 'SH', '600000', 'annual_return', 'automatic', 'sig',
                          '{}', '2026-09-01T00:00:00', TRUE, '{}', ?, 'ready', '',
                          '2026-09-03T00:00:00')
                """,
                [version_id, zlib.compress(json.dumps(payload).encode())],
            )

    batched = tracks.snapshots(["v1", "v2", "missing"])

    assert set(batched) == {"v1", "v2"}
    assert batched["v1"] == tracks.snapshot("v1")
    assert batched["v2"] == payloads["v2"]
    assert tracks.snapshots([]) == {}


def test_a_fully_reused_signal_scan_still_projects_every_symbol(tmp_path):
    """行情没变、整轮都命中复用快照时，仍要把每只标的都写进结果。

    复用路径不提交任何后台任务；以前「没有在跑的任务」被当成「扫完了」，只扫到第一组
    就停，周末的信号面板于是只剩一只标的、其余全部显示「信号待刷新」（2026-10-25 实测）。
    """

    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    pool = StrategyPoolStore(store)
    tracks = PoolTrackingStore(store)
    for market, code in (("SH", "600000"), ("SZ", "000001")):
        store.replace_local_bars(market, code, "stock", bars(3))
        pool.upsert_automatic(
            market=market,
            code=code,
            name=code,
            annual_candidate=candidate(),
            sharpe_candidate=None,
            data_fingerprint="a",
            config_fingerprint="b",
            source_job_id="job",
        )

    def save_one(item):
        return {
            "saved": tracks.save_snapshot(
                item["version_id"], item["signature"], item["snapshot_blob"], item["summary"]
            )
        }

    def run_once() -> dict:
        return PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
            {"objective": "annual_return", "as_of_date": "2026-09-03"},
            progress=lambda *args: None,
            abort_check=lambda: False,
            writer=save_one,
        )

    first = run_once()
    assert first["completed_symbols"] == 2

    # 数据没变：第二轮整轮复用上一份快照，也要把两只都投影出来，并且不再读检查点
    # （摘要里已经有上一轮算好的字段，解压一条检查点要 10 ms，全市场就是 40 秒）。
    reads = {"count": 0}
    snapshot = tracks.snapshot

    def counting(version_id: str) -> dict:
        reads["count"] += 1
        return snapshot(version_id)

    tracks.snapshot = counting  # type: ignore[method-assign]
    second = run_once()
    assert reads["count"] == 0
    assert second["completed_symbols"] == 2
    assert {row["symbol"] for row in second["states"]} == {"SH600000", "SZ000001"}
    assert second["states"] == first["states"]


def test_scheduler_trading_day_dedup_and_new_version_initialization(tmp_path):
    from types import SimpleNamespace

    from aquest.strategy_discovery.job_backend import DatabaseStrategyJobBackend
    from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
    from aquest.strategy_pool.tracking_scheduler import PoolTrackingScheduler

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    pool = StrategyPoolStore(store)
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=candidate(),
        sharpe_candidate=candidate(),
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    jobs = PostgresStrategyJobStore(store)
    backend = DatabaseStrategyJobBackend(
        store, jobs, market_data_adapter=StoreMarketDataAdapter(store)
    )
    scheduler = PoolTrackingScheduler(
        store,
        backend,
        SimpleNamespace(has_active_jobs=lambda *args: False),
        # 这个用例验证「按交易日去重」与「新版本触发初始化」，不看最短间隔，所以关掉它；
        # 间隔本身由下一个用例单独钉住。
        min_interval_seconds=0,
    )
    first = scheduler.submit_if_due()
    assert first
    assert scheduler.submit_if_due() is None
    jobs.update(first, status="failed")
    # Simulate attempted initialization failure: never loop automatically on the same input day.
    tracks = PoolTrackingStore(store)
    for v in tracks.current_versions():
        tracks.record_error(v["version_id"], "failed")
    assert scheduler.submit_if_due() is None
    new = candidate()
    new["config"]["stop_loss_pct"] = 0.1
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=new,
        sharpe_candidate=new,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="new",
    )
    initialization = scheduler.submit_if_due()
    assert initialization
    assert jobs.read_request(initialization)["payload"]["initialization"] is True
    assert len(jobs.read_request(initialization)["payload"]["version_ids"]) == 2
