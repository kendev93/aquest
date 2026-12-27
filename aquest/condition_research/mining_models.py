"""Data models shared by condition mining and its statistics helpers."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from aquest.screening.models import ScreenCondition


@dataclass(frozen=True)
class DuplicateCondition:
    """A condition the study dropped because it repeats the one it is listed on.

    Dropping is invisible by default, which is exactly the problem: a condition
    the study threw away and a condition it never found look identical on the
    report. Keeping the text, the correlation and the lift makes the merge
    auditable - the reader can disagree with the threshold and see what it cost.
    """

    condition: ScreenCondition
    correlation: float
    lift: float
    support_count: int


@dataclass(frozen=True)
class MinedCondition:
    """A single numeric condition enriched for the requested trade outcome."""

    condition: ScreenCondition
    support_count: int
    support_ratio: float
    instrument_count: int
    outcome_rate: float
    baseline_rate: float
    lift: float
    # Read-only "would this survive a slot-limited portfolio?" diagnostic. The
    # study itself backtests every qualifying signal, so its win rate describes
    # the whole pool; a portfolio only fills ``max_positions`` slots by ranking.
    # These fields re-score the same matched samples after keeping just the
    # top-ranked ones per signal day. They never influence mining order.
    top_n_outcome_rate: float | None = None
    top_n_support_count: int = 0
    # Days where more stocks matched than there are slots - i.e. days the
    # ranking actually had to choose. Without them the top-N split is a no-op
    # and the column would silently duplicate the pool-wide rate.
    top_n_filtered_days: int = 0
    # Permutation-test diagnostics. Both stay None when the caller did not ask
    # for a permutation test, so a study can still run without one.
    # ``lift_threshold`` is the lift a candidate has to beat before it is
    # distinguishable from the best of ``permutations`` shuffled label sets.
    lift_threshold: float | None = None
    # Fraction of shuffled runs whose best lift reached this candidate's lift.
    permutation_pvalue: float | None = None
    # The single verdict, derived from ``permutation_pvalue`` against the
    # configured quantile so it can never contradict the p-value shown next to
    # it. None when no permutation test ran.
    significant: bool | None = None
    # Conditions this one absorbed: same finding, different wording, ranked
    # lower. Empty when nothing was merged into it.
    duplicates: tuple[DuplicateCondition, ...] = ()


@dataclass(frozen=True)
class TopNContext:
    """Everything needed to re-score matches as a slot-limited portfolio would.

    ``day_codes`` is a factorized signal-day id per sample, so grouping is an
    integer operation inside the candidate loop instead of a string sort.
    """

    day_codes: np.ndarray
    values: np.ndarray
    top_n: int
    ascending: bool


def build_top_n_context(
    dates: pd.Series,
    values: pd.Series,
    *,
    top_n: int,
    ascending: bool,
) -> TopNContext | None:
    """Build a diagnostic context, or None when the value cannot be used."""

    if top_n < 1 or len(dates) == 0 or len(dates) != len(values):
        return None
    numeric = pd.to_numeric(values, errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(numeric).any():
        return None
    return TopNContext(
        day_codes=pd.factorize(dates)[0],
        values=numeric,
        top_n=top_n,
        ascending=ascending,
    )
