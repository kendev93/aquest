from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from aquest.market_data.benchmark import BENCHMARK_LABEL, BENCHMARK_SYMBOL
from aquest.market_data.store import MarketDataStore
from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
from aquest.strategy_pool import simulation_archive, simulation_ledger, simulations
from aquest.strategy_pool.simulations import PoolSimulations
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking_store import PoolTrackingStore, dumps
from aquest.web.app import create_app


def test_simulation_list_reads_benchmark_once_and_respects_each_account_window(
    tmp_path, monkeypatch
) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    store.replace_benchmark_bars(
        BENCHMARK_SYMBOL,
        [(date(2026, 11, 24), 4.0), (date(2026, 11, 25), 4.2), (date(2026, 11, 26), 4.4)],
    )

    def account(key, days):
        return (
            key,
            {"objective": "annual_return", "initial_cash": 100.0, "start_date": "2026-11-24"},
            {
                "paused": False,
                "warning": None,
                "cash": 100.0,
                "positions": {},
                "trades": [],
                "equity": [{"date": day, "value": 100.0} for day in days],
            },
        )

    accounts = [
        account("short", ["2026-11-25"]),
        account("long", ["2026-11-25", "2026-11-26"]),
        account("empty", []),
    ]
    monkeypatch.setattr(pool, "_read", lambda _key: accounts)
    read = store.read_benchmark_bars
    calls = []

    def benchmark(symbol, *, start_date, end_date):
        calls.append(end_date)
        return read(symbol, start_date=start_date, end_date=end_date)

    monkeypatch.setattr(store, "read_benchmark_bars", benchmark)
    short, long, empty = pool.read()
    assert calls == [date(2026, 11, 26)]
    assert short["benchmark_return"] == pytest.approx(0.05)
    assert long["benchmark_return"] == pytest.approx(0.10)
    assert empty["benchmark_return"] is None


def _signal(code: str, score: float) -> dict:
    return {
        "market": "SH",
        "code": code,
        "name": code,
        "tracking_version_id": code,
        "postLaunchReturn": score,
        "annual_return": score,
        "days": 20,
    }


def _publish(jobs: PostgresStrategyJobStore, day: str, buys: list[dict]) -> None:
    job = f"signal-{day}"
    jobs.create(
        job,
        operation="market_strategy_pool_tracking",
        payload={"mode": "signals", "as_of_date": day},
        description="扫描",
    )
    jobs.write_result(
        job,
        {
            "simulation_rank_version": 2,
            "results_by_objective": {
                "annual_return": {"buy_signals": buys, "sell_signals": []},
            },
        },
    )


def test_simulation_replays_signal_only_rank_and_replaces_only_after_filled_sale(
    tmp_path, monkeypatch
):
    store = MarketDataStore(tmp_path / "market-db")
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 26, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    jobs = PostgresStrategyJobStore(store)
    days = ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26"]
    # 执行窗口（信号日次一交易日 09:15）依赖交易日历；没有日历时无法判定，不拦截。
    store.save_market_trading_calendar(
        [date.fromisoformat(day) for day in days],
        source="eastmoney_sse_composite",
        coverage_start=date.fromisoformat(days[0]),
        coverage_end=date.fromisoformat(days[-1]),
    )
    codes = [f"60000{i}" for i in range(8)]
    for code in codes:
        frame = pd.DataFrame(
            {
                "date": pd.to_datetime(days),
                "open": [10.0] * 4,
                "high": [10.0] * 4,
                "low": [
                    10.0,
                    10.0,
                    7.0 if code == codes[0] else 10.0,
                    7.0 if code == codes[7] else 10.0,
                ],
                "close": [10.0] * 4,
                "volume": [1000.0] * 4,
                "amount": [10000.0] * 4,
                "bar_status": ["completed"] * 4,
            }
        )
        store.replace_local_bars("SH", code, "stock", frame)
        with store.state_write_transaction() as con:
            con.execute(
                """INSERT INTO pool_tracking_versions
                (version_id, market, code, objective, source, signature, candidate_json,
                 created_at, is_current, updated_at) VALUES (?, 'SH', ?, 'annual_return',
                 'automatic', 'sig', ?, ?, TRUE, ?)""",
                [
                    code,
                    code,
                    dumps(
                        {
                            "config": {"stop_loss_pct": 0.2},
                            "buy_rule": {
                                "conditions": [
                                    {
                                        "left_value": "price.close",
                                        "operator": "gt",
                                        "right_constant": 0,
                                    }
                                ]
                            },
                            "sell_rule": {
                                "conditions": [
                                    {
                                        "left_value": "price.close",
                                        "operator": "lt",
                                        "right_constant": 0,
                                    }
                                ]
                            },
                        }
                    ),
                    days[0],
                    days[0],
                ],
            )
    for i, day in enumerate(days[:-1]):
        monkeypatch.setattr(
            simulation_archive,
            "shanghai_now",
            lambda day=day: datetime.fromisoformat(f"{day}T16:00:00").replace(
                tzinfo=ZoneInfo("Asia/Shanghai")
            ),
        )
        order = codes[:5] if i == 0 else [codes[7], codes[1], codes[6]]
        _publish(jobs, day, [_signal(code, 1 - rank * 0.01) for rank, code in enumerate(order)])

    key = pool.create(
        {
            "name": "收益盘",
            "objective": "annual_return",
            "ranking": "annual_return",
            "direction": "desc",
            "initial_cash": 100_000.0,
            "min_days": 0,
            "start_date": days[0],
        }
    )
    store.replace_benchmark_bars(
        BENCHMARK_SYMBOL,
        [(date(2026, 11, 24), 4.0), (date(2026, 11, 26), 4.2)],
    )
    # 新建后立即回放：不等下一轮 60 秒调度就该有首日持仓与净值。
    created = pool.read(key)[0]
    assert created["holding_count"] == 5
    assert [point["date"] for point in created["equity"]] == days[1:4]

    # 未起步（cursor 为空）的盘也要能给出首日操作预览。
    preview_config = {
        "name": "预览",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 5,
    }
    fresh_state = {
        "cash": 100_000.0,
        "positions": {},
        "pending": {},
        "cooldown": {},
        "trades": [],
        "equity": [],
        "started": False,
        "paused": False,
        "cursor": None,
        "minimum_signal_date": days[0],
        "warning": None,
    }
    initial_preview = pool._next_actions(preview_config, fresh_state)
    assert initial_preview is not None
    assert initial_preview["signal_date"] == days[0]
    assert sum(1 for action in initial_preview["actions"] if action["direction"] == "BUY") == 5
    pool.advance()
    result = pool.read(key)[0]
    assert result["holding_count"] == 5
    assert result["benchmark"] == {
        "label": BENCHMARK_LABEL,
        "dates": ["2026-11-24", "2026-11-26"],
        "totals": [4.0, 4.2],
    }
    assert result["holdings_benchmark"] is None
    assert result["benchmark_return"] == pytest.approx(4.2 / 4.0 - 1)
    assert result["holdings_return"] is None
    assert result["day_return"] == pytest.approx(
        result["equity"][-1]["value"] / result["equity"][-2]["value"] - 1
    )
    metrics = result["metrics"]
    assert metrics["risk"]["sample_days"] == 3
    assert metrics["trading"]["closed"] == 1
    assert {row["key"] for row in metrics["ranges"]} == {
        "1m",
        "3m",
        "6m",
        "1y",
        "ytd",
        "all",
    }
    assert {row["key"] for row in metrics["stages"]} == {"5d", "20d", "60d"}
    assert result["next_actions"] is None
    assert result["trades_total"] == 7
    assert result["trades"][0]["symbol"] == "SH600007"
    assert result["trades"][0]["rank"] == 1
    assert result["trades"][0]["signal_date"] == days[2]
    assert result["trades"][0]["date"] == days[3]
    assert result["trades"][1]["reason"] == "止损"
    assert result["trades"][1]["symbol"] == "SH600000"
    # 成交记录带中文名：买入取信号行，卖出取持仓，前端表格直接展示在代码后面。
    assert result["trades"][0]["name"] == "600007"
    assert result["trades"][1]["name"] == "600000"
    assert result["warning"] is None
    pool.advance()
    assert pool.read(key)[0] == result

    smaller = pool.create(
        {
            "name": "三只持仓",
            "objective": "annual_return",
            "ranking": "annual_return",
            "direction": "desc",
            "initial_cash": 100_000.0,
            "min_days": 0,
            "start_date": days[0],
            "max_positions": 3,
        }
    )
    pool.advance()
    smaller_result = pool.read(smaller)[0]
    assert smaller_result["holding_count"] == smaller_result["max_positions"] == 3
    assert smaller_result["trades_total"] == 5
    assert result["max_positions"] == 5

    # 事后回放生成的归档带 replayed 标记：即使写入时间晚于次日开盘也照常推进。
    with store.state_write_transaction() as con:
        row = con.execute(
            "SELECT entries_json FROM pool_simulation_signals"
            " WHERE trade_date = '2026-11-25' AND objective = 'annual_return'"
        ).fetchone()
        entries = json.loads(row[0])
        entries["replayed"] = True
        con.execute(
            "UPDATE pool_simulation_signals SET entries_json = ?, archived_at = ?"
            " WHERE trade_date = '2026-11-25' AND objective = 'annual_return'",
            [dumps(entries), datetime(2026, 11, 30, 12)],
        )
    replay_config = {
        "name": "回放盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[2],
        "max_positions": 5,
    }
    replayed_key = pool.create(replay_config)
    pool.advance()
    replayed_result = pool.read(replayed_key)[0]
    assert replayed_result["holding_count"] > 0
    assert replayed_result["warning"] is None

    # 普通迟归档（版本在窗口前就已存在）：补历史信号照常推进，不按归档时间拦截。
    with store.state_write_transaction() as con:
        entries.pop("replayed")
        con.execute(
            "UPDATE pool_simulation_signals SET entries_json = ?"
            " WHERE trade_date = '2026-11-25' AND objective = 'annual_return'",
            [dumps(entries)],
        )
    with pool.lock:
        late_key = pool.create({**replay_config, "name": "迟归档盘"})
    _, _, legacy_state = pool._read(late_key)[0]
    legacy_state["cursor"] = days[2]
    legacy_state["warning"] = "旧规则已跳过"
    pool._save(late_key, legacy_state)
    pool.advance()
    late_result = pool.read(late_key)[0]
    assert late_result["holding_count"] == replayed_result["holding_count"]
    assert late_result["warning"] is None
    pool.advance()
    assert pool.read(late_key)[0]["trades_total"] == late_result["trades_total"]

    # 信号归档与账本保持可读。
    assert pool.read(key)[0] == result

    # 下一份还没消化的归档给出下一交易日操作预览；没有离场也没有空位时操作列表为空。
    monkeypatch.setattr(
        simulation_archive,
        "shanghai_now",
        lambda: datetime.fromisoformat(f"{days[3]}T16:00:00").replace(
            tzinfo=ZoneInfo("Asia/Shanghai")
        ),
    )
    _publish(jobs, days[3], [_signal(codes[3], 0.5)])
    preview = pool.read(key)[0]["next_actions"]
    assert preview is not None
    assert preview["signal_date"] == days[3]
    assert preview["actions"] == []

    # 回放盘在 26 号开盘买入、26 号当天最低 7 元已跌破 20% 止损：引擎当天不做
    # 风控判定，预览不能报出这条卖出（否则榜单上没有的卖出席位会在账上出现）。
    replay_preview = pool.read(replayed_key)[0]["next_actions"]
    assert replay_preview is not None
    assert replay_preview["signal_date"] == days[3]
    assert all(
        not (action["direction"] == "SELL" and action["symbol"] == codes[7])
        for action in replay_preview["actions"]
    )


def test_simulation_http_rejects_start_without_archived_signal(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    app = create_app(market_data_store=store, auto_sync_enabled=False)
    with TestClient(app) as client:
        url = "/api/v1/strategy-pool/simulations"
        assert client.get(url).json() == {"data": []}
        assert client.get(f"{url}/signal-days").json() == {"data": []}
        assert client.get(f"{url}/missing").status_code == 404
        response = client.post(
            url,
            json={
                "name": "年化盘",
                "objective": "annual_return",
                "ranking": "postLaunchReturn",
                "start_date": str(date(2026, 11, 23)),
            },
        )
        assert response.status_code == 422


def test_simulation_http_delete_removes_account(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    app = create_app(market_data_store=store, auto_sync_enabled=False)
    with TestClient(app) as client:
        url = "/api/v1/strategy-pool/simulations"
        config = {
            "name": "待删盘",
            "objective": "annual_return",
            "ranking": "default",
            "direction": "desc",
            "min_days": 0,
            "start_date": "2026-11-26",
            "max_positions": 5,
            "initial_cash": 100_000.0,
        }
        state = {
            "cash": 100_000.0,
            "positions": {},
            "pending": {},
            "cooldown": {},
            "trades": [],
            "equity": [],
            "started": False,
            "paused": True,
            "cursor": None,
            "minimum_signal_date": "2026-11-26",
            "warning": None,
        }
        with store.state_write_transaction() as con:
            con.execute(
                "INSERT INTO pool_simulations VALUES ('sim-delete', ?, ?)",
                [dumps(config), dumps(state)],
            )
        assert client.get(f"{url}/sim-delete").json()["data"]["all_trades"] == []
        renamed = client.patch(f"{url}/sim-delete", json={"name": "改名后的盘"})
        assert renamed.status_code == 200
        assert renamed.json() == {
            "data": {"id": "sim-delete", "name": "改名后的盘", "paused": None}
        }
        assert client.get(f"{url}/sim-delete").json()["data"]["name"] == "改名后的盘"
        assert client.patch(f"{url}/sim-delete", json={"paused": True}).status_code == 200
        assert client.get(f"{url}/sim-delete").json()["data"]["paused"] is True
        assert client.patch(f"{url}/sim-delete", json={}).status_code == 422
        assert client.patch(f"{url}/missing", json={"name": "x"}).status_code == 404
        assert client.delete(f"{url}/missing").status_code == 404
        response = client.delete(f"{url}/sim-delete")
        assert response.status_code == 200
        assert response.json() == {"data": {"id": "sim-delete"}}
        assert client.get(f"{url}/sim-delete").status_code == 404
        assert client.get(url).json() == {"data": []}


def test_legacy_trade_rows_are_backfilled_with_instrument_names(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    pool.initialize()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-11-26"]),
                "open": [10.0],
                "high": [10.0],
                "low": [10.0],
                "close": [10.0],
                "volume": [1000.0],
                "amount": [10000.0],
                "bar_status": ["completed"],
            }
        ),
        name="浦发银行",
    )
    config = {
        "name": "旧账本",
        "objective": "annual_return",
        "ranking": "default",
        "direction": "desc",
        "min_days": 0,
        "start_date": "2026-11-26",
        "max_positions": 5,
        "initial_cash": 100_000.0,
    }
    state = {
        "cash": 90_000.0,
        "positions": {},
        "pending": {},
        "cooldown": {},
        "trades": [
            {
                "symbol": "SH600000",
                "date": "2026-11-26",
                "signal_date": "2026-11-25",
                "direction": "BUY",
                "price": 10.0,
                "size": 1000,
                "reason": "成立建仓",
            },
            {
                "symbol": "SH600001",
                "date": "2026-11-26",
                "signal_date": "2026-11-25",
                "direction": "BUY",
                "price": 10.0,
                "size": 1000,
                "reason": "成立建仓",
            },
        ],
        "equity": [],
        "started": True,
        "paused": True,
        "cursor": None,
        "minimum_signal_date": "2026-11-26",
        "warning": None,
    }
    with store.state_write_transaction() as con:
        con.execute(
            "INSERT INTO pool_simulations VALUES ('sim-legacy', ?, ?)",
            [dumps(config), dumps(state)],
        )

    detail = pool.read("sim-legacy")[0]

    # 旧成交只存了代码：读取时按 instruments 里的简称回填；库里查不到的仍是 None，
    # 不能拿代码冒充名字。
    assert [trade["name"] for trade in detail["all_trades"]] == ["浦发银行", None]
    # 列表接口不返回成交，也不该为它多查一次名字。
    assert "trades" not in pool.read()[0]


def test_rebalance_trims_overweight_and_tops_up_underweight():
    from aquest.portfolio_backtest.models import PortfolioBacktestConfig
    from aquest.strategy_pool.simulations import execute_orders, rebalance_targets

    config = PortfolioBacktestConfig(
        vipdoc_path="",
        universe="codes",
        codes=("SH:600000", "SH:600001"),
        selected_signals=("technical.macd",),
        combine_mode="all",
        minimum_matches=None,
        ranking_value="price.close",
        stop_loss_pct=0.2,
    )
    state = {
        "cash": 10_000.0,
        "started": True,
        "cooldown": {},
        "trades": [],
        "pending": {},
        "positions": {
            "SH600000": {
                "market": "SH",
                "code": "600000",
                "name": "浦发银行",
                "size": 4000,
                "cost": 40_000.0,
                "mark": 15.0,
                "entry_price": 10.0,
                "highest_price": 15.0,
                "tracking_version_id": "A",
            },
            "SH600001": {
                "market": "SH",
                "code": "600001",
                "name": "邯郸钢铁",
                "size": 1000,
                "cost": 10_000.0,
                "mark": 10.0,
                "entry_price": 10.0,
                "highest_price": 10.0,
                "tracking_version_id": "B",
            },
        },
    }
    # 50% 目标：A 占 75%、B 占 12.5%，两条都越过 ±5 个百分点的带子。
    targets = rebalance_targets(state, 2, 0.05)
    assert targets == {"SH600000": 40_000.0, "SH600001": 40_000.0}

    execute_orders(
        state,
        [],
        "2026-11-25",
        "2026-11-26",
        lambda symbol: (10.0, 10.0) if symbol == "SH600001" else (15.0, 15.0),
        lambda _: config,
        slots=2,
        rebalance=targets,
    )

    assert [trade["reason"] for trade in state["trades"]] == ["再平衡减仓", "再平衡补仓"]
    assert [trade["name"] for trade in state["trades"]] == ["浦发银行", "邯郸钢铁"]
    assert state["trades"][0]["symbol"] == "SH600000"
    assert state["trades"][0]["size"] == 1300
    assert state["positions"]["SH600000"]["size"] == 2700
    assert state["positions"]["SH600001"]["size"] == 3900
    assert state["cash"] >= 0


def test_rebalance_targets_skip_positions_queued_to_exit():
    from aquest.strategy_pool.simulations import rebalance_targets

    state = {
        "cash": 0.0,
        "pending": {},
        "positions": {
            "SH600000": {"size": 4000, "mark": 10.0},
            "SH600001": {"size": 6000, "mark": 10.0},
        },
    }
    # 40% / 60%：两只都越过 50% ± 5 个百分点的带子。
    assert set(rebalance_targets(state, 2, 0.05)) == {"SH600000", "SH600001"}
    # 已经排队等卖出的仓位不参与再平衡，剩下的 B 仍按 60% 报超配。
    state["pending"]["SH600000"] = {"signal_date": "2026-11-25", "reason": "卖出条件"}
    assert rebalance_targets(state, 2, 0.05) == {"SH600001": 50_000.0}


def test_signal_gap_lists_unarchived_sessions_and_accepts_replay_date(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26"]
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(days),
                "open": [10.0] * 5,
                "high": [10.0] * 5,
                "low": [10.0] * 5,
                "close": [10.0] * 5,
                "volume": [1000.0] * 5,
                "amount": [10000.0] * 5,
                "bar_status": ["completed"] * 5,
            }
        ),
    )
    with store.state_write_transaction() as con:
        for day in ("2026-11-20", "2026-11-23"):
            for objective in ("annual_return", "sharpe"):
                con.execute(
                    "INSERT INTO pool_simulation_signals VALUES (?, ?, ?, ?, ?)",
                    [
                        date.fromisoformat(day),
                        objective,
                        f"job-{day}-{objective}",
                        dumps({"buys": [], "exits": [], "rank_version": 2}),
                        datetime.fromisoformat(f"{day}T16:00:00"),
                    ],
                )
    app = create_app(market_data_store=store, auto_sync_enabled=False)
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    pool_store.record_symbol_error("SH", "600000", "测试占位", source_job_id="test")
    with TestClient(app) as client:
        gap = client.get("/api/v1/strategy-pool/signals/gap").json()["data"]
        assert gap["days"] == ["2026-11-24", "2026-11-25"]
        assert gap["latest"] == "2026-11-26"
        assert gap["covered_through"] == "2026-11-23"
        with store.state_write_transaction() as connection:
            connection.execute(
                "INSERT INTO pool_simulation_signals VALUES (?, ?, ?, ?, ?)",
                [
                    date(2026, 11, 24),
                    "annual_return",
                    "annual-only",
                    "{}",
                    datetime(2026, 11, 24, 16),
                ],
            )
        gap_url = "/api/v1/strategy-pool/signals/gap"
        assert client.get(gap_url, params={"objective": "annual_return"}).json()["data"][
            "days"
        ] == ["2026-11-25"]
        assert client.get(gap_url, params={"objective": "sharpe"}).json()["data"]["days"] == [
            "2026-11-24",
            "2026-11-25",
        ]

        response = client.post(
            "/api/v1/strategy-pool/jobs",
            json={"mode": "signals", "objective": "annual_return", "as_of_date": "2026-11-25"},
        )
        assert response.status_code == 202, response.json()
        job_id = response.json()["data"]["job_id"]
        with store.state_read_session() as con:
            row = con.execute(
                "SELECT request_json FROM strategy_jobs WHERE job_id = ?", [job_id]
            ).fetchone()
        payload = json.loads(row[0])["payload"]
        assert payload["as_of_date"] == "2026-11-25"
        assert payload["replayed"] is True

        assert (
            client.post(
                "/api/v1/strategy-pool/jobs",
                json={"mode": "signals", "objective": "annual_return", "as_of_date": "2026-11-27"},
            ).status_code
            == 422
        )


def test_archive_records_replayed_flag(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    with store.state_write_transaction() as con:
        simulation_archive.archive_simulation_signals(
            con,
            "job-replay",
            {"payload": {"mode": "signals", "as_of_date": "2026-11-25", "replayed": True}},
            {
                "simulation_rank_version": 2,
                "results_by_objective": {
                    "annual_return": {
                        "buy_signals": [_signal("600000", 0.5)],
                        "sell_signals": [],
                    },
                },
            },
        )
        row = con.execute("SELECT entries_json FROM pool_simulation_signals").fetchone()
    assert json.loads(row[0])["replayed"] is True


def test_archive_single_objective_scan_keeps_the_other_board(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")

    def board(code_annual: str, code_sharpe: str) -> dict:
        return {
            "simulation_rank_version": 2,
            "results_by_objective": {
                "annual_return": {"buy_signals": [_signal(code_annual, 0.5)], "sell_signals": []},
                "sharpe": {"buy_signals": [_signal(code_sharpe, 0.6)], "sell_signals": []},
            },
        }

    with store.state_write_transaction() as con:
        simulation_archive.archive_simulation_signals(
            con,
            "full",
            {"payload": {"mode": "signals", "as_of_date": "2026-11-25"}},
            board("600000", "600001"),
        )
        simulation_archive.archive_simulation_signals(
            con,
            "single",
            {
                "payload": {
                    "mode": "signals",
                    "objective": "annual_return",
                    "dual_objectives": False,
                    "as_of_date": "2026-11-26",
                }
            },
            board("600002", "600003"),
        )
        rows = con.execute(
            "SELECT objective, CAST(trade_date AS VARCHAR) FROM pool_simulation_signals"
            " ORDER BY 1, 2"
        ).fetchall()
    # 单目标刷新只写年化；夏普仍停在 11-25，不能被 11-26 的缓存摘要覆盖。
    assert [tuple(row) for row in rows] == [
        ("annual_return", "2026-11-25"),
        ("annual_return", "2026-11-26"),
        ("sharpe", "2026-11-25"),
    ]


def test_archive_stores_holding_snapshot_only_when_complete(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")

    def board(complete: bool) -> dict:
        return {
            "simulation_rank_version": 2,
            "results_by_objective": {
                "annual_return": {
                    "holding_snapshot_complete": complete,
                    "buy_signals": (
                        [_signal("600001", 0.6), _signal("600000", 0.5)] if complete else []
                    ),
                    "sell_signals": [],
                    "model_portfolio": {
                        "available": True,
                        "holdings": [{"market": "SH", "code": "600000", "name": "测试"}],
                    },
                },
            },
        }

    with store.state_write_transaction() as con:
        simulation_archive.archive_simulation_signals(
            con,
            "job-complete",
            {"payload": {"mode": "signals", "as_of_date": "2026-11-25"}},
            board(True),
        )
        simulation_archive.archive_simulation_signals(
            con,
            "job-incomplete",
            {"payload": {"mode": "signals", "as_of_date": "2026-11-26"}},
            board(False),
        )
        rows = dict(
            con.execute("SELECT trade_date, entries_json FROM pool_simulation_signals").fetchall()
        )
    entries = json.loads(rows[date(2026, 11, 25)])
    assert entries["holdings"] == [{"market": "SH", "code": "600000"}]
    # 买入行带显式持仓标记：池内已持仓的是延续信号，模拟盘补位会跳过。
    assert {item["code"]: item["held"] for item in entries["buys"]} == {
        "600001": False,
        "600000": True,
    }
    # 快照不完整（单只补跑、逐股回放失败）时不写：宁可不判离场，不能误清仓。
    assert "holdings" not in json.loads(rows[date(2026, 11, 26)])


def test_enrich_archive_holdings_backfills_recent_snapshots(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    jobs = PostgresStrategyJobStore(store)
    jobs.initialize()
    for day, complete in (("2026-11-25", True), ("2026-11-26", False)):
        jobs.create(
            f"job-{day}",
            operation="market_strategy_pool_tracking",
            payload={"mode": "signals", "as_of_date": day},
            description="扫描",
        )
        jobs.write_result(
            f"job-{day}",
            {
                "holding_snapshot_complete": complete,
                "results_by_objective": {
                    "annual_return": {
                        "holding_snapshot_complete": complete,
                        "buy_signals": [],
                        "sell_signals": [],
                        "model_portfolio": {
                            "available": True,
                            "holdings": [{"market": "SH", "code": "600000"}],
                        },
                    },
                },
            },
        )
    with store.state_write_transaction() as con:
        for day in ("2026-11-25", "2026-11-26"):
            con.execute(
                "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
                [
                    date.fromisoformat(day),
                    f"job-{day}",
                    dumps({"buys": [], "exits": [], "rank_version": 2}),
                    datetime.fromisoformat(f"{day}T16:00:00"),
                ],
            )
        simulation_archive.enrich_archive_holdings(con)
        rows = dict(
            con.execute("SELECT trade_date, entries_json FROM pool_simulation_signals").fetchall()
        )
    assert json.loads(rows[date(2026, 11, 25)])["holdings"] == [{"market": "SH", "code": "600000"}]
    assert "holdings" not in json.loads(rows[date(2026, 11, 26)])


def test_simulation_exits_a_position_the_pool_snapshot_no_longer_holds(tmp_path, monkeypatch):
    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24", "2026-11-25"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(days),
                "open": [10.0, 10.5, 11.0],
                "high": [10.0, 10.5, 11.0],
                "low": [10.0, 10.5, 11.0],
                "close": [10.0, 10.5, 11.0],
                "volume": [1000.0] * 3,
                "amount": [10000.0] * 3,
                "bar_status": ["completed"] * 3,
            }
        ),
    )
    with store.state_write_transaction() as con:
        con.execute(
            """INSERT INTO pool_tracking_versions
            (version_id, market, code, objective, source, signature, candidate_json,
             created_at, is_current, updated_at) VALUES ('600000', 'SH', '600000',
             'annual_return', 'automatic', 'sig', ?, ?, TRUE, ?)""",
            [
                dumps(
                    {
                        "config": {"stop_loss_pct": 0.5},
                        "buy_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "gt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                        "sell_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "lt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                    }
                ),
                days[0],
                days[0],
            ],
        )
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
        # 11-24 收盘快照里已经没有这只票：模拟盘要按池内名单离场，而不是一直拿着。
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 24),
                "job-1124",
                dumps({"buys": [], "exits": [], "rank_version": 2, "holdings": []}),
                datetime(2026, 11, 24, 16),
            ],
        )
    config = {
        "name": "换策盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 5,
    }
    key = pool.create(config)
    account = pool.read(key)[0]
    assert account["holding_count"] == 1

    preview = account["next_actions"]
    assert preview is not None
    assert preview["signal_date"] == days[1]
    assert [action["reason"] for action in preview["actions"] if action["direction"] == "SELL"] == [
        "策略已更换"
    ]

    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool.advance()
    result = pool.read(key)[0]
    assert result["holding_count"] == 0
    sell = next(trade for trade in result["trades"] if trade["direction"] == "SELL")
    assert sell["reason"] == "策略已更换"
    assert sell["signal_date"] == days[1]
    assert sell["date"] == days[2]
    assert sell["price"] == pytest.approx(11.0)

    # 旧归档没有持仓快照时维持原逻辑：继续按建仓时的策略版本判定离场。
    with store.state_write_transaction() as con:
        con.execute(
            "UPDATE pool_simulation_signals SET entries_json = ? "
            "WHERE trade_date = ? AND objective = 'annual_return'",
            [dumps({"buys": [], "exits": [], "rank_version": 2}), date(2026, 11, 24)],
        )
    plain = pool.create({**config, "name": "无快照盘"})
    assert pool.read(plain)[0]["holding_count"] == 1


def test_snapshot_gap_with_the_same_version_does_not_replace_the_strategy(
    tmp_path, monkeypatch
) -> None:
    """池内账户到期卖出后重新触发买入，快照会短暂为空；版本没变不算换策。"""

    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24", "2026-11-25"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(days),
                "open": [10.0, 10.5, 11.0],
                "high": [10.0, 10.5, 11.0],
                "low": [10.0, 10.5, 11.0],
                "close": [10.0, 10.5, 11.0],
                "volume": [1000.0] * 3,
                "amount": [10000.0] * 3,
                "bar_status": ["completed"] * 3,
            }
        ),
    )
    with store.state_write_transaction() as con:
        con.execute(
            """INSERT INTO pool_tracking_versions
            (version_id, market, code, objective, source, signature, candidate_json,
             created_at, is_current, updated_at) VALUES ('600000', 'SH', '600000',
             'annual_return', 'automatic', 'sig', ?, ?, TRUE, ?)""",
            [
                dumps(
                    {
                        "config": {"stop_loss_pct": 0.5},
                        "buy_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "gt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                        "sell_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "lt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                    }
                ),
                days[0],
                days[0],
            ],
        )
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
        # 11-24 池内账户已清仓、又触发买入待成交：快照为空，但版本仍是建仓时那个。
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 24),
                "job-1124",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [],
                    }
                ),
                datetime(2026, 11, 24, 16),
            ],
        )
    config = {
        "name": "版本未变盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 5,
    }
    key = pool.create(config)
    account = pool.read(key)[0]
    assert account["holding_count"] == 1
    preview = account["next_actions"]
    assert preview is not None
    assert [action for action in preview["actions"] if action["direction"] == "SELL"] == []

    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool.advance()
    assert pool.read(key)[0]["holding_count"] == 1

    # 版本真的变了（或归档完全不再提这只票），才按「策略已更换」离场。
    assert simulations._strategy_replaced(
        "SH600000", {"tracking_version_id": "600000"}, set(), {}, set()
    )
    assert simulations._strategy_replaced(
        "SH600000",
        {"tracking_version_id": "600000"},
        set(),
        {"SH600000": "replacement"},
        set(),
    )
    assert not simulations._strategy_replaced(
        "SH600000",
        {"tracking_version_id": "600000"},
        set(),
        {"SH600000": "600000"},
        set(),
    )
    # 新版本在执行时点之后才创建：先不换策，下个交易日才生效。
    assert not simulations._strategy_replaced(
        "SH600000",
        {"tracking_version_id": "600000"},
        set(),
        {"SH600000": "replacement"},
        {"replacement"},
    )


def test_archived_exit_sells_even_when_the_local_rules_do_not_fire(tmp_path, monkeypatch):
    """策略池账户判定持有到期时，模拟盘按归档信号卖出，而不是用自己的持仓起点重算。"""

    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24", "2026-11-25"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(days),
                "open": [10.0, 10.5, 11.0],
                "high": [10.0, 10.5, 11.0],
                "low": [10.0, 10.5, 11.0],
                "close": [10.0, 10.5, 11.0],
                "volume": [1000.0] * 3,
                "amount": [10000.0] * 3,
                "bar_status": ["completed"] * 3,
            }
        ),
    )
    with store.state_write_transaction() as con:
        con.execute(
            """INSERT INTO pool_tracking_versions
            (version_id, market, code, objective, source, signature, candidate_json,
             created_at, is_current, updated_at) VALUES ('600000', 'SH', '600000',
             'annual_return', 'automatic', 'sig', ?, ?, TRUE, ?)""",
            [
                dumps(
                    {
                        "config": {},
                        "buy_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "gt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                        "sell_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "lt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                    }
                ),
                days[0],
                days[0],
            ],
        )
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
        # 11-24 池内账户判定持有到期；模拟盘自己的持仓起点更晚，本地重算不会卖。
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 24),
                "job-1124",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [{"market": "SH", "code": "600000", "reason": "持有到期"}],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 24, 16),
            ],
        )
    config = {
        "name": "归档卖出盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 5,
    }
    key = pool.create(config)
    assert pool.read(key)[0]["holding_count"] == 1

    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool.advance()
    result = pool.read(key)[0]
    assert result["holding_count"] == 0
    sell = next(trade for trade in result["trades"] if trade["direction"] == "SELL")
    assert sell["reason"] == "持有到期"
    assert sell["signal_date"] == days[1]
    assert sell["date"] == days[2]


def test_rebuild_replays_from_the_original_start_date(tmp_path, monkeypatch):
    """重建删掉旧账本，用原配置从起始日按当前口径重新回放。"""

    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(days),
                "open": [10.0, 10.5],
                "high": [10.0, 10.5],
                "low": [10.0, 10.5],
                "close": [10.0, 10.5],
                "volume": [1000.0, 1000.0],
                "amount": [10000.0, 10000.0],
                "bar_status": ["completed", "completed"],
            }
        ),
    )
    with store.state_write_transaction() as con:
        con.execute(
            """INSERT INTO pool_tracking_versions
            (version_id, market, code, objective, source, signature, candidate_json,
             created_at, is_current, updated_at) VALUES ('600000', 'SH', '600000',
             'annual_return', 'automatic', 'sig', ?, ?, TRUE, ?)""",
            [
                dumps(
                    {
                        "config": {},
                        "buy_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "gt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                        "sell_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "lt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                    }
                ),
                days[0],
                days[0],
            ],
        )
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
    config = {
        "name": "重建盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 5,
    }
    old_key = pool.create(config)
    assert pool.read(old_key)[0]["holding_count"] == 1

    new_key = pool.rebuild(old_key)

    assert new_key != old_key
    assert pool.read(old_key) == []
    rebuilt = pool.read(new_key)[0]
    assert rebuilt["name"] == config["name"]
    assert rebuilt["start_date"] == config["start_date"]
    assert rebuilt["holding_count"] == 1
    assert rebuilt["trades_total"] == 1


def test_buys_from_a_version_created_after_the_open_wait_for_the_next_day(tmp_path, monkeypatch):
    """执行日 09:15 之后才创建的策略版本，其买入信号不能当天开盘成交。"""

    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    for code in ("600000", "600001"):
        store.replace_local_bars(
            "SH",
            code,
            "stock",
            pd.DataFrame(
                {
                    "date": pd.to_datetime(days),
                    "open": [10.0, 10.5],
                    "high": [10.0, 10.5],
                    "low": [10.0, 10.5],
                    "close": [10.0, 10.5],
                    "volume": [1000.0, 1000.0],
                    "amount": [10000.0, 10000.0],
                    "bar_status": ["completed", "completed"],
                }
            ),
        )
    candidate = dumps(
        {
            "config": {},
            "buy_rule": {
                "conditions": [{"left_value": "price.close", "operator": "gt", "right_constant": 0}]
            },
            "sell_rule": {
                "conditions": [{"left_value": "price.close", "operator": "lt", "right_constant": 0}]
            },
        }
    )
    with store.state_write_transaction() as con:
        for version_id, code, created_at in (
            ("old-version", "600000", "2026-11-23T16:00:00"),
            ("new-version", "600001", "2026-11-24T10:00:00"),
        ):
            con.execute(
                """INSERT INTO pool_tracking_versions
                (version_id, market, code, objective, source, signature, candidate_json,
                 created_at, is_current, updated_at) VALUES (?, 'SH', ?, 'annual_return',
                 'automatic', 'sig', ?, ?, TRUE, ?)""",
                [version_id, code, candidate, created_at, created_at],
            )
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [
                            {
                                **_signal("600000", 0.6),
                                "tracking_version_id": "old-version",
                            },
                            {
                                **_signal("600001", 0.5),
                                "tracking_version_id": "new-version",
                            },
                        ],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
    key = pool.create(
        {
            "name": "版本生效盘",
            "objective": "annual_return",
            "ranking": "annual_return",
            "direction": "desc",
            "initial_cash": 100_000.0,
            "min_days": 0,
            "start_date": days[0],
            "max_positions": 5,
        }
    )

    result = pool.read(key)[0]
    # 老版本（11-23 创建）正常建仓；新版本 11-24 10:00 才创建，已过开盘窗口。
    assert result["holding_count"] == 1
    assert [position["code"] for position in result["positions"]] == ["600000"]
    assert result["trades_total"] == 1


def test_simulation_fills_slots_with_fresh_signals_not_pool_held_ones(tmp_path, monkeypatch):
    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    for code in ("600000", "600001"):
        store.replace_local_bars(
            "SH",
            code,
            "stock",
            pd.DataFrame(
                {
                    "date": pd.to_datetime(days),
                    "open": [10.0, 10.0],
                    "high": [10.0, 10.0],
                    "low": [10.0, 10.0],
                    "close": [10.0, 10.0],
                    "volume": [1000.0, 1000.0],
                    "amount": [10000.0, 10000.0],
                    "bar_status": ["completed", "completed"],
                }
            ),
        )
        with store.state_write_transaction() as con:
            con.execute(
                """INSERT INTO pool_tracking_versions
                (version_id, market, code, objective, source, signature, candidate_json,
                 created_at, is_current, updated_at) VALUES (?, 'SH', ?, 'annual_return',
                 'automatic', 'sig', ?, ?, TRUE, ?)""",
                [
                    code,
                    code,
                    dumps(
                        {
                            "config": {"stop_loss_pct": 0.5},
                            "buy_rule": {
                                "conditions": [
                                    {
                                        "left_value": "price.close",
                                        "operator": "gt",
                                        "right_constant": 0,
                                    }
                                ]
                            },
                            "sell_rule": {
                                "conditions": [
                                    {
                                        "left_value": "price.close",
                                        "operator": "lt",
                                        "right_constant": 0,
                                    }
                                ]
                            },
                        }
                    ),
                    days[0],
                    days[0],
                ],
            )
    with store.state_write_transaction() as con:
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [
                            {**_signal("600000", 0.9), "held": True},
                            {**_signal("600001", 0.5), "held": False},
                        ],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
    config = {
        "name": "新信号盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 1,
    }
    # 池内已持仓的 600000 是延续信号、得分还更高：预览和成交都只买新信号 600001。
    fresh_state = {
        "cash": 100_000.0,
        "positions": {},
        "pending": {},
        "cooldown": {},
        "trades": [],
        "equity": [],
        "started": False,
        "paused": False,
        "cursor": None,
        "minimum_signal_date": days[0],
        "warning": None,
    }
    preview = pool._next_actions(config, fresh_state)
    assert preview is not None
    assert [action["symbol"] for action in preview["actions"] if action["direction"] == "BUY"] == [
        "SH600001"
    ]

    key = pool.create(config)
    result = pool.read(key)[0]
    assert result["holding_count"] == 1
    assert result["positions"][0]["code"] == "600001"


def test_resuming_a_never_started_simulation_keeps_its_first_signal_day(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    pool.initialize()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-11-27"]),
                "open": [10.0],
                "high": [10.0],
                "low": [10.0],
                "close": [10.0],
                "volume": [1000.0],
                "amount": [10000.0],
                "bar_status": ["completed"],
            }
        ),
    )
    config = {
        "name": "暂停盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": "2026-11-26",
        "max_positions": 5,
    }
    state = {
        "cash": 100_000.0,
        "positions": {},
        "pending": {},
        "cooldown": {},
        "trades": [],
        "equity": [],
        "started": False,
        "paused": True,
        "cursor": None,
        "minimum_signal_date": "2026-11-26",
        "warning": None,
    }
    with store.state_write_transaction() as con:
        con.execute(
            "INSERT INTO pool_simulations VALUES ('paused', ?, ?)",
            [dumps(config), dumps(state)],
        )

    pool.set_paused("paused", False)

    assert pool._read("paused")[0][2]["minimum_signal_date"] == "2026-11-26"


def test_unfilled_exit_keeps_slot_and_same_day_exit_cannot_reenter():
    from aquest.portfolio_backtest.models import PortfolioBacktestConfig
    from aquest.strategy_pool.simulations import execute_orders

    config = PortfolioBacktestConfig(
        vipdoc_path="",
        universe="codes",
        codes=("SH:600000",),
        selected_signals=("technical.macd",),
        combine_mode="all",
        minimum_matches=None,
        ranking_value="price.close",
        stop_loss_pct=0.2,
    )
    old = _signal("600000", 0.9)
    next_stock = _signal("600001", 0.8)
    state = {
        "cash": 0.0,
        "started": True,
        "cooldown": {},
        "trades": [],
        "positions": {"SH600000": {**old, "size": 1000, "cost": 10000.0, "mark": 10.0}},
        "pending": {"SH600000": {"signal_date": "2026-11-23", "reason": "卖出条件"}},
    }
    execute_orders(
        state,
        [old, next_stock],
        "2026-11-23",
        "2026-11-24",
        lambda symbol: None if symbol == "SH600000" else (9.0, 9.0),
        lambda _: config,
    )
    assert list(state["positions"]) == ["SH600000"]
    assert state["trades"] == []
    execute_orders(
        state,
        [old, next_stock],
        "2026-11-24",
        "2026-11-25",
        lambda _: (9.0, 9.0),
        lambda _: config,
    )
    assert list(state["positions"]) == ["SH600001"]
    assert [trade["direction"] for trade in state["trades"]] == ["SELL", "BUY"]
    assert state["trades"][0]["signal_date"] == "2026-11-23"
    assert state["trades"][1]["rank"] == 2
    assert state["cash"] >= 0


def test_existing_signal_is_recovered_only_with_same_day_ranking(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    pool.initialize()
    PoolTrackingStore(store).bootstrap()
    jobs = PostgresStrategyJobStore(store)
    day = "2026-11-26"
    job = "existing-scan"
    jobs.create(
        job,
        operation="market_strategy_pool_tracking",
        payload={"mode": "signals", "as_of_date": day},
        description="旧信号",
    )
    jobs.write_result(
        job,
        {
            "results_by_objective": {
                "annual_return": {"buy_signals": [_signal("600000", 0.5)], "sell_signals": []},
            }
        },
    )
    original_time = datetime(2026, 11, 26, 16, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    with store.state_write_transaction() as con:
        row = con.execute("SELECT state_json FROM strategy_jobs WHERE job_id = ?", [job]).fetchone()
        assert row is not None
        state = json.loads(row[0])
        state["finished_at"] = original_time
        con.execute("UPDATE strategy_jobs SET state_json = ? WHERE job_id = ?", [dumps(state), job])
        con.execute(
            """INSERT INTO pool_tracking_versions
               (version_id, market, code, objective, source, signature, candidate_json,
                created_at, is_current, updated_at, summary_json) VALUES
               ('600000', 'SH', '600000', 'annual_return', 'automatic', 'sig', '{}',
                ?, TRUE, ?, ?)""",
            [day, day, dumps({"as_of_date": "2026-11-27", "full_period": {"annual_return": 0.2}})],
        )
    jobs.initialize()
    assert pool.signal_days("annual_return", "composite") == []
    with store.state_write_transaction() as con:
        con.execute(
            "UPDATE pool_tracking_versions SET summary_json = ?",
            [dumps({"as_of_date": day, "full_period": {"annual_return": 0.1}})],
        )
    jobs.initialize()
    assert pool.signal_days("annual_return", "annual_return") == [day]
    with store.state_read_session() as con:
        archive = con.execute("SELECT archived_at FROM pool_simulation_signals").fetchone()
    assert archive == (datetime(2026, 11, 26, 16),)


def test_legacy_signal_day_backfills_only_for_default_order(tmp_path):
    """旧版完整扫描没有排序字段时，仍可按当日原始顺序回放。"""

    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    jobs = PostgresStrategyJobStore(store)
    day = "2026-11-25"
    job = "legacy-scan"
    jobs.create(
        job,
        operation="market_strategy_pool_tracking",
        payload={"mode": "signals", "as_of_date": day},
        description="旧版信号",
    )
    jobs.write_result(
        job,
        {
            "results_by_objective": {
                "annual_return": {
                    "buy_signals": [
                        {
                            "market": "SH",
                            "code": "600000",
                            "name": "浦发银行",
                            "tracking_version_id": "v1",
                            "status": "buy",
                        }
                    ],
                    "sell_signals": [],
                },
            },
        },
    )
    finished = datetime(2026, 11, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    with store.state_write_transaction() as con:
        row = con.execute("SELECT state_json FROM strategy_jobs WHERE job_id = ?", [job]).fetchone()
        assert row is not None
        state = json.loads(row[0])
        state["finished_at"] = finished
        con.execute("UPDATE strategy_jobs SET state_json = ? WHERE job_id = ?", [dumps(state), job])
    jobs.initialize()
    assert pool.signal_days("annual_return", "default") == [day]
    assert pool.signal_days("annual_return", "composite") == []
    base_config = {
        "name": "旧信号盘",
        "objective": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": day,
        "max_positions": 5,
    }
    assert pool.create({**base_config, "ranking": "default"})
    with pytest.raises(ValueError):
        pool.create({**base_config, "ranking": "composite"})


def test_latest_complete_archive_updates_until_simulation_consumes_it(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    envelope = {"payload": {"mode": "signals", "as_of_date": "2026-11-25"}}
    result = {
        "simulation_rank_version": 2,
        "results_by_objective": {
            "annual_return": {
                "buy_signals": [_signal("600000", 0.5)],
                "sell_signals": [],
                "holding_snapshot_complete": True,
                "model_portfolio": {"available": True, "holdings": []},
            }
        },
    }
    with store.state_write_transaction() as con:
        simulation_archive.archive_simulation_signals(con, "first", envelope, result)
        simulation_archive.archive_simulation_signals(con, "latest", envelope, result)
        assert con.execute("SELECT source_job FROM pool_simulation_signals").fetchone() == (
            "latest",
        )
        con.execute(
            "INSERT INTO pool_simulations VALUES (?, ?, ?)",
            ["account", dumps({"objective": "annual_return"}), dumps({"cursor": "2026-11-25"})],
        )
        simulation_archive.archive_simulation_signals(con, "after-execution", envelope, result)
        assert con.execute("SELECT source_job FROM pool_simulation_signals").fetchone() == (
            "latest",
        )


def test_archive_keeps_first_available_time_and_refuses_late_rewrites(
    tmp_path, monkeypatch
) -> None:
    """重算不能改晚首次归档时间；过了执行窗口连内容也不能再覆盖。

    2026-12-04 的信号在当天 20:00 就已归档，之后研究完成触发的自动刷新在
    12-05、12-07 反复重算同一信号日，把 archived_at 刷成了 12-07 14:56，
    模拟盘因此误判「12-04 的信号在 12-07 开盘后才生成」。首次时间必须钉住。
    """

    store = MarketDataStore(tmp_path / "market-db")
    store.save_market_trading_calendar(
        [date(2026, 12, 4), date(2026, 12, 7)],
        source="eastmoney_sse_composite",
        coverage_start=date(2026, 12, 1),
        coverage_end=date(2026, 12, 7),
    )
    envelope = {"payload": {"mode": "signals", "as_of_date": "2026-12-04"}}

    def result(code: str) -> dict:
        return {
            "simulation_rank_version": 2,
            "results_by_objective": {
                "annual_return": {
                    "buy_signals": [_signal(code, 0.5)],
                    "sell_signals": [],
                    "holding_snapshot_complete": True,
                    "model_portfolio": {"available": True, "holdings": []},
                }
            },
        }

    def archive_at(when: datetime, job: str, code: str) -> None:
        monkeypatch.setattr(simulation_archive, "shanghai_now", lambda: when)
        with store.state_write_transaction() as con:
            simulation_archive.archive_simulation_signals(
                con, job, envelope, result(code), market_store=store
            )

    shanghai = ZoneInfo("Asia/Shanghai")
    archive_at(datetime(2026, 12, 4, 20, 0, tzinfo=shanghai), "first", "600000")
    # 12-05 重算：仍在 12-07 09:15 执行窗口内，内容可以更新，但首次时间必须保留。
    archive_at(datetime(2026, 12, 5, 10, 0, tzinfo=shanghai), "second", "600001")
    with store.state_read_session() as con:
        archived_at, entries_json = con.execute(
            "SELECT archived_at, entries_json FROM pool_simulation_signals"
        ).fetchone()
    assert archived_at == datetime(2026, 12, 4, 20, 0)
    assert json.loads(entries_json)["buys"][0]["code"] == "600001"

    # 12-07 14:56 重算：执行窗口已过，内容也不能覆盖。
    archive_at(datetime(2026, 12, 7, 14, 56, tzinfo=shanghai), "late", "600002")
    with store.state_read_session() as con:
        archived_at, entries_json = con.execute(
            "SELECT archived_at, entries_json FROM pool_simulation_signals"
        ).fetchone()
    assert archived_at == datetime(2026, 12, 4, 20, 0)
    assert json.loads(entries_json)["buys"][0]["code"] == "600001"


def test_pool_opening_filter_uses_current_name_for_st_and_delisting(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    settings = StrategyPoolStore(store)
    store.status()
    with store.locked_write_transaction() as con:
        con.execute(
            "INSERT INTO instruments (market,code,name,instrument_type,updated_at) "
            "VALUES ('SH','600000','浦发银行','stock',current_timestamp)"
        )
    settings.save_research_settings(boards=["main"], exclude_st=True)
    archived = [{**_signal("600000", 0.5), "name": "浦发银行"}]
    assert pool._eligible_opening_buys(archived) == archived
    store.update_instrument_names({("SH", "600000"): "*ST浦发"})
    assert pool._eligible_opening_buys(archived) == []
    store.update_instrument_names({("SH", "600000"): "浦发银行"})
    assert pool._eligible_opening_buys([{**archived[0], "name": "*ST浦发"}])


def test_incremental_ledger_migrates_legacy_and_retries_atomically(tmp_path, monkeypatch):
    store = MarketDataStore(tmp_path / "market")
    pool = PoolSimulations(store)
    initial = {
        "cursor": "2026-01-01",
        "equity": [{"date": "2026-01-02", "value": 100.0}],
        "trades": [{"date": "2026-01-02", "direction": "BUY"}],
    }
    with store.state_write_transaction() as connection:
        connection.execute(
            "INSERT INTO pool_simulations VALUES (?, ?, ?)", ["legacy", "{}", dumps(initial)]
        )

    _, _, state = pool._read("legacy")[0]
    state["equity"].append({"date": "2026-01-05", "value": 105.0})
    state["cursor"] = "2026-01-02"

    def fail_checkpoint(value):
        if "_ledger_counts" in value:
            raise RuntimeError("interrupted checkpoint")
        return dumps(value)

    with monkeypatch.context() as patch:
        patch.setattr(simulation_ledger, "dumps", fail_checkpoint)
        with pytest.raises(RuntimeError, match="interrupted checkpoint"):
            pool._save("legacy", state)

    assert pool._read("legacy")[0][2] == initial
    with store.state_read_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM pool_simulation_ledger").fetchone()[0] == 0

    pool._save("legacy", state)
    _, _, stale = pool._read("legacy")[0]
    assert stale == state
    state["equity"].append({"date": "2026-01-06", "value": 103.0})
    state["trades"].append({"date": "2026-01-06", "direction": "SELL"})
    state["cursor"] = "2026-01-05"
    pool._save("legacy", state)

    with pytest.raises(ValueError, match="账本已更新"):
        pool._save("legacy", stale)
    assert pool._read("legacy")[0][2] == state
    with store.state_read_session() as connection:
        rows = connection.execute(
            "SELECT delta_json FROM pool_simulation_ledger ORDER BY seq"
        ).fetchall()
        assert [len(json.loads(row[0])["equity"]) for row in rows] == [2, 1]

    pool.delete("legacy")
    with store.state_read_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM pool_simulation_ledger").fetchone()[0] == 0
