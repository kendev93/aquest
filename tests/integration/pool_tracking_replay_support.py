"""Shared fixtures for strategy pool tracking replay tests."""

import pandas as pd


def bars(count):
    return pd.DataFrame(
        dict(
            date=pd.date_range("2026-09-01", periods=count, freq="D"),
            open=[10, 10, 12, 15][:count],
            close=[10, 12, 15, 14][:count],
            high=[11, 13, 16, 16][:count],
            low=[9, 9, 11, 13][:count],
            volume=[1000] * count,
            amount=[10000] * count,
            bar_status=["completed"] * count,
        )
    )


def candidate():
    return dict(
        candidate_id="first",
        buy_rule=dict(
            signals=[], conditions=[dict(left_value="price.close", operator="gt", right_constant=0)]
        ),
        sell_rule=dict(
            signals=[], conditions=[dict(left_value="price.close", operator="lt", right_constant=0)]
        ),
        config=dict(
            initial_cash=1000,
            commission=0,
            min_commission=0,
            stamp_tax=0,
            slippage=0,
            execution="next_open",
            stop_loss_pct=0.2,
            trailing_stop_pct=None,
            stop_loss_cooldown_days=2,
        ),
    )
