"""API for the full-market per-security strategy pool."""

from __future__ import annotations

from fastapi import APIRouter

from .strategy_pool_common import (
    DEFAULT_RESEARCH_BOARDS as DEFAULT_RESEARCH_BOARDS,
)
from .strategy_pool_common import (
    MAX_CANDIDATE_BYTES as MAX_CANDIDATE_BYTES,
)
from .strategy_pool_common import (
    VALID_RESEARCH_BOARDS as VALID_RESEARCH_BOARDS,
)
from .strategy_pool_common import (
    FocusGroupMembershipRequest as FocusGroupMembershipRequest,
)
from .strategy_pool_common import (
    FocusGroupNameRequest as FocusGroupNameRequest,
)
from .strategy_pool_common import (
    FocusMemberRequest as FocusMemberRequest,
)
from .strategy_pool_common import (
    PoolCandidateRequest as PoolCandidateRequest,
)
from .strategy_pool_common import (
    PoolJobRequest as PoolJobRequest,
)
from .strategy_pool_common import (
    ResearchSettingsRequest as ResearchSettingsRequest,
)
from .strategy_pool_entries import router as entries_router
from .strategy_pool_focus import router as focus_router
from .strategy_pool_jobs import router as jobs_router
from .strategy_pool_versions import (
    POOL_CURVE_RANGE_LABELS as POOL_CURVE_RANGE_LABELS,
)
from .strategy_pool_versions import (
    POOL_CURVE_RANGES as POOL_CURVE_RANGES,
)
from .strategy_pool_versions import (
    PoolCurveRange as PoolCurveRange,
)
from .strategy_pool_versions import (
    _concentration_and_cost as _concentration_and_cost,
)
from .strategy_pool_versions import (
    _curve_window_performance as _curve_window_performance,
)
from .strategy_pool_versions import (
    _exit_reasons as _exit_reasons,
)
from .strategy_pool_versions import (
    _exposure as _exposure,
)
from .strategy_pool_versions import (
    _range_start as _range_start,
)
from .strategy_pool_versions import (
    _trade_streaks as _trade_streaks,
)
from .strategy_pool_versions import (
    _window_stats as _window_stats,
)
from .strategy_pool_versions import (
    _yearly_performance as _yearly_performance,
)
from .strategy_pool_versions import router as versions_router

router = APIRouter(prefix="/strategy-pool", tags=["strategy-pool"])
router.include_router(entries_router)
router.include_router(focus_router)
router.include_router(jobs_router)
router.include_router(versions_router)

__all__ = ["router"]
