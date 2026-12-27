"""Shared signal and archive fixtures for pool simulation tests."""

from __future__ import annotations

from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore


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
