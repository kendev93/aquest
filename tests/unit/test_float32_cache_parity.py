"""A7 对拍：先确认 float32 缓存是否会翻转「相等」类规则，再决定要不要动口径。

本轮不改任何判定语义：``==`` 仍是精确相等，也不引入 isclose。若这条用例失败，
说明缓存精度确实会改变信号，下一步应先验证把值列升回 float64 能否恢复一致性。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from aquest.indicators.cache import _VALUE_DTYPE


def _series() -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(20261202)
    # 两位小数价格 + 复权因子：边界样本最容易出现精度差。
    close = np.round(10.0 + np.cumsum(rng.normal(0.0, 0.3, 2000)), 2)
    adjusted = np.round(close * rng.uniform(0.8, 1.2, 2000), 6)
    return adjusted, np.round(close, 2)


def _hhv(values: np.ndarray, window: int = 20) -> np.ndarray:
    return pd.Series(values).rolling(window, min_periods=1).max().to_numpy()


def test_float32_cache_roundtrip_does_not_flip_equality_rules() -> None:
    adjusted, close = _series()
    cold_hhv = _hhv(adjusted)
    cold_at_high = adjusted == cold_hhv
    cold_zero_change = np.diff(close, prepend=close[0]) == 0

    # 模拟"预热后从缓存读回"：指标值按 _VALUE_DTYPE 落库，再转回 float64。
    cached_adjusted = adjusted.astype(_VALUE_DTYPE).astype(np.float64)
    cached_close = close.astype(_VALUE_DTYPE).astype(np.float64)
    warmed_hhv = _hhv(adjusted).astype(_VALUE_DTYPE).astype(np.float64)
    warmed_at_high = cached_adjusted == warmed_hhv
    warmed_zero_change = np.diff(cached_close, prepend=cached_close[0]) == 0

    assert np.array_equal(cold_at_high, warmed_at_high), (
        "float32 缓存翻转了 close == HHV(close, 20) 的布尔信号；"
        "先验证 float64 能恢复一致性，不要顺手改 == 的规则含义"
    )
    assert np.array_equal(cold_zero_change, warmed_zero_change), (
        "float32 缓存翻转了 change == 0 的布尔信号"
    )


def test_float64_values_reproduce_cold_signals_exactly() -> None:
    adjusted, close = _series()
    cold_at_high = adjusted == _hhv(adjusted)
    cold_zero_change = np.diff(close, prepend=close[0]) == 0

    roundtrip_adjusted = adjusted.astype(np.float64).astype(np.float64)
    roundtrip_close = close.astype(np.float64).astype(np.float64)

    assert np.array_equal(cold_at_high, roundtrip_adjusted == _hhv(roundtrip_adjusted))
    assert np.array_equal(
        cold_zero_change,
        np.diff(roundtrip_close, prepend=roundtrip_close[0]) == 0,
    )
