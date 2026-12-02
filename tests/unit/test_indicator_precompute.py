import pytest

from aquest.indicators.precompute import PRECOMPUTE_MAX_BARS, should_defer_precompute


def test_large_indicator_precompute_is_deferred_before_loading_all_bars() -> None:
    assert should_defer_precompute(PRECOMPUTE_MAX_BARS) is False
    assert should_defer_precompute(PRECOMPUTE_MAX_BARS + 1) is True


@pytest.mark.parametrize("value", [-1, True])
def test_indicator_precompute_bar_count_must_be_a_nonnegative_integer(value) -> None:
    with pytest.raises(ValueError):
        should_defer_precompute(value)


def test_batch_reader_window_capability_is_detected_from_signature() -> None:
    from aquest.indicators.precompute import _reader_accepts_window

    def modern(refs, *, start_date=None, end_date=None, warmup_bars=0):
        del refs, start_date, end_date, warmup_bars

    def legacy(refs):
        del refs

    def flexible(refs, **kwargs):
        del refs, kwargs

    assert _reader_accepts_window(modern) is True
    assert _reader_accepts_window(flexible) is True
    assert _reader_accepts_window(legacy) is False
