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
    parser.add_argument("--review-sessions", type=int, default=40)
    args = parser.parse_args()
    if args.per_day < 1 or min(args.sessions, args.review_sessions) < 2:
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
    gated_changes: list[float] = []
    accepted = 0
    for cutoff in sorted(set(args.cutoffs)):
        days = [day for day in trading_days if day > cutoff][: args.sessions]
        history = [day for day in trading_days if day <= cutoff][-2 * args.review_sessions :]
        review_windows = (history[: args.review_sessions], history[args.review_sessions :])
        if len(history) != 2 * args.review_sessions:
            print(json.dumps({"cutoff": str(cutoff), "skipped": "insufficient review sessions"}))
            continue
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
            old_candidate, new_candidate = json.loads(old_raw), json.loads(new_raw)
            review = []
            for window in review_windows:
                old_review = research.full_period_metrics(old_candidate, window[0], window[-1])
                new_review = research.full_period_metrics(new_candidate, window[0], window[-1])
                old_score, new_score = old_review.get(goal), new_review.get(goal)
                old_dd, new_dd = old_review.get("max_drawdown"), new_review.get("max_drawdown")
                trades = new_review.get("closed_trades")
                review.append(
                    isinstance(old_score, (int, float))
                    and isinstance(new_score, (int, float))
                    and new_score > old_score
                    and isinstance(old_dd, (int, float))
                    and isinstance(new_dd, (int, float))
                    and abs(new_dd) <= abs(old_dd)
                    and isinstance(trades, (int, float))
                    and trades >= 3
                )
            use_new = all(review)
            accepted += use_new
            old = research.full_period_metrics(old_candidate, days[0], days[-1])
            new = research.full_period_metrics(new_candidate, days[0], days[-1])
            gated = new if use_new else old
            old_return, new_return = old.get("total_return"), new.get("total_return")
            if isinstance(old_return, (int, float)) and isinstance(new_return, (int, float)):
                changes.append(new_return - old_return)
                gated_changes.append(new_return - old_return if use_new else 0.0)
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
                        "multi_window_accepted": use_new,
                        "review_windows_passed": review,
                        "multi_window": {key: gated.get(key) for key in fields},
                    },
                    ensure_ascii=False,
                )
            )
    print(
        json.dumps(
            {
                "paired": len(changes),
                "multi_window_accepted": accepted,
                "multi_window_wins": sum(value > 1e-9 for value in gated_changes),
                "multi_window_losses": sum(value < -1e-9 for value in gated_changes),
                "multi_window_median_delta": statistics.median(gated_changes)
                if gated_changes
                else None,
                "replacement_losses": sum(value < -1e-9 for value in changes),
                "replacement_wins": sum(value > 1e-9 for value in changes),
                "ties": sum(abs(value) <= 1e-9 for value in changes),
                "median_return_delta": statistics.median(changes) if changes else None,
            }
        )
    )
    store.close_postgres_state()


if __name__ == "__main__":
    main()
