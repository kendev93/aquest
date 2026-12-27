from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.store import MarketDataStore
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking import replay_account
from aquest.strategy_pool.tracking_store import PoolTrackingStore, encode_snapshot
from tests.integration.pool_tracking_replay_support import bars, candidate


def test_scheduler_does_not_rescan_the_same_day_more_often_than_the_interval(tmp_path):
    """研究跑着的时候每完成一只都会产生新版本，不能因此每几分钟就重扫一遍全市场。

    2026-10-19 实测：研究期间自动扫描每 4 分钟一次、每次 53–164 秒扫 4,409 只，一天 94 次，
    跟踪通道被占满，手动「刷新当天信号」只能排队。研究期间的新版本汇总到下一个半小时窗口
    再扫就够；手动刷新走接口，不受这个下限限制。
    """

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
        store, backend, SimpleNamespace(has_active_jobs=lambda *args: False)
    )
    assert scheduler.submit_if_due()

    # 研究又完成一只：新版本出现，但离上一次扫描还不到半小时，先不扫。
    newer = candidate()
    newer["config"]["stop_loss_pct"] = 0.1
    pool.upsert_automatic(
        market="SH",
        code="600001",
        name="新标的",
        annual_candidate=newer,
        sharpe_candidate=newer,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job-2",
    )
    assert scheduler.submit_if_due() is None


def test_detail_api_is_readonly_and_trade_pages_are_owned_by_symbol(tmp_path):
    from fastapi.testclient import TestClient

    from aquest.web.app import create_app

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    app = create_app(
        market_data_store=store, auto_sync_enabled=False, strategy_worker_token="test-token"
    )
    pool = app.state.strategy_pool_store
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
    tracks = PoolTrackingStore(store)
    v = tracks.current_versions()[0]
    service = PortfolioBacktestService(adapter=StoreMarketDataAdapter(store))
    snapshot = replay_account(service, service._adapter.stock_ref("", "SH", "600000"), v)
    assert tracks.save_snapshot(v["version_id"], v["signature"], *encode_snapshot(snapshot))
    with TestClient(app) as client:
        detail = client.get("/api/v1/strategy-pool/entries/SH/600000/detail")
        assert detail.status_code == 200
        assert len(detail.json()["data"]["objectives"]["annual_return"]) == 1
        url = f"/api/v1/strategy-pool/entries/SH/600000/versions/{v['version_id']}"
        assert client.get(url + "/curve").json()["data"]["backtest"]["equity_curve"]
        page = client.get(url + "/trades?limit=1&offset=0").json()["data"]
        assert len(page["items"]) == 1
        assert client.get(url.replace("600000", "600001") + "/trades").status_code == 404
        assert client.get("/api/v1/jobs/active").json()["data"] == []


def test_trade_pages_default_to_the_latest_settlement_first(tmp_path):
    """详情页的历史交易默认最近成交在前：打开详情关心的是刚发生的买卖，不是第一笔。

    分页由后端按 offset 切片，所以翻转必须发生在切片之前；前端只反转返回的
    items 会让第 2 页变成「次旧的 50 笔倒过来」，全局顺序就错了。
    """
    from fastapi.testclient import TestClient

    from aquest.web.app import create_app

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    app = create_app(
        market_data_store=store, auto_sync_enabled=False, strategy_worker_token="test-token"
    )
    app.state.strategy_pool_store.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=candidate(),
        sharpe_candidate=candidate(),
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    tracks = PoolTrackingStore(store)
    version = tracks.current_versions()[0]
    stored = [
        {"date": "2026-01-05", "direction": "BUY", "price": 10.0, "size": 100},
        {"date": "2026-03-11", "direction": "SELL", "price": 12.0, "size": 100},
        {"date": "2026-03-11", "direction": "BUY", "price": 13.0, "size": 50},
        {"date": "2026-05-20", "direction": "BUY", "price": 14.0, "size": 80},
    ]
    snapshot = {
        "summary": {
            "created_return": 0.2,
            "as_of_date": "2026-05-20",
            "baseline_date": "2026-01-01",
        },
        "checkpoint": {"trades": stored, "equity": [], "positions": {}},
    }
    assert tracks.save_snapshot(
        version["version_id"], version["signature"], *encode_snapshot(snapshot)
    )
    url = f"/api/v1/strategy-pool/entries/SH/600000/versions/{version['version_id']}/trades"

    with TestClient(app) as client:
        newest_first = client.get(f"{url}?scope=full").json()["data"]
        oldest_first = client.get(f"{url}?scope=full&order=asc").json()["data"]
        second_page = client.get(f"{url}?scope=full&limit=1&offset=1").json()["data"]

    assert [t["date"] for t in newest_first["items"]] == [
        "2026-05-20",
        "2026-03-11",
        "2026-03-11",
        "2026-01-05",
    ]
    # 同一天的成交不颠倒：稳定排序保留落库时的成交先后（先平仓、后开新仓）。
    assert [t["direction"] for t in newest_first["items"][1:3]] == ["SELL", "BUY"]
    assert [t["date"] for t in oldest_first["items"]] == [
        "2026-01-05",
        "2026-03-11",
        "2026-03-11",
        "2026-05-20",
    ]
    assert oldest_first["items"][1]["direction"] == "SELL"
    assert second_page["total"] == 4
    assert [t["date"] for t in second_page["items"]] == ["2026-03-11"]


def test_entries_project_the_post_launch_window_for_the_leaderboard(tmp_path):
    """/entries 把上线后窗口逐字段投影到每一行，收益榜才不用为一次排名解压每版的快照。

    榜和详情页必须读同一份 ``summary_json``：数字对不上就没有比较的意义。另一个方向
    同样重要——还没跑过跟踪的标的必须留空而不是给 0，否则「没数据」会被排成「平盘」。
    """
    from fastapi.testclient import TestClient

    from aquest.web.app import create_app

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    store.replace_local_bars("SZ", "000001", "stock", bars(2))
    app = create_app(
        market_data_store=store, auto_sync_enabled=False, strategy_worker_token="test-token"
    )
    pool = app.state.strategy_pool_store
    for market, code in (("SH", "600000"), ("SZ", "000001")):
        pool.upsert_automatic(
            market=market,
            code=code,
            name="test",
            annual_candidate=candidate(),
            sharpe_candidate=candidate(),
            data_fingerprint="a",
            config_fingerprint="b",
            source_job_id="job",
        )
    tracks = PoolTrackingStore(store)
    version = next(v for v in tracks.current_versions() if v["code"] == "600000")
    assert tracks.save_snapshot(
        version["version_id"],
        version["signature"],
        *encode_snapshot(
            {
                "summary": {
                    "created_return": 0.4,
                    "post_launch_return": 0.25,
                    "post_launch_benchmark_return": 0.05,
                    "post_launch_days": 12,
                    "has_post_launch_data": True,
                    "as_of_date": "2026-09-03",
                },
                "checkpoint": {"trades": [], "equity": [], "positions": {}},
            }
        ),
    )

    with TestClient(app) as client:
        items = client.get("/api/v1/strategy-pool/entries?objective=annual_return").json()["data"][
            "items"
        ]

    tracked = next(item for item in items if item["code"] == "600000")
    assert tracked["created_return"] == 0.4
    assert tracked["post_launch_return"] == 0.25
    assert tracked["post_launch_benchmark_return"] == 0.05
    assert tracked["post_launch_days"] == 12
    assert tracked["post_launch_has_data"] is True
    assert tracked["tracking_as_of_date"] == "2026-09-03"
    # 现价来自行情本身，不依赖跟踪摘要：空仓、没有跟踪版本的行也得有同一个数。
    assert tracked["latest_close"] == 15.0
    assert tracked["latest_close_date"] == "2026-09-03"

    # 还没有跟踪快照的标的：收益字段留空（不能凭空给 0），但现价照样有，取它自己的末棒。
    fresh = next(item for item in items if item["code"] == "000001")
    assert fresh["post_launch_return"] is None
    assert fresh["post_launch_has_data"] is None
    assert fresh["latest_close"] == 12.0
    assert fresh["latest_close_date"] == "2026-09-02"


def test_tracking_runner_deduplicates_goals_and_uses_shared_budget(tmp_path):
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3), name="浦发银行")
    pool = StrategyPoolStore(store)
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=candidate(),
        sharpe_candidate={"candidate_ref": "annual_return"},
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    tracks = PoolTrackingStore(store)
    budget = EvaluationWorkerBudget(2)

    def write(item):
        if item.get("error"):
            raise AssertionError(item["error"])
        return {
            "saved": tracks.save_snapshot(
                item["version_id"], item["signature"], item["snapshot_blob"], item["summary"]
            )
        }

    result = PoolTrackingRunner(store, budget).run(
        {"objective": "sharpe", "as_of_date": "2026-09-03"},
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write,
    )
    assert result["completed_symbols"] == 2
    assert result["failed_symbols"] == 0
    annual = result["results_by_objective"]["annual_return"]
    assert len(annual["states"]) == 1
    # 信号行的中文名：买入/卖出行是用跟踪版本字典拼的（只有 market/code），
    # 名字必须从行情库 instruments 表补。states 与 buy/sell 行出自同一个 dict，
    # 覆盖 states 就覆盖了全部三处消费方。
    assert annual["states"][0]["name"] == "浦发银行"
    # 信号面板是规则事实，与持仓互不覆盖：买入规则 close > 0 恒真，首日触发、
    # 次日开盘成交——as_of 当天既持仓、规则又为真，状态仍是「触发买入」，
    # 持仓事实由持仓面板与条目表的持仓中徽章表达（两者并排、不冲突）。
    assert annual["states"][0]["status"] == "buy"
    assert annual["buy_signals"][0]["name"] == "浦发银行"
    # 跟踪路径的持仓需带前端读取的 holding_return_pct（与信号扫描路径口径一致）
    holdings = annual["model_portfolio"]["holdings"]
    assert holdings and isinstance(holdings[0].get("holding_return_pct"), float)
    assert budget.available_workers == 2
    assert (
        len(
            {
                tracks.snapshot(v["version_id"])["summary"]["checkpoint_hash"]
                for v in tracks.current_versions()
            }
        )
        == 1
    )


def test_weak_strategy_signals_and_holdings_are_filtered_in_tracking_projection(tmp_path):
    """弱策略（全区间样本不足 / 跑输基准）的信号与持仓行不进三个列表。

    回归：2026-10-09 用户决策——买入 / 卖出 / 持仓三个面板只展示「值得按其
    行动」的策略；跟踪投影与信号扫描两条路径口径必须一致（quality 模块）。
    """
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "weak-filter-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3), name="浦发银行")
    store.replace_local_bars("SH", "600001", "stock", bars(3), name="强策略股")
    pool = StrategyPoolStore(store)

    def candidate(candidate_id: str, closed_trades: int, total_return: float):
        return {
            "candidate_id": candidate_id,
            "buy_rule": {
                "signals": [],
                "conditions": [dict(left_value="price.close", operator="gt", right_constant=0)],
            },
            "sell_rule": {
                "signals": [],
                "conditions": [dict(left_value="price.close", operator="lt", right_constant=0)],
            },
            "config": {
                "initial_cash": 1_000_000,
                "commission": 0,
                "min_commission": 0,
                "stamp_tax": 0,
                "slippage": 0,
                "execution": "next_open",
                "stop_loss_pct": None,
                "trailing_stop_pct": None,
                "stop_loss_cooldown_days": 0,
            },
            "metrics": {
                "full_period": {"closed_trades": closed_trades, "total_return": total_return}
            },
        }

    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="浦发银行",
        annual_candidate=candidate("weak", 5, 0.9),  # 全区间 5 笔：样本不足
        sharpe_candidate=None,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
        benchmark={"full_period": {"total_return": 0.5}},
    )
    pool.upsert_automatic(
        market="SH",
        code="600001",
        name="强策略股",
        annual_candidate=candidate("strong", 30, 0.8),  # 30 笔且跑赢基准
        sharpe_candidate=None,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
        benchmark={"full_period": {"total_return": 0.5}},
    )
    tracks = PoolTrackingStore(store)

    def write(item):
        if item.get("error"):
            raise AssertionError(item["error"])
        return {
            "saved": tracks.save_snapshot(
                item["version_id"], item["signature"], item["snapshot_blob"], item["summary"]
            )
        }

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        {"objective": "annual_return", "as_of_date": "2026-09-03"},
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write,
    )
    annual = result["results_by_objective"]["annual_return"]
    by_symbol = {row["symbol"]: row for row in annual["states"]}
    # 弱策略：买入信号隐藏、状态退回 held/flat，持仓行不出现
    assert by_symbol["SH600000"]["status"] in {"flat", "held"}
    assert all(row["symbol"] != "SH600000" for row in annual["buy_signals"])
    assert all(h["code"] != "600000" for h in annual["model_portfolio"]["holdings"])
    # 健康策略照常展示：买入信号 + 持仓行
    assert [row["symbol"] for row in annual["buy_signals"]] == ["SH600001"]
    assert [h["code"] for h in annual["model_portfolio"]["holdings"]] == ["600001"]


def test_tracking_both_rules_firing_show_in_both_panels(tmp_path):
    """买卖规则同时为真 → 两个面板各自展示规则事实，状态为「买卖均触发」。

    时序构造：买入 close > 0 恒真，首日触发、次日开盘成交；卖出 close > 13
    只在第三根为真（第二根为假，保证卖出不会在第三根开盘抢先平仓）。于是
    as_of 第三根：持仓中、买卖规则同时成立 → 状态「买卖均触发」，两个面板
    都有它，且当天仍列持仓中（动作都按次一交易日执行）。
    """
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "sell-gate-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3), name="浦发银行")
    pool = StrategyPoolStore(store)
    both = candidate()
    both["sell_rule"] = dict(
        signals=[], conditions=[dict(left_value="price.close", operator="gt", right_constant=13)]
    )
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=both,
        sharpe_candidate={"candidate_ref": "annual_return"},
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    tracks = PoolTrackingStore(store)

    def write(item):
        if item.get("error"):
            raise AssertionError(item["error"])
        return {
            "saved": tracks.save_snapshot(
                item["version_id"], item["signature"], item["snapshot_blob"], item["summary"]
            )
        }

    result = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        {"objective": "annual_return", "as_of_date": "2026-09-03"},
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write,
    )
    annual = result["results_by_objective"]["annual_return"]
    assert annual["states"][0]["status"] == "buy_sell"
    assert [row["symbol"] for row in annual["sell_signals"]] == ["SH600000"]
    assert [row["symbol"] for row in annual["buy_signals"]] == ["SH600000"]
    # 两个动作都按次一交易日执行，当天仍列持仓中。
    assert [f"{h['market']}{h['code']}" for h in annual["model_portfolio"]["holdings"]] == [
        "SH600000"
    ]


def test_partial_tracking_projects_only_applied_versions_for_both_objectives(tmp_path):
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    pool = StrategyPoolStore(store)
    automatic = candidate()
    manual = candidate()
    manual["candidate_id"] = "manual"
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=automatic,
        sharpe_candidate=automatic,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    pool.set_manual_override("SH", "600000", "annual_return", manual)
    tracks = PoolTrackingStore(store)
    versions = tracks.current_versions()
    manual_annual = next(
        v for v in versions if v["objective"] == "annual_return" and v["source"] == "manual"
    )
    automatic_annual = next(
        v for v in versions if v["objective"] == "annual_return" and v["source"] == "automatic"
    )
    automatic_sharpe = next(
        v for v in versions if v["objective"] == "sharpe" and v["source"] == "automatic"
    )

    def save_existing(v, label: str) -> None:
        snapshot = {
            "summary": {
                "as_of_date": "2026-09-03",
                "holding": [
                    {
                        "market": "SH",
                        "code": "600000",
                        "symbol": "SH600000",
                        "entry_date": "2026-09-02",
                        "entry_price": 12.0,
                        "close": 12.0,
                        "label": label,
                    }
                ],
                "signal_buy": False,
                "signal_sell": False,
                "risk_exits": [],
            },
            "checkpoint": {},
        }
        assert tracks.save_snapshot(v["version_id"], v["signature"], *encode_snapshot(snapshot))

    save_existing(automatic_annual, "stale automatic annual")
    save_existing(automatic_sharpe, "automatic sharpe")
    save_existing(manual_annual, "manual annual")

    def write(item):
        if item.get("error"):
            raise AssertionError(item["error"])
        return {
            "saved": tracks.save_snapshot(
                item["version_id"], item["signature"], item["snapshot_blob"], item["summary"]
            )
        }

    progress_events = []
    result = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        {
            "objective": "annual_return",
            "as_of_date": "2026-09-03",
            "version_ids": [manual_annual["version_id"]],
        },
        progress=lambda *args: progress_events.append(args),
        abort_check=lambda: False,
        writer=write,
    )
    by_objective = result["results_by_objective"]
    annual = by_objective["annual_return"]
    sharpe = by_objective["sharpe"]

    assert result["completed_symbols"] == 1
    assert result["failed_symbols"] == 0
    assert result["total_symbols"] == 1
    assert result["pool_total_symbols"] == 3
    assert progress_events[-1][0:2] == (1, 1)
    assert len(annual["states"]) == 1
    assert annual["states"][0]["tracking_version_id"] == manual_annual["version_id"]
    assert len(annual["model_portfolio"]["holdings"]) == 1
    assert annual["model_portfolio"]["holdings"][0]["code"] == "600000"
    assert len(sharpe["states"]) == 1
    assert sharpe["states"][0]["tracking_version_id"] == automatic_sharpe["version_id"]
    assert len(sharpe["model_portfolio"]["holdings"]) == 1
    assert sharpe["model_portfolio"]["holdings"][0]["label"] == "automatic sharpe"

    # 不传 version_ids 时，dual_objectives=False 只重放当前目标；另一目标走缓存摘要，
    # 既不会白跑一遍，也不会把它的信号面板清空。
    single = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        {
            "objective": "annual_return",
            "as_of_date": "2026-09-03",
            "dual_objectives": False,
        },
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write,
    )
    assert single["total_symbols"] == 2
    assert single["pool_total_symbols"] == 3
    assert len(single["results_by_objective"]["annual_return"]["states"]) == 1
    assert (
        single["results_by_objective"]["annual_return"]["states"][0]["tracking_version_id"]
        == manual_annual["version_id"]
    )
    assert len(single["results_by_objective"]["sharpe"]["states"]) == 1

    # 修正同一天的数据，逼出一次真正的回放；否则会被「行情没变就复用快照」短路，
    # 测不到 writer 拒绝时「不投影」的那条分支。
    corrected = bars(3)
    corrected.loc[2, ["close", "high", "low"]] = [16.0, 17.0, 13.0]
    store.replace_local_bars("SH", "600000", "stock", corrected)
    skipped = PoolTrackingRunner(store, EvaluationWorkerBudget(2)).run(
        {
            "objective": "annual_return",
            "as_of_date": "2026-09-03",
            "version_ids": [manual_annual["version_id"]],
        },
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=lambda item: {"saved": False},
    )
    assert skipped["completed_symbols"] == 0
    assert skipped["skipped_symbols"] == 1
    assert skipped["failed_symbols"] == 0
    assert skipped["total_symbols"] == 1
    assert skipped["pool_total_symbols"] == 3
    assert skipped["results_by_objective"]["annual_return"]["states"] == []
    assert len(skipped["results_by_objective"]["sharpe"]["states"]) == 1


def test_tracking_group_accounts_each_version_when_one_writer_call_fails(tmp_path, caplog):
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(3))
    pool = StrategyPoolStore(store)
    item = candidate()
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=item,
        sharpe_candidate=item,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    tracks = PoolTrackingStore(store)
    versions = tracks.current_versions()
    assert len(versions) == 2
    progress_events = []
    calls = []

    def writer(value):
        calls.append(value)
        if value.get("error"):
            raise OSError("failure-state acknowledgement unavailable")
        if len([entry for entry in calls if "snapshot_blob" in entry]) == 2:
            raise RuntimeError("second acknowledgement failed")
        return {"saved": True}

    budget = EvaluationWorkerBudget(1)
    result = PoolTrackingRunner(store, budget).run(
        {"version_ids": [version["version_id"] for version in versions]},
        progress=lambda *args: progress_events.append(args),
        abort_check=lambda: False,
        writer=writer,
    )

    assert result["total_symbols"] == 2
    assert result["pool_total_symbols"] == 2
    assert result["completed_symbols"] == 1
    assert result["failed_symbols"] == 1
    assert result["skipped_symbols"] == 0
    results = result["results_by_objective"]
    successful_objective = versions[0]["objective"]
    failed_objective = versions[1]["objective"]
    assert results[successful_objective]["holding_snapshot_complete"] is True
    assert results[successful_objective]["model_portfolio"]["failed_symbols"] == 0
    assert results[successful_objective]["model_portfolio"]["holdings"]
    assert results[failed_objective]["holding_snapshot_complete"] is False
    assert results[failed_objective]["model_portfolio"]["failed_symbols"] == 1
    assert progress_events[-1][0:2] == (2, 2)
    assert budget.available_workers == 1
    assert "无法记录策略追踪失败状态" in caplog.text


def test_selected_versions_only_project_their_own_rows(tmp_path):
    """单只信号任务只返回自己那一只；不能把其他标的的缓存摘要整块塞回来。"""

    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", bars(4))
    store.replace_local_bars("SZ", "000001", "stock", bars(4))
    pool = StrategyPoolStore(store)
    for market, code in (("SH", "600000"), ("SZ", "000001")):
        item = candidate()
        item["candidate_id"] = code
        pool.upsert_automatic(
            market=market,
            code=code,
            name=code,
            annual_candidate=item,
            sharpe_candidate=None,
            data_fingerprint="a",
            config_fingerprint="b",
            source_job_id="job",
        )
    tracks = PoolTrackingStore(store)

    def write(item):
        return {
            "saved": tracks.save_snapshot(
                item["version_id"], item["signature"], item["snapshot_blob"], item["summary"]
            )
        }

    runner = PoolTrackingRunner(store, EvaluationWorkerBudget(1))
    # 先跑一轮，让两只都留下缓存摘要；下一轮单只任务才有“别人的摘要”可带。
    runner.run({}, progress=lambda *args: None, abort_check=lambda: False, writer=write)
    selected = next(v for v in tracks.current_versions() if v["market"] == "SH")
    result = runner.run(
        {"objective": "annual_return", "version_ids": [selected["version_id"]]},
        progress=lambda *args: None,
        abort_check=lambda: False,
        writer=write,
    )

    board = result["results_by_objective"]["annual_return"]
    assert {row["symbol"] for row in board["states"]} == {"SH600000"}
    assert {row["symbol"] for row in board["buy_signals"]} <= {"SH600000"}
    assert {
        f"{row['market']}{row['code']}"
        for row in (board.get("model_portfolio") or {}).get("holdings") or []
    } <= {"SH600000"}


def test_tracking_empty_selection_does_not_lease_worker(tmp_path):
    from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
    from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

    store = MarketDataStore(tmp_path / "market-db")
    pool = StrategyPoolStore(store)
    item = candidate()
    pool.upsert_automatic(
        market="SH",
        code="600000",
        name="test",
        annual_candidate=item,
        sharpe_candidate=item,
        data_fingerprint="a",
        config_fingerprint="b",
        source_job_id="job",
    )
    budget = EvaluationWorkerBudget(1)
    progress_events = []

    result = PoolTrackingRunner(store, budget).run(
        {"version_ids": []},
        progress=lambda *args: progress_events.append(args),
        abort_check=lambda: False,
        writer=lambda _item: {"saved": True},
    )

    assert result["total_symbols"] == 0
    assert result["pool_total_symbols"] == 2
    assert result["completed_symbols"] == 0
    assert result["failed_symbols"] == 0
    assert budget.available_workers == 1
    assert progress_events[-1][0:2] == (0, 0)
