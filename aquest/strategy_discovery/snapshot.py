"""Read-only, memory-mapped market data for repeated strategy evaluations."""

from __future__ import annotations

import gc
import json
import shutil
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import mkdtemp
from typing import cast

import numpy as np

from aquest.formulas.registry import FORMULA_REGISTRY
from aquest.market_data.models import InstrumentBoard, InstrumentType
from aquest.portfolio_backtest.models import (
    SINGLE_SECURITY_RANKING_VALUE,
    PortfolioBacktestConfig,
)
from aquest.portfolio_backtest.service import _StockSeries

from .snapshot_builder import (
    _discovery_snapshot_cache_key as _discovery_snapshot_cache_key,
)
from .snapshot_builder import (
    _snapshot_atr_period as _snapshot_atr_period,
)
from .snapshot_builder import (
    _write_snapshot as _write_snapshot,
)
from .snapshot_builder import (
    build_discovery_snapshot as build_discovery_snapshot,
)
from .snapshot_helpers import (
    _condition_from_dict,
    _context_config_cache_key,
    _date_int,
    _rule_signal_ids,
    _value_ids,
)
from .snapshot_helpers import (
    _condition_to_dict as _condition_to_dict,
)
from .snapshot_helpers import (
    _evaluate_required_mask as _evaluate_required_mask,
)
from .snapshot_helpers import (
    _iter_ref_batches as _iter_ref_batches,
)
from .snapshot_helpers import (
    _open_snapshot_memmap as _open_snapshot_memmap,
)
from .snapshot_helpers import (
    _request_refs as _request_refs,
)
from .snapshot_helpers import (
    _required_rule as _required_rule,
)
from .snapshot_helpers import (
    _snapshot_warmup_bars as _snapshot_warmup_bars,
)
from .snapshot_helpers import (
    _string_tuple as _string_tuple,
)
from .snapshot_helpers import (
    snapshot_window as snapshot_window,
)
from .snapshot_models import (
    _BAR_ARRAY_NAMES as _BAR_ARRAY_NAMES,
)
from .snapshot_models import (
    _SNAPSHOT_VERSION as _SNAPSHOT_VERSION,
)
from .snapshot_models import (
    SNAPSHOT_SYMBOL_BATCH_SIZE as SNAPSHOT_SYMBOL_BATCH_SIZE,
)
from .snapshot_models import (
    SnapshotWindow as SnapshotWindow,
)
from .snapshot_models import (
    _ArrayFormulaResult as _ArrayFormulaResult,
)
from .snapshot_models import (
    _SnapshotBaseSeries,
    _SnapshotSymbol,
)
from .snapshot_series import _SnapshotSeriesMixin


class DiscoverySnapshotCache:
    """One-entry, worker-lifetime cache for immutable discovery snapshots."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._key: str | None = None
        self._path: Path | None = None

    def get_or_build(
        self,
        key: str,
        builder: Callable[[Path], None],
        *,
        before_replace: Callable[[], None] | None = None,
    ) -> tuple[Path, bool]:
        current = self._path
        if key == self._key and current is not None and (current / "manifest.json").is_file():
            return current, True

        # An individual study can retain a pool between searches. Close its
        # workers before removing the snapshot files they have mapped.
        if before_replace is not None:
            before_replace()
        self.invalidate()
        path = Path(mkdtemp(prefix="snapshot-", dir=self.root))
        try:
            builder(path)
        except BaseException:
            shutil.rmtree(path, ignore_errors=True)
            raise
        self._key = key
        self._path = path
        return path, False

    def invalidate(self) -> None:
        path = self._path
        self._path = None
        self._key = None
        if path is not None:
            shutil.rmtree(path, ignore_errors=True)


class DiscoverySnapshot(_SnapshotSeriesMixin):
    """Open a compact snapshot without copying its arrays into each worker."""

    def __init__(
        self,
        root: str | Path,
        *,
        max_cached_symbols: int = 256,
        max_cached_date_indexes: int = 512,
    ) -> None:
        if isinstance(max_cached_symbols, bool) or max_cached_symbols < 1:
            raise ValueError("策略实验标的缓存上限必须大于 0")
        if isinstance(max_cached_date_indexes, bool) or max_cached_date_indexes < 1:
            raise ValueError("策略实验日期索引缓存上限必须大于 0")
        self.root = Path(root)
        manifest = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("version") != _SNAPSHOT_VERSION:
            raise ValueError("策略实验行情快照版本不受支持")
        self.total_candidates = int(manifest["total_candidates"])
        raw_build_metadata = manifest.get("build_metadata")
        self.build_metadata = (
            {str(key): value for key, value in raw_build_metadata.items()}
            if isinstance(raw_build_metadata, Mapping)
            else {}
        )
        self._value_ids = tuple(str(value) for value in manifest["value_ids"])
        self._signal_ids = tuple(str(signal) for signal in manifest["signal_ids"])
        self._value_indexes = {value: index for index, value in enumerate(self._value_ids)}
        self._signal_indexes = {signal: index for index, signal in enumerate(self._signal_ids)}
        self._symbols = tuple(
            _SnapshotSymbol(
                market=str(item["market"]),
                code=str(item["code"]),
                instrument_type=cast(InstrumentType, str(item["instrument_type"])),
                board=cast(InstrumentBoard, str(item["board"])),
                offset=int(item["offset"]),
                length=int(item["length"]),
                data_fingerprint=str(item["data_fingerprint"]),
            )
            for item in manifest["symbols"]
        )
        self._dates = np.load(self.root / "dates.npy", mmap_mode="r", allow_pickle=False)
        self._bars = np.load(self.root / "bars.npy", mmap_mode="r", allow_pickle=False)
        self._values = np.load(self.root / "values.npy", mmap_mode="r", allow_pickle=False)
        self._signals = np.load(self.root / "signals.npy", mmap_mode="r", allow_pickle=False)
        self._required_buy = np.load(
            self.root / "required_buy.npy", mmap_mode="r", allow_pickle=False
        )
        self._required_sell = np.load(
            self.root / "required_sell.npy", mmap_mode="r", allow_pickle=False
        )
        self._required_buy_conditions = tuple(
            _condition_from_dict(item) for item in manifest["required_buy_conditions"]
        )
        self._required_sell_conditions = tuple(
            _condition_from_dict(item) for item in manifest["required_sell_conditions"]
        )
        self._max_cached_symbols = max_cached_symbols
        self._max_cached_date_indexes = max_cached_date_indexes
        self._base_series_cache: OrderedDict[str, _SnapshotBaseSeries] = OrderedDict()
        self._date_index_cache: OrderedDict[tuple[str, int, int], Mapping[int, int]] = OrderedDict()
        self._base_context_cache_hits = 0
        self._candidate_context_cache_key: str | None = None
        self._candidate_context_cache: list[_StockSeries] | None = None
        self._candidate_context_cache_hits = 0

    @property
    def context_cache_metrics(self) -> dict[str, int]:
        return {
            "base_contexts_built": len(self._base_series_cache),
            "base_context_cache_hits": self._base_context_cache_hits,
            "date_index_cache_entries": len(self._date_index_cache),
            "base_context_cache_limit": self._max_cached_symbols,
            "date_index_cache_limit": self._max_cached_date_indexes,
            "candidate_context_cache_hits": self._candidate_context_cache_hits,
        }

    def close(self) -> None:
        """Release mapped files before the temporary directory is removed."""

        self._base_series_cache.clear()
        self._date_index_cache.clear()
        self._candidate_context_cache = None
        self._candidate_context_cache_key = None
        for name in (
            "_dates",
            "_bars",
            "_values",
            "_signals",
            "_required_buy",
            "_required_sell",
        ):
            setattr(self, name, None)
        gc.collect()

    def __enter__(self) -> DiscoverySnapshot:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        self.close()

    def _cached_candidate_contexts(self, cache_key: str | None) -> list[_StockSeries] | None:
        """命中候选上下文缓存时返回；未命中则清空旧窗口缓存。"""

        if cache_key is None:
            return None
        if cache_key == self._candidate_context_cache_key:
            cached = self._candidate_context_cache
            if cached is not None:
                self._candidate_context_cache_hits += 1
                return cached
        # Keep one window per worker. Coarse, medium, and full fidelities
        # use different date windows, so retaining all three can multiply
        # the per-process context memory without helping later stages.
        self._candidate_context_cache_key = None
        self._candidate_context_cache = None
        return None

    def _build_candidate_context(
        self,
        item: _SnapshotSymbol,
        base: _SnapshotBaseSeries,
        config: PortfolioBacktestConfig,
        *,
        left: int,
        right: int,
        value_ids: tuple[str, ...],
        signal_ids: tuple[str, ...],
    ) -> _StockSeries:
        """为单只标的裁剪窗口并构造候选上下文。"""

        assert config.buy_rule is not None
        formula_results = base.formula_results
        buy_mask = self._candidate_mask(
            config.buy_rule,
            self._required_buy_conditions,
            base.buy_required,
            formula_results,
        )
        sell_mask = (
            self._candidate_mask(
                config.sell_rule,
                self._required_sell_conditions,
                base.sell_required,
                formula_results,
            )
            if config.sell_rule is not None
            else np.zeros(item.length, dtype=bool)
        )
        window_dates = np.asarray(base.dates[left:right])
        context_values = {value_id: base.values[value_id][left:right] for value_id in value_ids}
        if config.single_security_mode:
            context_values[SINGLE_SECURITY_RANKING_VALUE] = np.zeros(
                right - left,
                dtype=float,
            )
        context_signals = {
            signal_id: base.signals[signal_id][left:right] for signal_id in signal_ids
        }
        return _StockSeries(
            market=base.market,
            code=base.code,
            instrument_type=base.instrument_type,
            board=base.board,
            dates=np.asarray(window_dates, dtype=np.int64),
            opens=base.opens[left:right],
            highs=base.highs[left:right],
            lows=base.lows[left:right],
            closes=base.closes[left:right],
            atrs=base.atrs[left:right],
            adjusted_closes=(
                base.adjusted_closes[left:right] if base.adjusted_closes is not None else None
            ),
            buy_mask=np.asarray(buy_mask[left:right], dtype=bool),
            sell_mask=np.asarray(sell_mask[left:right], dtype=bool),
            signals=context_signals,
            values=context_values,
            date_to_index=self._date_index(base, left, right),
            data_fingerprint=item.data_fingerprint,
        )

    def contexts_for_config(
        self,
        config: PortfolioBacktestConfig,
        *,
        reuse_candidate_contexts: bool = False,
    ) -> list[_StockSeries]:
        """Build cheap candidate-specific contexts from the shared arrays."""

        if config.formula_text:
            raise ValueError("共享行情快照不支持自定义公式")
        if config.buy_rule is None:
            raise ValueError("买入规则不能为空")
        cache_key = _context_config_cache_key(config) if reuse_candidate_contexts else None
        cached = self._cached_candidate_contexts(cache_key)
        if cached is not None:
            return cached
        value_ids = _value_ids(config)
        signal_ids = _rule_signal_ids(config.buy_rule, config.sell_rule)
        formula_ids = {value_id.split(".", 1)[0] for value_id in value_ids}
        formula_ids.update(
            FORMULA_REGISTRY.signal(signal_id).formula_id for signal_id in signal_ids
        )
        minimum_bars = max(
            FORMULA_REGISTRY.formula(formula_id).minimum_bars for formula_id in formula_ids
        )
        start_index = _date_int(config.start_date) if config.start_date else None
        end_index = _date_int(config.end_date) if config.end_date else None
        contexts: list[_StockSeries] = []
        for item in self._symbols:
            if item.length < minimum_bars:
                continue
            base = self._base_series(item)
            dates = base.dates
            left = int(np.searchsorted(dates, start_index, side="left")) if start_index else 0
            right = (
                int(np.searchsorted(dates, end_index, side="right")) if end_index else item.length
            )
            if left >= right:
                continue
            contexts.append(
                self._build_candidate_context(
                    item,
                    base,
                    config,
                    left=left,
                    right=right,
                    value_ids=value_ids,
                    signal_ids=signal_ids,
                )
            )
        if cache_key is not None:
            self._candidate_context_cache_key = cache_key
            self._candidate_context_cache = contexts
        return contexts
