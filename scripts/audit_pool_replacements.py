"""Replay recorded automatic replacements against their predecessors, read-only."""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import date

from aquest.backtest.service import BacktestService
from aquest.individual_research.service import IndividualStockResearchService
from aquest.market_data.adapter import DuckDbMarketDataAdapter
from aquest.market_data.store import DuckDbMarketDataStore
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.strategy_discovery.service import StrategyDiscoveryService


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cutoffs", type=date.fromisoformat, nargs="+")
    parser.add_argument("--per-day", type=int, default=4)
    parser.add_argument("--sessions", type=int, default=10)
    args = parser.parse_args()
    if args.per_day < 1 or args.sessions < 2:
        parser.error("require a positive sample and at least two sessions")
    store = DuckDbMarketDataStore(read_only=True)
    if not store.postgres_market_enabled:
        parser.error("requires the PostgreSQL deployment")
    adapter = DuckDbMarketDataAdapter(store)
    portfolio = PortfolioBacktestService(adapter=adapter)
    research = IndividualStockResearchService(
        adapter=adapter,
        backtest_service=BacktestService(adapter=adapter),
        portfolio_service=portfolio,
        strategy_service=StrategyDiscoveryService(
            store=store,
            market_data_adapter=adapter,
            persist_indicator_cache=False,
            evaluation_workers=1,
        ),
    )
    trading_days = store.read_completed_trading_dates()
    changes: list[float] = []
    for cutoff in sorted(set(args.cutoffs)):
        days = [day for day in trading_days if day > cutoff][: args.sessions]
        if len(days) != args.sessions:
            print(json.dumps({"cutoff": str(cutoff), "skipped": "insufficient market sessions"}))
            continue
        with store.state_read_session() as connection:
            pairs = connection.execute(
                """
                SELECT n.market, n.code, n.objective, o.candidate_json, n.candidate_json
                FROM pool_tracking_versions n JOIN pool_tracking_versions o
                  ON (o.market, o.code, o.objective, o.source, o.stopped_at) =
                     (n.market, n.code, n.objective, n.source, n.created_at)
                WHERE n.source = 'automatic' AND o.signature <> n.signature
                  AND (CAST(n.created_at AS TIMESTAMPTZ) AT TIME ZONE 'Asia/Shanghai')::date = ?
                ORDER BY md5(n.market || n.code || n.objective)
                LIMIT ?
                """,
                [cutoff, args.per_day],
            ).fetchall()
        for market, code, goal, old_raw, new_raw in pairs:
            bars = store.read_bars(market, code, start_date=days[0], end_date=days[-1])
            if set(bars["date"].dt.date) != set(days):
                print(
                    json.dumps(
                        {
                            "cutoff": str(cutoff),
                            "symbol": market + code,
                            "skipped": "incomplete symbol sessions",
                        }
                    )
                )
                continue
            old = research.full_period_metrics(json.loads(old_raw), days[0], days[-1])
            new = research.full_period_metrics(json.loads(new_raw), days[0], days[-1])
            old_return, new_return = old.get("total_return"), new.get("total_return")
            if isinstance(old_return, (int, float)) and isinstance(new_return, (int, float)):
                changes.append(new_return - old_return)
            fields = ("total_return", "max_drawdown", "executed_buy_orders", "closed_trades")
            print(
                json.dumps(
                    {
                        "cutoff": str(cutoff),
                        "symbol": market + code,
                        "objective": goal,
                        "window": [str(days[0]), str(days[-1])],
                        "keep_old": {key: old.get(key) for key in fields},
                        "recorded_replacement": {key: new.get(key) for key in fields},
                    },
                    ensure_ascii=False,
                )
            )
    print(
        json.dumps(
            {
                "paired": len(changes),
                "replacement_wins": sum(value > 1e-9 for value in changes),
                "ties": sum(abs(value) <= 1e-9 for value in changes),
                "median_return_delta": statistics.median(changes) if changes else None,
            }
        )
    )
    store.close_postgres_state()


if __name__ == "__main__":
    main()
