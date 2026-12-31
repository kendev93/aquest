"""Batch materialization of built-in indicator results for the local store."""

from __future__ import annotations

import inspect
import logging
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date
from hashlib import blake2b
from pathlib import Path
from time import perf_counter
from typing import Protocol, cast

import numpy as np
import pandas as pd

from aquest.concurrency import MAX_WORKERS
from aquest.errors import error_reason
from aquest.formulas.common import validate_market_data
from aquest.formulas.registry import FORMULA_REGISTRY, FormulaRegistry
from aquest.formulas.types import FormulaResult
from aquest.indicators.cache import (
    INDICATOR_CACHE_WARMUP_BARS,
    Chunk,
    IndicatorCache,
    chunk_data_fingerprint,
    chunk_source_hash,
    frame_fingerprint,
)
from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.adjustment import CorporateAction, mark_adjusted
from aquest.market_data.models import InstrumentBoard, InstrumentType, StockRef
from aquest.market_data.store_base import DEFAULT_PRICE_BASIS

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int], None]
AbortCheck = Callable[[], bool]


class PrecomputeCancelledError(RuntimeError):
    """Raised when a derived indicator cache warmup is cancelled."""


#: 一批取多少只标的。每批要按窗口各查一次行情、再把整批的 frame 留在内存里；
#: 32 只时 5,225 只分成 164 批、每批 5 个窗口共 820 次往返，翻倍到 64 只后往返
#: 减半，内存只多几十 MB（一只 11 年的 frame 不到 1 MB）。
_PRECOMPUTE_CHUNK_SIZE = 64
# 预计算按自然年分块：一次只把"一年 + 预热"的行情读进内存，算完留下当年那一段，
# 各年段首尾相接后再落库。一次读全市场全历史会同时带来十几 GB 的峰值内存和
# 十几 GB 的 blob 写入，实测会把容器打崩。
# 8 年会把缓存顶到 ~19GB，而容器卷的写入只有本机磁盘的十分之一，一轮要跑近
# 一小时且期间会拖慢正常查询。5 年覆盖回测/条件研究，也让波段研究的默认区间
# 落在缓存内；需要更长区间时通过 `precompute_years` 单独指定。
DEFAULT_PRECOMPUTE_YEARS = 5
#: 每年段额外向前读取的根数。长周期指标（如 RSRS 的 250 日回归）没有这段预热，
#  年初那几十根的值是不可信的——它会被当成"该年一开始就是这样"参与后续计算。
DEFAULT_PRECOMPUTE_WARMUP_BARS = INDICATOR_CACHE_WARMUP_BARS
# 分批加载之后总根数不再是内存风险（每批只留 32 只一年的行情在内存里），
# 这个上限只是避免小机器上的同步任务被一轮全量预热拖太久。
PRECOMPUTE_MAX_BARS = 20_000_000


def should_defer_precompute(
    bar_count: int,
    *,
    max_bars: int = PRECOMPUTE_MAX_BARS,
) -> bool:
    """Return whether cache warming should be deferred for a large store."""

    if isinstance(bar_count, bool) or not isinstance(bar_count, int) or bar_count < 0:
        raise ValueError("行情根数必须是非负整数")
    if isinstance(max_bars, bool) or not isinstance(max_bars, int) or max_bars < 0:
        raise ValueError("指标预计算上限必须是非负整数")
    return bar_count > max_bars


class PrecomputeMarketDataAdapter(Protocol):
    def list_stock_refs(
        self,
        vipdoc_path: str | Path,
        universe: str,
        universe_file: str | Path | None = None,
        instrument_types: tuple[InstrumentType, ...] | None = None,
        boards: tuple[InstrumentBoard, ...] | None = None,
    ) -> list[StockRef]: ...

    def read_stock(self, ref: StockRef) -> pd.DataFrame: ...


@dataclass(frozen=True)
class IndicatorPrecomputeReport:
    total_candidates: int
    processed: int
    skipped: int
    errors: int
    computed: int
    cache_hits: int
    failure_reasons: Mapping[str, int]
    stage_seconds: Mapping[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "total_candidates": self.total_candidates,
            "processed": self.processed,
            "skipped": self.skipped,
            "errors": self.errors,
            "computed": self.computed,
            "cache_hits": self.cache_hits,
            "failure_reasons": dict(self.failure_reasons),
            "stage_seconds": {
                stage: round(seconds, 3) for stage, seconds in self.stage_seconds.items()
            },
        }


def _reader_accepts_window(reader: Callable[..., pd.DataFrame]) -> bool:
    """批量读取是否显式支持窗口/预热参数（或接受 ``**kwargs``）。"""

    try:
        parameters = inspect.signature(reader).parameters
    except (TypeError, ValueError):  # 某些 C 扩展/内置函数取不到签名
        return False
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return True
    return {"start_date", "end_date", "warmup_bars"} <= set(parameters)


@dataclass
class _PrecomputeTotals:
    """一次预计算运行的累计计数与失败原因。"""

    processed: int = 0
    skipped: int = 0
    computed: int = 0
    cache_hits: int = 0
    failures: Counter[str] = field(default_factory=Counter)
    stage_seconds: dict[str, float] = field(
        default_factory=lambda: dict.fromkeys(
            (
                "select_candidates",
                "cache_metadata",
                "read_and_adjust",
                "compare_fingerprints",
                "compute",
                "write_cache",
            ),
            0.0,
        )
    )


def _validate_precompute_args(years: int, warmup_bars: int, end_year: int | None) -> None:
    """校验预计算年份、预热根数与年份锚点参数。"""

    if isinstance(years, bool) or not isinstance(years, int) or years < 1:
        raise ValueError("预计算年份范围必须是正整数")
    if isinstance(warmup_bars, bool) or not isinstance(warmup_bars, int) or warmup_bars < 0:
        raise ValueError("预计算预热根数必须是非负整数")
    if end_year is not None and (
        isinstance(end_year, bool) or not isinstance(end_year, int) or end_year < 1
    ):
        raise ValueError("预计算年份锚点必须是正整数")


def _matched_cached_chunk(
    candidates: Sequence[Mapping[str, object]],
    *,
    formula_version: str,
    chunk_start: date,
    chunk_end: date,
    year_bars: int,
    source_hash: str,
) -> Mapping[str, object] | None:
    """在缓存索引里查找与当前年份块完全匹配的条目。"""

    return next(
        (
            row
            for row in candidates
            if str(row.get("formula_version")) == formula_version
            and _cache_date(row.get("data_start")) == chunk_start
            and _cache_date(row.get("data_end")) == chunk_end
            and _cache_int(row.get("data_length")) == year_bars
            and chunk_source_hash(row.get("data_fingerprint")) == source_hash
        ),
        None,
    )


def _unchanged_year_chunks(
    key: tuple[str, str],
    cached_index: Mapping[tuple[str, str, str], Sequence[Mapping[str, object]]],
    formula_ids: Sequence[str],
    revision: str,
    proof: str,
    offset: int,
    year_start: date,
    year_end: date,
) -> list[Mapping[str, object]] | None:
    # Only closed years can be copied. A subsequent first bar in this year must
    # extend/recompute a partial chunk through the ordinary path.
    parts = revision.split("|", 3)
    if len(parts) != 4 or (last_date := _cache_date(parts[1])) is None or last_date <= year_end:
        return None
    matches = []
    bounds = None
    for formula_id in formula_ids:
        match = None
        for row in cached_index.get((*key, formula_id), ()):
            fingerprint = str(row.get("data_fingerprint"))
            start = _cache_date(row.get("data_start"))
            end = _cache_date(row.get("data_end"))
            length = _cache_int(row.get("data_length"))
            if (
                fingerprint.endswith(f"~years:{proof}")
                and _cache_int(row.get("bar_offset")) == offset
                and start is not None
                and end is not None
                and year_start <= start <= end <= year_end
                and length > 0
            ):
                match = row
                if bounds is None:
                    bounds = (start, end, length)
                elif bounds != (start, end, length):
                    return None
                break
        if match is None:
            return None
        matches.append(match)
    return matches or None


def _retag_entry(
    key: tuple[str, str],
    price_basis: str,
    *,
    formula_id: str,
    formula_version: str,
    matched: Mapping[str, object],
    current_fingerprint: str,
    old_offset: int,
    bar_offset: int,
) -> dict[str, object]:
    """构造需要原地更新指纹/偏移的缓存块描述。"""

    return {
        "market": key[0],
        "code": key[1],
        "timeframe": "daily",
        "price_basis": price_basis,
        "formula_id": formula_id,
        "formula_version": formula_version,
        "old_data_fingerprint": str(matched["data_fingerprint"]),
        "old_bar_offset": old_offset,
        "data_fingerprint": current_fingerprint,
        "bar_offset": bar_offset,
        "data_start": matched.get("data_start"),
    }


class IndicatorPrecomputeService:
    """Warm every built-in formula cache entry for a selected instrument set."""

    def __init__(
        self,
        adapter: PrecomputeMarketDataAdapter,
        cache: IndicatorCache,
        registry: FormulaRegistry | None = None,
    ) -> None:
        self._adapter = adapter
        self._cache = cache
        self._registry = registry or FORMULA_REGISTRY
        self._action_cache: dict[tuple[str, str], tuple[CorporateAction, ...]] = {}

    def run(
        self,
        *,
        vipdoc_path: str | Path,
        universe: str = "all",
        universe_file: str | Path | None = None,
        instrument_types: tuple[InstrumentType, ...] | None = None,
        boards: tuple[InstrumentBoard, ...] | None = None,
        years: int = DEFAULT_PRECOMPUTE_YEARS,
        warmup_bars: int = DEFAULT_PRECOMPUTE_WARMUP_BARS,
        only_changed: bool = False,
        end_year: int | None = None,
        progress_callback: ProgressCallback | None = None,
        abort_check: AbortCheck | None = None,
    ) -> IndicatorPrecomputeReport:
        started = perf_counter()
        _validate_precompute_args(years, warmup_bars, end_year)
        refs = self._adapter.list_stock_refs(
            vipdoc_path,
            universe,
            universe_file,
            instrument_types=instrument_types,
            boards=boards,
        )
        formula_ids = self._registry.all_formula_ids()
        revisions = self._cache.refresh_revisions((ref.market, ref.code) for ref in refs)
        if only_changed:
            refs = self._changed_refs(refs, formula_ids)
        minimum_bars = {
            formula_id: self._registry.formula(formula_id).minimum_bars
            for formula_id in formula_ids
        }
        windows = _year_windows(years, end_year)
        generations = (
            self._cache.bar_year_revisions()
            if type(self._adapter) is StoreMarketDataAdapter
            else {}
        )
        totals = _PrecomputeTotals()
        totals.stage_seconds["select_candidates"] = perf_counter() - started
        progress_count = 0
        for offset in range(0, len(refs), _PRECOMPUTE_CHUNK_SIZE):
            if abort_check is not None and abort_check():
                raise PrecomputeCancelledError("指标预计算已取消")
            batch = refs[offset : offset + _PRECOMPUTE_CHUNK_SIZE]
            self._precompute_batch(
                batch,
                formula_ids=formula_ids,
                minimum_bars=minimum_bars,
                windows=windows,
                generations=generations,
                revisions=revisions,
                only_changed=only_changed,
                warmup_bars=warmup_bars,
                abort_check=abort_check,
                totals=totals,
            )
            for _ in batch:
                progress_count += 1
                if progress_callback is not None:
                    progress_callback(progress_count, len(refs))
        totals.stage_seconds["total"] = perf_counter() - started
        return IndicatorPrecomputeReport(
            total_candidates=len(refs),
            processed=totals.processed,
            skipped=totals.skipped,
            errors=sum(totals.failures.values()),
            computed=totals.computed,
            cache_hits=totals.cache_hits,
            failure_reasons=totals.failures,
            stage_seconds=totals.stage_seconds,
        )

    def _precompute_batch(
        self,
        batch: list[StockRef],
        *,
        formula_ids: tuple[str, ...],
        minimum_bars: Mapping[str, int],
        windows: Sequence[tuple[date, date]],
        generations: Mapping[tuple[str, str], list[tuple[int, int]]],
        revisions: Mapping[tuple[str, str], str],
        only_changed: bool,
        warmup_bars: int,
        abort_check: AbortCheck | None,
        totals: _PrecomputeTotals,
    ) -> None:
        """处理一批标的：按年份窗口收集过期公式、并行计算并落库。"""

        batch_keys = {(str(ref.market).strip().upper(), str(ref.code).strip()) for ref in batch}
        started = perf_counter()
        cached_index = self._cache.cached_chunk_index(batch_keys, formula_ids)
        offsets_by_key = self._initial_offsets(batch, batch_keys, windows)
        totals.stage_seconds["cache_metadata"] += perf_counter() - started
        failed_keys: set[tuple[str, str]] = set()
        seen_keys: set[tuple[str, str]] = set()
        retags: list[dict[str, object]] = []
        for year_start, year_end in windows:
            if abort_check is not None and abort_check():
                raise PrecomputeCancelledError("指标预计算已取消")
            started = perf_counter()
            proofs = {}
            pending = []
            for ref in batch:
                key = (str(ref.market).strip().upper(), str(ref.code).strip())
                revision = revisions.get(key)
                changes = generations.get(key)
                proof = None
                if revision and changes:
                    action_digest = revision.rsplit("|", 1)[-1]
                    history = tuple(item for item in changes if item[0] <= year_start.year)
                    proof = blake2b(
                        repr((year_start.year, warmup_bars, action_digest, history)).encode(),
                        digest_size=16,
                    ).hexdigest()
                    proofs[key] = proof
                matches = (
                    _unchanged_year_chunks(
                        key,
                        cached_index,
                        formula_ids,
                        revision,
                        proof,
                        offsets_by_key[key],
                        year_start,
                        year_end,
                    )
                    if only_changed and revision and proof
                    else None
                )
                if matches is None or revision is None:
                    pending.append(ref)
                    continue
                length = _cache_int(matches[0]["data_length"])
                offset = offsets_by_key[key]
                offsets_by_key[key] += length
                seen_keys.add(key)
                totals.cache_hits += len(matches)
                for formula_id, row in zip(formula_ids, matches, strict=True):
                    fingerprint = str(row["data_fingerprint"])
                    previous_revision, _, suffix = fingerprint.partition("|chunk:")
                    adjustment = previous_revision.partition("~adj:")[2]
                    new_revision = revision + (f"~adj:{adjustment}" if adjustment else "")
                    if previous_revision != new_revision:
                        retags.append(
                            _retag_entry(
                                key,
                                DEFAULT_PRICE_BASIS,
                                formula_id=formula_id,
                                formula_version=str(row["formula_version"]),
                                matched=row,
                                current_fingerprint=f"{new_revision}|chunk:{suffix}",
                                old_offset=offset,
                                bar_offset=offset,
                            )
                        )
            totals.stage_seconds["cache_metadata"] += perf_counter() - started
            if not pending:
                continue
            work = self._collect_year_work(
                pending,
                proofs=proofs,
                revisions=revisions,
                batch_keys=batch_keys,
                cached_index=cached_index,
                offsets_by_key=offsets_by_key,
                formula_ids=formula_ids,
                year_start=year_start,
                year_end=year_end,
                warmup_bars=warmup_bars,
                seen_keys=seen_keys,
                retags=retags,
                totals=totals,
                abort_check=abort_check,
            )
            if not work:
                continue
            failed_keys.update(
                self._compute_and_persist_year(
                    work,
                    year_start=year_start,
                    minimum_bars=minimum_bars,
                    abort_check=abort_check,
                    totals=totals,
                )
            )
        started = perf_counter()
        self._cache.retag_cached_chunks(retags)
        totals.stage_seconds["write_cache"] += perf_counter() - started
        totals.processed += len(seen_keys - failed_keys)
        totals.skipped += len(batch_keys - seen_keys) + len(failed_keys & seen_keys)

    def _collect_year_work(
        self,
        batch: list[StockRef],
        *,
        batch_keys: set[tuple[str, str]],
        proofs: Mapping[tuple[str, str], str],
        revisions: Mapping[tuple[str, str], str],
        cached_index: Mapping[tuple[str, str, str], Sequence[Mapping[str, object]]],
        offsets_by_key: dict[tuple[str, str], int],
        formula_ids: tuple[str, ...],
        year_start: date,
        year_end: date,
        warmup_bars: int,
        seen_keys: set[tuple[str, str]],
        retags: list[dict[str, object]],
        totals: _PrecomputeTotals,
        abort_check: AbortCheck | None,
    ) -> dict[tuple[str, str], tuple[pd.DataFrame, str, str, int, tuple[str, ...]]]:
        """读取该年份窗口的行情并筛出仍需计算的标的与公式。"""

        started = perf_counter()
        year_frames = self._batch_frames(
            batch,
            start_date=year_start,
            end_date=year_end,
            warmup_bars=warmup_bars,
        )
        totals.stage_seconds["read_and_adjust"] += perf_counter() - started
        started = perf_counter()
        work: dict[tuple[str, str], tuple[pd.DataFrame, str, str, int, tuple[str, ...]]] = {}
        for raw_key, frame in year_frames.items():
            key = (str(raw_key[0]).strip().upper(), str(raw_key[1]).strip())
            if key not in batch_keys:
                continue
            item = self._prepare_year_work(
                key,
                frame,
                proof=proofs.get(key),
                revision_snapshot=revisions.get(key),
                cached_index=cached_index,
                offsets_by_key=offsets_by_key,
                formula_ids=formula_ids,
                year_start=year_start,
                seen_keys=seen_keys,
                retags=retags,
                totals=totals,
                abort_check=abort_check,
            )
            if item is not None:
                work[key] = item
        totals.stage_seconds["compare_fingerprints"] += perf_counter() - started
        return work

    def _prepare_year_work(
        self,
        key: tuple[str, str],
        frame: pd.DataFrame,
        *,
        proof: str | None,
        revision_snapshot: str | None,
        cached_index: Mapping[tuple[str, str, str], Sequence[Mapping[str, object]]],
        offsets_by_key: dict[tuple[str, str], int],
        formula_ids: tuple[str, ...],
        year_start: date,
        seen_keys: set[tuple[str, str]],
        retags: list[dict[str, object]],
        totals: _PrecomputeTotals,
        abort_check: AbortCheck | None,
    ) -> tuple[pd.DataFrame, str, str, int, tuple[str, ...]] | None:
        """规范化单只标的的年份帧，比对缓存并返回待计算工作项。"""

        prepared = _prepare_frame(frame)
        if prepared.empty:
            return None
        dates = pd.to_datetime(prepared["date"], errors="coerce")
        in_year = dates >= pd.Timestamp(year_start)
        year_bars = int(in_year.sum())
        if year_bars <= 0:
            return None
        output_frame = prepared.loc[in_year].reset_index(drop=True)
        chunk_start = pd.Timestamp(output_frame["date"].iloc[0]).date()
        chunk_end = pd.Timestamp(output_frame["date"].iloc[-1]).date()
        bar_offset = offsets_by_key.get(key, 0)
        offsets_by_key[key] = bar_offset + year_bars
        seen_keys.add(key)
        source_hash = frame_fingerprint(prepared)
        revision = self._cache.revision_for(key[0], key[1], prepared, snapshot=revision_snapshot)
        current_fingerprint = chunk_data_fingerprint(revision, prepared, source_hash=source_hash)
        if proof:
            current_fingerprint += f"~years:{proof}"
        stale_formulas: list[str] = []
        for formula_id in formula_ids:
            if abort_check is not None and abort_check():
                raise PrecomputeCancelledError("指标预计算已取消")
            definition = self._registry.formula(formula_id)
            matched = _matched_cached_chunk(
                cached_index.get((key[0], key[1], formula_id), ()),
                formula_version=definition.cache_version,
                chunk_start=chunk_start,
                chunk_end=chunk_end,
                year_bars=year_bars,
                source_hash=source_hash,
            )
            if matched is None:
                stale_formulas.append(formula_id)
                continue
            totals.cache_hits += 1
            old_offset = _cache_int(matched.get("bar_offset"))
            if (
                str(matched.get("data_fingerprint")) != current_fingerprint
                or old_offset != bar_offset
            ):
                retags.append(
                    _retag_entry(
                        key,
                        _frame_price_basis(prepared),
                        formula_id=formula_id,
                        formula_version=definition.cache_version,
                        matched=matched,
                        current_fingerprint=current_fingerprint,
                        old_offset=old_offset,
                        bar_offset=bar_offset,
                    )
                )
        if not stale_formulas:
            return None
        return (prepared, source_hash, current_fingerprint, bar_offset, tuple(stale_formulas))

    def _compute_and_persist_year(
        self,
        work: Mapping[
            tuple[str, str],
            tuple[pd.DataFrame, str, str, int, tuple[str, ...]],
        ],
        *,
        year_start: date,
        minimum_bars: Mapping[str, int],
        abort_check: AbortCheck | None,
        totals: _PrecomputeTotals,
    ) -> set[tuple[str, str]]:
        """并行计算该年份窗口的过期公式并落库，返回失败标的集合。"""

        started = perf_counter()
        write_frames: dict[tuple[str, str], pd.DataFrame] = {}
        write_results: dict[tuple[str, str], dict[str, FormulaResult]] = {}
        chunks_by_key: dict[tuple[str, str], tuple[Chunk, ...]] = {}
        fingerprints_by_key: dict[tuple[str, str], str] = {}
        failed_keys: set[tuple[str, str]] = set()
        with ThreadPoolExecutor(
            max_workers=min(MAX_WORKERS, len(work)),
            thread_name_prefix="indicator-precompute",
        ) as executor:
            futures = self._submit_year_computations(
                executor,
                work,
                year_start=year_start,
                minimum_bars=minimum_bars,
                abort_check=abort_check,
            )
            cancellation_observed = False
            for future in as_completed(futures):
                if abort_check is not None and abort_check() and not cancellation_observed:
                    cancellation_observed = True
                    for pending in futures:
                        pending.cancel()
                if future.cancelled():
                    continue
                key, current_fingerprint, bar_offset = futures[future]
                try:
                    outcome = future.result()
                except Exception as exc:  # noqa: BLE001 - isolate one instrument
                    reason = error_reason(exc)
                    totals.failures[reason] += 1
                    failed_keys.add(key)
                    logger.warning("指标预计算 %s 失败，已跳过", key[1], exc_info=True)
                    continue
                if outcome is None:
                    continue
                year_frame, year_results = outcome
                if not year_results:
                    continue
                write_frames[key] = year_frame
                write_results[key] = year_results
                start, end = _frame_bounds(year_frame)
                chunks_by_key[key] = (
                    Chunk(
                        offset=0,
                        length=len(year_frame),
                        start=start,
                        end=end,
                        bar_offset=bar_offset,
                    ),
                )
                fingerprints_by_key[key] = current_fingerprint
                totals.computed += len(year_results)
        if abort_check is not None and abort_check():
            raise PrecomputeCancelledError("指标预计算已取消")
        totals.stage_seconds["compute"] += perf_counter() - started
        started = perf_counter()
        failed_keys.update(
            self._persist_year_results(
                write_frames,
                write_results,
                chunks_by_key=chunks_by_key,
                fingerprints_by_key=fingerprints_by_key,
                totals=totals,
            )
        )
        totals.stage_seconds["write_cache"] += perf_counter() - started
        return failed_keys

    def _submit_year_computations(
        self,
        executor: ThreadPoolExecutor,
        work: Mapping[
            tuple[str, str],
            tuple[pd.DataFrame, str, str, int, tuple[str, ...]],
        ],
        *,
        year_start: date,
        minimum_bars: Mapping[str, int],
        abort_check: AbortCheck | None,
    ) -> dict[
        Future[tuple[pd.DataFrame, dict[str, FormulaResult]] | None],
        tuple[tuple[str, str], str, int],
    ]:
        """把每个待计算工作项提交到线程池，返回 future -> (key, 指纹, 偏移)。"""

        return {
            executor.submit(
                self._compute_year,
                frame,
                year_start,
                stale_formulas,
                minimum_bars,
                abort_check,
            ): (key, current_fingerprint, bar_offset)
            for key, (
                frame,
                _source_hash,
                current_fingerprint,
                bar_offset,
                stale_formulas,
            ) in work.items()
        }

    def _persist_year_results(
        self,
        write_frames: Mapping[tuple[str, str], pd.DataFrame],
        write_results: Mapping[tuple[str, str], Mapping[str, FormulaResult]],
        *,
        chunks_by_key: Mapping[tuple[str, str], tuple[Chunk, ...]],
        fingerprints_by_key: Mapping[tuple[str, str], str],
        totals: _PrecomputeTotals,
    ) -> set[tuple[str, str]]:
        """写入本年度的指标缓存；写入失败时按标记录入失败计数。"""

        if not write_results:
            return set()
        try:
            self._cache.persist_results(
                dict(write_frames),
                {key: dict(value) for key, value in write_results.items()},
                chunks_by_key=dict(chunks_by_key),
                data_fingerprint_overrides=dict(fingerprints_by_key),
                preserve_other_chunks=True,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            reason = error_reason(exc)
            totals.failures[reason] += 1
            logger.warning("指标缓存写入失败，本批跳过", exc_info=True)
            return set(write_results)
        return set()

    def _initial_offsets(
        self,
        batch: Sequence[StockRef],
        batch_keys: set[tuple[str, str]],
        windows: Sequence[tuple[date, date]],
    ) -> dict[tuple[str, str], int]:
        """块偏移的起点：每个标的在窗口第一年之前已有的根数。

        读取端按 ``bar_offset`` 把年块首尾相接，并要求链尾等于**全历史**根数（见
        ``IndicatorCache._decode_chunks``）。从 0 起算只在"历史正好从窗口开始"时成立；
        历史更长时链尾永远差着窗口前那一段，预计算对请求路径一次都命中不了，而下一轮
        预计算自己报 ``cache_hits``，把这份浪费藏起来。
        """

        offsets = dict.fromkeys(batch_keys, 0)
        if not windows:
            return offsets
        offsets.update(self._cache.bar_counts_before(batch, before_date=windows[0][0]))
        return offsets

    def _changed_refs(
        self,
        refs: list[StockRef],
        formula_ids: tuple[str, ...],
    ) -> list[StockRef]:
        """Keep only instruments whose cache is missing or out of date.

        行情更新往往只动一小部分标的，全市场重算等于把没变的也重写一遍。无从
        判断（返回 None）时按全量处理，宁可多算也不能漏算。
        """

        stale = self._cache.stale_symbols(formula_ids)
        if stale is None:
            return refs
        return [
            ref for ref in refs if (str(ref.market).strip().upper(), str(ref.code).strip()) in stale
        ]

    def _read_one(self, ref: StockRef) -> pd.DataFrame:
        return _prepare_frame(
            self._adapter.read_stock(ref),
            actions=self._corporate_actions(ref),
        )

    def _corporate_actions(self, ref: StockRef) -> tuple[CorporateAction, ...]:
        """取该标的的分红送转事件，按实例缓存一轮。

        预算是逐标的走的，不缓存的话全市场就是 5000 次查询；事件表极小（每股平均
        三十个事件），缓存住整轮 run 的量完全可以接受。适配器没有这个能力时
        （测试用的 FakeAdapter）退化成"无事件"，指标退化为不复权口径。
        """

        reader = getattr(self._adapter, "read_corporate_actions", None)
        if not callable(reader):
            return ()
        key = (ref.market, ref.code)
        if key not in self._action_cache:
            self._action_cache[key] = tuple(reader(ref))
        return self._action_cache[key]

    def _compute_year(
        self,
        frame: pd.DataFrame,
        year_start: date,
        formula_ids: tuple[str, ...],
        minimum_bars: Mapping[str, int],
        abort_check: AbortCheck | None = None,
    ) -> tuple[pd.DataFrame, dict[str, FormulaResult]] | None:
        """Compute one calendar year, keeping only that year's own bars.

        The frame carries `warmup_bars` extra bars before the year so rolling
        indicators are already warmed up on 1 January; those bars are dropped
        again so consecutive years concatenate without double counting.
        """

        prepared = _prepare_frame(frame)
        if prepared.empty:
            return None
        dates = pd.to_datetime(prepared["date"], errors="coerce")
        in_year = dates >= pd.Timestamp(year_start)
        year_bars = int(in_year.sum())
        if year_bars <= 0:
            return None
        eligible = tuple(
            formula_id for formula_id in formula_ids if len(prepared) >= minimum_bars[formula_id]
        )
        if not eligible:
            return None
        results: dict[str, FormulaResult] = {}
        for formula_id in eligible:
            if abort_check is not None and abort_check():
                return None
            definition = self._registry.formula(formula_id)
            computed = definition.calculate(prepared.copy(deep=True))
            results[formula_id] = _tail(computed, year_bars)
        return prepared.loc[in_year].reset_index(drop=True), results

    def _batch_frames(
        self,
        refs: list[StockRef],
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        warmup_bars: int = 0,
    ) -> Mapping[tuple[str, str], pd.DataFrame]:
        reader = getattr(self._adapter, "read_many_stocks", None)
        if reader is None:
            # 适配器不支持批量读取时退回逐个读取，但仍并行——串行 I/O 会把整批
            # 拖到单线程速度。年份过滤随后在 `_compute_year` 里做。
            frames: dict[tuple[str, str], pd.DataFrame] = {}
            with ThreadPoolExecutor(
                max_workers=min(MAX_WORKERS, len(refs)),
                thread_name_prefix="indicator-precompute-read",
            ) as executor:
                futures = {executor.submit(self._read_one, ref): ref for ref in refs}
                for future in as_completed(futures):
                    ref = futures[future]
                    try:
                        frame = future.result()
                    except (OSError, ValueError):
                        logger.warning("读取 %s 行情失败，已跳过", ref.code, exc_info=True)
                        continue
                    if not frame.empty:
                        selected = _restrict_frame_to_window(
                            frame,
                            start_date=start_date,
                            end_date=end_date,
                            warmup_bars=warmup_bars,
                        )
                        if not selected.empty:
                            frames[(ref.market, ref.code)] = selected
            return frames
        # 用签名判断能力，而不是捕获 TypeError：reader 内部真实的类型错误会被
        # 后者误当成“旧签名”，悄悄退化成读全历史（无窗口、无预热），指标值
        # 仍然是合法数字，只是含义变了。
        if _reader_accepts_window(reader):
            combined = reader(
                refs, start_date=start_date, end_date=end_date, warmup_bars=warmup_bars
            )
        else:
            logger.debug("批量行情读取不支持窗口参数，退回全历史读取")
            combined = reader(refs)
        yearly: dict[tuple[str, str], pd.DataFrame] = {}
        if combined.empty:
            return yearly
        for key, group in combined.groupby(["market", "code"], sort=False):
            selected = _restrict_frame_to_window(
                group,
                start_date=start_date,
                end_date=end_date,
                warmup_bars=warmup_bars,
            )
            if not selected.empty:
                yearly[(str(key[0]), str(key[1]))] = selected
        # 批量路径不走 _read_one，指标复权必须在这里单独做。事件一次批量取，避免
        # 全市场 5000+ 只的规模下变成逐标的查询。
        loader = getattr(self._adapter, "load_corporate_actions", None)
        if callable(loader):
            actions = loader(yearly.keys())
            for key, frame in yearly.items():
                yearly[key] = mark_adjusted(frame, actions.get(key, ()))
        return yearly


def _restrict_frame_to_window(
    frame: pd.DataFrame,
    *,
    start_date: date | None,
    end_date: date | None,
    warmup_bars: int,
) -> pd.DataFrame:
    """Keep the requested output interval plus a stable causal warm-up tail."""

    prepared = _prepare_frame(frame)
    if prepared.empty or start_date is None or end_date is None:
        return prepared.reset_index(drop=True)
    dates = pd.to_datetime(prepared["date"], errors="coerce")
    within = (dates >= pd.Timestamp(start_date)) & (dates <= pd.Timestamp(end_date))
    positions = np.flatnonzero(within.to_numpy(dtype=bool, copy=False))
    if positions.size == 0:
        return prepared.iloc[0:0].reset_index(drop=True)
    first = max(0, int(positions[0]) - warmup_bars)
    last = int(positions[-1])
    return prepared.iloc[first : last + 1].reset_index(drop=True)


def _cache_date(value: object) -> date | None:
    if isinstance(value, pd.Timestamp):
        return cast(date, value.date())
    if isinstance(value, date):
        return value
    parsed = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(parsed) else parsed.date()


def _cache_int(value: object) -> int:
    if isinstance(value, (int, np.integer)):
        return int(value)
    if not isinstance(value, str):
        return -1
    try:
        return int(value.strip())
    except (TypeError, ValueError, OverflowError):
        return -1


def _frame_price_basis(frame: pd.DataFrame) -> str:
    if "price_basis" not in frame.columns:
        return DEFAULT_PRICE_BASIS
    values = tuple(frame["price_basis"].dropna().astype(str).unique())
    if len(values) > 1:
        raise ValueError("同一行情序列不能混用多个价格口径")
    return values[0] if values else DEFAULT_PRICE_BASIS


def _year_windows(years: int, end_year: int | None = None) -> list[tuple[date, date]]:
    """Return the `[Jan 1, Dec 31]` windows of the last `years` calendar years.

    `end_year` 把窗口锚在行情上而不是墙上时钟：数据停在 2024 年而今天是 2026
    年时，默认锚点会给出 2022..2026——两个空年份白算，真正存着数据的 2020、
    2021 反而被切掉，而"最近五年"这个说法说的正是数据的最近五年。
    """

    last = end_year if end_year is not None else date.today().year
    if isinstance(last, bool) or not isinstance(last, int) or last < 1:
        raise ValueError("预计算年份锚点必须是正整数")
    return [(date(year, 1, 1), date(year, 12, 31)) for year in range(last - years + 1, last + 1)]


def _tail(result: FormulaResult, length: int) -> FormulaResult:
    """Return the trailing `length` bars of a computed result."""

    if length <= 0 or length >= result.data_length:
        return result
    values = {name: np.asarray(value)[length * -1 :] for name, value in result.values.items()}
    signals = {name: np.asarray(value)[length * -1 :] for name, value in result.signals.items()}
    return FormulaResult.build(
        formula_id=result.formula_id,
        display_name=result.display_name,
        minimum_bars=result.minimum_bars,
        recommended_bars=result.recommended_bars,
        data_length=length,
        values=values,
        signals=signals,
    )


def _frame_bounds(frame: pd.DataFrame) -> tuple[date | None, date | None]:
    """First and last bar date of one yearly segment."""

    if frame.empty:
        return None, None
    dates = pd.to_datetime(frame["date"], errors="coerce")
    head = dates.iloc[0]
    tail = dates.iloc[-1]
    return (
        head.date() if hasattr(head, "date") else None,
        tail.date() if hasattr(tail, "date") else None,
    )


def _prepare_frame(
    frame: pd.DataFrame,
    *,
    actions: Sequence[CorporateAction] = (),
) -> pd.DataFrame:
    prepared = frame.copy(deep=True)
    if prepared.empty:
        return prepared
    validate_market_data(prepared)
    prepared["date"] = pd.to_datetime(prepared["date"], errors="coerce")
    if prepared["date"].isna().any():
        raise ValueError("行情数据包含无效日期")
    prepared = prepared.sort_values("date", kind="stable").reset_index(drop=True)
    if actions:
        # 指标必须算在除权校正后的价格上。raw 序列在除权日留着真实跳空（那是市场
        # 事实），但拿它算 ATR、动量、均线都是假的 —— 浦发银行 2017-05-25 一天
        # 跳空 24%，指标会把它当成暴跌。成交量与成交额是事实量，不参与复权。
        prepared = mark_adjusted(prepared, actions)
    return prepared
