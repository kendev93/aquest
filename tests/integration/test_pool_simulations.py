from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from aquest.market_data.benchmark import (
    BENCHMARK_LABEL,
    BENCHMARK_SYMBOL,
    NASDAQ_BENCHMARK_LABEL,
    NASDAQ_BENCHMARK_SYMBOL,
    SMALLCAP_BENCHMARK_LABEL,
    SMALLCAP_BENCHMARK_SYMBOL,
)
from aquest.market_data.store import MarketDataStore
from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
from aquest.strategy_pool import simulation_archive, simulations
from aquest.strategy_pool.simulations import PoolSimulations
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking_store import PoolTrackingStore, dumps
from aquest.web.app import create_app
from tests.integration.pool_simulations_support import _publish, _signal


def test_simulation_list_reads_benchmark_once_and_respects_each_account_window(
    tmp_path, monkeypatch
) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    store.replace_benchmark_bars(
        BENCHMARK_SYMBOL,
        [(date(2026, 11, 24), 4.0), (date(2026, 11, 25), 4.2), (date(2026, 11, 26), 4.4)],
    )
    store.replace_benchmark_bars(
        NASDAQ_BENCHMARK_SYMBOL,
        [(date(2026, 11, 24), 1.0), (date(2026, 11, 25), 1.1), (date(2026, 11, 26), 1.2)],
    )
    store.replace_benchmark_bars(
        SMALLCAP_BENCHMARK_SYMBOL,
        [(date(2026, 11, 24), 2.0), (date(2026, 11, 25), 2.1), (date(2026, 11, 26), 2.2)],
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
    assert calls == [date(2026, 11, 26), date(2026, 11, 26), date(2026, 11, 26)]
    assert short["benchmark_return"] == pytest.approx(0.05)
    assert long["benchmark_return"] == pytest.approx(0.10)
    assert empty["benchmark_return"] is None
    assert short["smallcap_return"] == pytest.approx(2.1 / 2.0 - 1)
    assert long["smallcap_return"] == pytest.approx(2.2 / 2.0 - 1)
    assert empty["smallcap_return"] is None
    assert short["nasdaq_return"] == pytest.approx(1.1 / 1.0 - 1)
    assert long["nasdaq_return"] == pytest.approx(1.2 / 1.0 - 1)
    assert empty["nasdaq_return"] is None
    detail = pool.read("short")[0]
    assert detail["smallcap_benchmark"] == {
        "label": SMALLCAP_BENCHMARK_LABEL,
        "dates": ["2026-11-24", "2026-11-25"],
        "totals": [2.0, 2.1],
    }
    assert detail["nasdaq_benchmark"] == {
        "label": NASDAQ_BENCHMARK_LABEL,
        "dates": ["2026-11-24", "2026-11-25"],
        "totals": [1.0, 1.1],
    }


def test_simulation_compare_reads_benchmark_once_and_preserves_order(tmp_path, monkeypatch) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    for symbol, closes in (
        (BENCHMARK_SYMBOL, [4.0, 4.2, 4.4]),
        (SMALLCAP_BENCHMARK_SYMBOL, [2.0, 2.1, 2.2]),
        (NASDAQ_BENCHMARK_SYMBOL, [1.0, 1.1, 1.2]),
    ):
        store.replace_benchmark_bars(
            symbol,
            [
                (date(2026, 11, 24), closes[0]),
                (date(2026, 11, 25), closes[1]),
                (date(2026, 11, 26), closes[2]),
            ],
        )

    def account(key: str, name: str, values: list[float]):
        return (
            key,
            {
                "name": name,
                "objective": "annual_return",
                "initial_cash": 100.0,
                "start_date": "2026-11-25",
            },
            {
                "paused": False,
                "warning": None,
                "cash": 100.0,
                "positions": {},
                "trades": [],
                "equity": [
                    {"date": "2026-11-25", "value": values[0]},
                    {"date": "2026-11-26", "value": values[1]},
                ],
            },
        )

    accounts = [
        account("first", "甲盘", [100.0, 110.0]),
        account("second", "乙盘", [100.0, 95.0]),
    ]
    monkeypatch.setattr(pool, "_read", lambda _key=None: accounts)
    read = store.read_benchmark_bars
    calls: list[str] = []

    def benchmark(symbol, *, start_date, end_date):
        calls.append(symbol)
        return read(symbol, start_date=start_date, end_date=end_date)

    monkeypatch.setattr(store, "read_benchmark_bars", benchmark)
    rows = pool.compare(["second", "first"])
    assert [row["name"] for row in rows] == ["乙盘", "甲盘"]
    assert len(calls) == 3
    assert all(row["metrics"]["risk"]["sample_days"] == 2 for row in rows)
    assert set(rows[0]["metrics"]) == {
        "trading",
        "risk",
        "relative",
        "concentration",
        "ranges",
        "stages",
    }
    assert rows[0]["total_return"] == pytest.approx(-0.05)
    assert rows[1]["total_return"] == pytest.approx(0.10)
    with pytest.raises(KeyError):
        pool.compare(["first", "missing"])


def test_simulation_compare_http_validates_ids_and_returns_metrics(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    app = create_app(market_data_store=store, auto_sync_enabled=False)
    with TestClient(app) as client:
        url = "/api/v1/strategy-pool/simulations"
        for key, name, values in (
            ("alpha", "甲盘", [100_000.0, 105_000.0]),
            ("beta", "乙盘", [100_000.0, 98_000.0]),
        ):
            config = {
                "name": name,
                "objective": "annual_return",
                "ranking": "default",
                "direction": "desc",
                "min_days": 0,
                "start_date": "2026-11-25",
                "max_positions": 5,
                "initial_cash": 100_000.0,
            }
            state = {
                "cash": 100_000.0,
                "positions": {},
                "pending": {},
                "cooldown": {},
                "trades": [],
                "equity": [
                    {"date": "2026-11-25", "value": values[0]},
                    {"date": "2026-11-26", "value": values[1]},
                ],
                "started": True,
                "paused": True,
                "cursor": None,
                "minimum_signal_date": "2026-11-25",
                "warning": None,
            }
            with store.state_write_transaction() as con:
                con.execute(
                    "INSERT INTO pool_simulations VALUES (?, ?, ?)",
                    [key, dumps(config), dumps(state)],
                )
        response = client.get(f"{url}/compare", params={"ids": "beta,alpha"})
        assert response.status_code == 200
        rows = response.json()["data"]
        assert [row["id"] for row in rows] == ["beta", "alpha"]
        assert rows[0]["total_return"] == pytest.approx(-0.02)
        assert rows[1]["metrics"]["trading"]["closed"] == 0
        assert rows[1]["metrics"]["risk"]["sample_days"] == 2
        repeated = client.get(f"{url}/compare", params=[("ids", "alpha"), ("ids", "beta")])
        assert repeated.status_code == 200
        assert [row["id"] for row in repeated.json()["data"]] == ["alpha", "beta"]
        assert client.get(f"{url}/compare").status_code == 422
        assert client.get(f"{url}/compare", params={"ids": "alpha,alpha"}).status_code == 422
        too_many = client.get(f"{url}/compare", params={"ids": "a,b,c,d,e,f,g"})
        assert too_many.status_code == 422
        assert client.get(f"{url}/compare", params={"ids": "alpha,missing"}).status_code == 404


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
    assert result["smallcap_benchmark"] is None
    assert result["smallcap_return"] is None
    assert result["nasdaq_benchmark"] is None
    assert result["nasdaq_return"] is None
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


def test_reduced_month_preview_counts_value_of_positions_to_be_sold(tmp_path, monkeypatch):
    store = MarketDataStore(tmp_path / "market")
    pool = PoolSimulations(store)
    monkeypatch.setattr(store, "read_many_bars", lambda *_args, **_kwargs: pd.DataFrame())
    state = {
        "cash": 0.0,
        "positions": {
            "SH600000": {"market": "SH", "code": "600000", "size": 8000, "mark": 10.0},
            "SH600001": {"market": "SH", "code": "600001", "size": 2000, "mark": 10.0},
        },
    }
    actions = pool._plan_rebalance_actions(
        state, {}, 2, date(2026, 3, 31), {"SH600000"}, exposure_scale=0.5
    )
    assert [(a["symbol"], a["direction"]) for a in actions] == [("SH600001", "BUY")]
