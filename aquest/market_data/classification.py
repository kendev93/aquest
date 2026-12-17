"""证券代码的市场与板块分类。"""

from __future__ import annotations

import re

from .models import InstrumentBoard, InstrumentType


def classify_board(market: str, code: str) -> InstrumentBoard | None:
    """Classify all known SH/SZ daily-file code ranges.

    The market is required because the same six-digit code can represent a
    stock on one exchange and an index on the other (for example 000001).
    Unknown ranges are rejected instead of silently applying stock units.
    """

    normalized_market = market.upper().strip()
    normalized_code = code.strip()
    if normalized_market not in {"SH", "SZ"} or not re.fullmatch(r"\d{6}", normalized_code):
        return None
    head = normalized_code[:2]
    if normalized_market == "SH":
        if head == "60":
            return "main"
        if head == "68":
            return "star"
        # 90 开头是沪市 B 股：B 股不进候选池，直接不识别。
        return None
    if head == "00":
        return "main"
    if head == "30":
        return "chinext"
    # 20 开头是深市 B 股，同上。
    return None


def classify_instrument(market: str, code: str) -> InstrumentType | None:
    board = classify_board(market, code)
    if board is not None:
        return "stock"
    return None
