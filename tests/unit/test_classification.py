from __future__ import annotations

import pytest

from aquest.market_data.classification import classify_instrument


@pytest.mark.parametrize(
    ("market", "code", "expected"),
    [
        ("SH", "600000", "stock"),
        ("SH", "688001", "stock"),
        ("SZ", "000001", "stock"),
        ("SZ", "300001", "stock"),
    ],
)
def test_classify_instrument_supports_all_known_stock_types(
    market: str, code: str, expected: str
) -> None:
    assert classify_instrument(market, code) == expected


def test_classify_instrument_rejects_non_stock_ranges() -> None:
    """基金、指数、债券与 B 股都不再是本系统的研究对象。"""

    assert classify_instrument("SH", "510300") is None
    assert classify_instrument("SH", "000001") is None
    assert classify_instrument("SH", "110001") is None
    assert classify_instrument("SH", "900001") is None  # 沪市 B 股
    assert classify_instrument("SZ", "159915") is None
    assert classify_instrument("SZ", "399001") is None
    assert classify_instrument("SZ", "110001") is None
    assert classify_instrument("SZ", "200001") is None  # 深市 B 股


def test_classify_instrument_rejects_unknown_market_or_code() -> None:
    assert classify_instrument("BJ", "430001") is None
    assert classify_instrument("SH", "490001") is None
    assert classify_instrument("SH", "not-code") is None
