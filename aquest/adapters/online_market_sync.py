"""Online-backed stock universe discovery and daily-bar synchronization."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import os
import re
import ssl
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from threading import Lock, local
from typing import Any, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, getproxies, proxy_bypass, urlopen
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from aquest.errors import error_reason
from aquest.market_data.adjustment import CorporateAction, compute_factor_ratio
from aquest.market_data.benchmark import BENCHMARK_FETCH_TIMEOUT_SECONDS, BENCHMARK_SYMBOL
from aquest.market_data.classification import classify_board, classify_instrument
from aquest.market_data.models import (
    InstrumentBoard,
    InstrumentRef,
    InstrumentType,
    MarketCode,
)
from aquest.market_data.scope import InstrumentScope
from aquest.market_data.staging import (
    ProviderStagePlan,
    StageTarget,
    StageTargetResult,
    is_throttling_error,
    latest_frame_from_rows,
    serialize_latest_rows,
)
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import HISTORY_START
from aquest.market_data.sync_session import latest_completed_session, range_display_bound

from .baostock_catalog import BaostockCatalogError, fetch_all_securities
from .market_sync import (
    AbortCheck,
    DetailCallback,
    InstrumentDiscoveryReport,
    MarketDataCancelledError,
    MarketSyncConfig,
    MarketSyncReport,
    ProgressCallback,
    _instrument_detail,
    _report_detail,
)

logger = logging.getLogger(__name__)

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_MARKET_CLOSE = (15, 5)
#: 全量下载的起点。与"全历史"预设共用同一个值，免得两处各写一个
#: 字面量后不知不觉跑偏（历史曾因此把 1990-2014 的老数据灌回库里）。
_FULL_HISTORY_START = HISTORY_START
_INCREMENTAL_OVERLAP_DAYS = 10
_MAX_RETRIES = 3
_RETRY_BASE_SECONDS = 0.25
# 证券列表：服务端每页只给 100 条，全量目录要几十个请求，任一页重试耗尽就会
# 让整次同步失败，所以单页按"时间预算 + 上限次数"重试，而不是固定 2~3 次。
_CATALOG_RETRY_SECONDS = 45.0
_CATALOG_MAX_ATTEMPTS = 24
_CATALOG_RETRY_BASE_SECONDS = 1.0
_CATALOG_RETRY_MAX_SECONDS = 4.0
_REQUEST_INTERVAL_SECONDS = 0.15
_STOCK_BOARDS = frozenset({"main", "star", "chinext"})
# 一次 baostock 目录查询要覆盖「起解释器 + TCP 登录 + 约 7.4k 行回传」，正常也要
# 25~70 秒（单根 K 线的 30 秒超时对它太紧）。上游偶发整个会话卡住时子进程会自行
# 换新连接重试几次，这里留出覆盖这些重试的总预算。
_BAOSTOCK_CATALOG_MIN_TIMEOUT = 210.0
# 证券目录的取源顺序。baostock 打头，东财兜底。
_DEFAULT_CATALOG_SOURCES: tuple[str, ...] = ("baostock", "eastmoney")
_EASTMONEY_LIST_URL = "https://82.push2.eastmoney.com/api/qt/clist/get"
# East Money 的 clist 节点各自独立限流：同一时刻有的正常返回、有的直接断开连接。
# 目录请求失败时轮换到下一个节点，避免整次同步因为恰好选中一个被限流的节点而中止。
_EASTMONEY_CATALOG_HOSTS = (
    "82.push2.eastmoney.com",
    "7.push2.eastmoney.com",
    "2.push2.eastmoney.com",
    "88.push2.eastmoney.com",
)
_EASTMONEY_HISTORY_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
_EASTMONEY_SHAREBONUS_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_TENCENT_HISTORY_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
_TENCENT_HISTORY_ALTERNATE_URL = "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get"
_EASTMONEY_PAGE_SIZE = 5_000
# What the server actually returns per page when ``pz`` asks for more.
_EASTMONEY_SERVER_PAGE_CAP = 100
# East Money silently caps ``pz`` at 100 rows per page no matter what we ask for,
# so a full A-share catalog needs hundreds of pages.  The old 100-page ceiling
# truncated the list to whatever the first pages happened to contain.
_MAX_CATALOG_PAGES = 1_000
# 东财目录每页最多 100 条，全市场约 56 页；并发拉取可把目录刷新从数十秒压到几秒。
_CATALOG_FETCH_WORKERS = 8
_EASTMONEY_UT = "bd1d9ddb04089700cf9c27f6f7426281"
_EASTMONEY_HISTORY_UT = "7eea3edcaed734bea9cbfc24409ed989"
_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
_EMPTY_COLUMNS = [
    "date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "bar_status",
]
_EMPTY_RESPONSE_STATUS_ATTR = "selector_empty_response_status"
_VALID_NO_DATA_STATUS = "valid_no_data"

# SH main (t:2) + SH STAR (t:23) + SZ main (t:6) + SZ ChiNext (t:80).  Matches
# ``_STOCK_BOARDS`` (main/star/chinext) server-side; B shares and the Beijing
# exchange - which this project's SH/SZ market model does not cover - stay out.
_EASTMONEY_STOCK_FILTER = "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23"

#: 分红送配明细单页上限。每只股票的历史事件数在 30 条上下（浦发 26 条），
#: 单页 100 条足够覆盖绝大多数标的，个别超出的靠翻页补齐。
_EASTMONEY_SHAREBONUS_PAGE_SIZE = 100
_EASTMONEY_SHAREBONUS_MAX_PAGES = 20


class _BarWriteBuffer:
    """每个同步线程自己攒的写缓冲：攒满 ``flush_size`` 只、或线程收尾时一次写入。

    整批语句的收益随批大小走：1,104 万行的临时库上实测 200 只一批 5.4 ms/只、20 只
    9.4 ms/只、4 只 36.9 ms/只（比逐只 17.9 ms 还贵）。而 8 个线程并发到达的瞬间平均
    只有 4 只，靠合并器凑不出大批；线程内部本来就有连续的一串标的，按 32 只攒一次正好。
    代价是单只可见性从「抓完即写」变成「最多攒 32 只」，同步报表的 written_bars 在冲刷
    时回填。
    """

    def __init__(self, store: Any, *, flush_size: int = 32, provider: str = "eastmoney") -> None:
        self._store = store
        self._flush_size = flush_size
        self._provider = provider
        self._frames: list[pd.DataFrame] = []
        self.written = 0
        self.failed = 0

    def add(self, frame: pd.DataFrame) -> None:
        self._frames.append(frame)
        if len(self._frames) >= self._flush_size:
            self.flush()

    def flush(self) -> None:
        if not self._frames:
            return
        batch, self._frames[:] = self._frames[:], []
        results = None
        for attempt in (1, 2):
            try:
                results = self._store.upsert_online_bars_many(batch, provider=self._provider)
            except Exception:
                logger.exception("批量写入行情失败（第 %s 次）", attempt)
            else:
                break
        if results is None:
            # 写不进去就按失败计，别让一次库抖动把整轮同步判死。
            self.failed += len(batch)
            return
        self.written += sum(written for written, _updated in results)


class OnlineProviderError(RuntimeError):
    """Base error for actionable online provider failures."""


class OnlineProviderUnavailable(OnlineProviderError):
    """Raised when the online provider cannot be initialized."""


class OnlineDataError(OnlineProviderError):
    """Raised when an upstream online response cannot be trusted."""


HttpTransport = Callable[[str, Mapping[str, object], float], object]


class OnlineModule(Protocol):
    __version__: str

    def fetch_instruments(self, *, timeout: float) -> pd.DataFrame: ...

    def fetch_daily_history(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame: ...

    def fetch_tencent_daily_history(
        self,
        market: MarketCode,
        code: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame: ...

    def fetch_corporate_actions(
        self,
        market: MarketCode,
        code: str,
        *,
        prev_close_for: Callable[[date], float | None],
        timeout: float,
    ) -> tuple[list[CorporateAction], list[date]]: ...


OnlineModuleFactory = Callable[[], OnlineModule]
SleepFunction = Callable[[float], None]
OnlineTarget = tuple[MarketCode, str, InstrumentType, InstrumentBoard, str | None]


@dataclass(frozen=True)
class _TargetSelection:
    targets: list[OnlineTarget]
    listed_instruments: int
    filtered_instruments: int
    target_source: str
    fingerprint: str | None = None


@dataclass(frozen=True)
class _BatchReport:
    processed: int
    updated_files: int
    unchanged_files: int
    written_bars: int
    errors: int
    failure_reasons: Mapping[str, int]
    history_sources: Mapping[str, int]


@dataclass(frozen=True)
class _SyncResult:
    written_bars: int = 0
    bar_count: int = 0
    range_start: str | None = None
    range_end: str | None = None
    retries: int = 0
    history_source: str = "eastmoney"
    bar_provider: str = "unknown"


@dataclass(frozen=True)
class _ExistingBars:
    """Bounded latest rows plus persisted coverage metadata for one target."""

    latest: pd.DataFrame
    first_date: date | None = None
    last_date: date | None = None
    bar_count: int = 0


@dataclass(frozen=True)
class _FetchedTarget:
    frame: pd.DataFrame
    retries: int
    history_source: str


class _RateLimiter:
    def __init__(self, interval_seconds: float, sleep: SleepFunction) -> None:
        self._interval_seconds = interval_seconds
        self._sleep = sleep
        self._lock = Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next_allowed - now)
            self._next_allowed = max(now, self._next_allowed) + self._interval_seconds
        if delay > 0:
            self._sleep(delay)


_SSL_CONTEXT_LOCK = Lock()
_SSL_CONTEXT: ssl.SSLContext | None = None
_CA_BUNDLE_CANDIDATES: tuple[str, ...] = (
    "/etc/ssl/cert.pem",
    "/private/etc/ssl/cert.pem",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/certs/ca-certificates.crt",
)


def _ssl_context() -> ssl.SSLContext:
    """返回用于行情 HTTPS 请求的证书校验上下文。

    PyInstaller 冻结后的 OpenSSL 在 macOS 上可能找不到系统 CA 证书，导致所有
    在线行情请求报 ``CERTIFICATE_VERIFY_FAILED``。默认上下文没有加载到任何 CA
    时，显式回退到常见系统证书文件路径。

    Returns:
        已完成证书配置的 SSLContext。
    """
    global _SSL_CONTEXT
    with _SSL_CONTEXT_LOCK:
        if _SSL_CONTEXT is not None:
            return _SSL_CONTEXT
        context = ssl.create_default_context()
        if context.cert_store_stats().get("x509_ca", 0) == 0:
            candidates: list[str] = []
            env_file = os.environ.get("SSL_CERT_FILE")
            if env_file:
                candidates.append(env_file)
            default_file = ssl.get_default_verify_paths().cafile
            if default_file:
                candidates.append(default_file)
            candidates.extend(_CA_BUNDLE_CANDIDATES)
            for candidate in dict.fromkeys(candidates):
                if not os.path.isfile(candidate):
                    continue
                try:
                    fallback = ssl.create_default_context(cafile=candidate)
                except (OSError, ssl.SSLError):
                    continue
                if fallback.cert_store_stats().get("x509_ca", 0) > 0:
                    context = fallback
                    break
        _SSL_CONTEXT = context
        return context


def _http_transport(url: str, params: Mapping[str, object], timeout: float) -> object:
    query = urlencode({key: str(value) for key, value in params.items()})
    request = Request(
        f"{url}?{query}",
        headers={
            "Accept": "application/json,text/plain,*/*",
            "Referer": "https://quote.eastmoney.com/",
            "User-Agent": _USER_AGENT,
        },
    )
    host = urlsplit(url).hostname or "未知主机"
    try:
        with urlopen(request, timeout=timeout, context=_ssl_context()) as response:
            return response.read()
    except HTTPError as exc:
        raise OnlineProviderError(f"在线行情请求失败（{host}）: HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        proxy_configured = bool(getproxies().get(urlsplit(url).scheme))
        proxy_mode = "使用代理" if proxy_configured and not proxy_bypass(host) else "直连"
        raise OnlineProviderError(
            f"在线行情网络请求失败（{host}，{proxy_mode}，超时上限 {timeout:g} 秒）: {exc}"
        ) from exc


def _reject_failed_payload(payload: Mapping[str, object]) -> Mapping[str, object]:
    """Reject East Money's soft failures (HTTP 200 with ``rc != 0``).

    Throttling and provider-side errors come back as ``{"rc": 102, "data": null}``
    rather than a failing status code.  Treating that as "no rows" makes a broken
    security list look like an empty market: the sync then finishes "successfully"
    with zero targets, zero bars and zero errors, which is indistinguishable from
    a genuinely up-to-date store.
    """

    raw = payload.get("rc")
    if raw is None or isinstance(raw, bool):
        return payload
    if not isinstance(raw, (int, float, str, bytes, bytearray)):
        return payload
    try:
        code = int(raw)
    except (TypeError, ValueError):
        return payload
    if code != 0:
        raise OnlineProviderError(f"在线行情接口返回错误码 rc={code}")
    return payload


def _mapping_payload(value: object) -> Mapping[str, object]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            value = bytes(value).decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise OnlineDataError("在线行情响应不是有效 UTF-8") from exc
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise OnlineDataError("在线行情响应为空")
        if not text.startswith("{") and "=" in text:
            text = text.split("=", 1)[1].strip().rstrip(";")
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise OnlineDataError("在线行情响应不是有效 JSON") from exc
        if isinstance(decoded, Mapping):
            return decoded
    raise OnlineDataError("在线行情响应格式无效")


def _catalog_url_candidates(url: str) -> list[str]:
    """Return the given catalog URL followed by the same path on peer hosts."""

    split = urlsplit(url)
    hosts: list[str] = [split.netloc]
    hosts.extend(host for host in _EASTMONEY_CATALOG_HOSTS if host != split.netloc)
    return [
        urlunsplit((split.scheme, host, split.path, split.query, split.fragment)) for host in hosts
    ]


def _check_cancelled(abort_check: AbortCheck | None) -> None:
    if abort_check is not None and abort_check():
        raise MarketDataCancelledError("行情同步已取消")


def _fetch_instruments(
    module: object,
    *,
    timeout: float,
    abort_check: AbortCheck | None,
) -> pd.DataFrame:
    """Pass cancellation only to compatible providers, without masking errors."""

    fetch = getattr(module, "fetch_instruments")
    if abort_check is not None:
        try:
            signature_parameters = inspect.signature(fetch).parameters
        except (TypeError, ValueError):
            supports_abort = False
        else:
            supports_abort = any(
                parameter.name == "abort_check" or parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in signature_parameters.values()
            )
        if supports_abort:
            return fetch(timeout=timeout, abort_check=abort_check)
    return fetch(timeout=timeout)


def _should_fetch_next_page(total: int, fetched: int, page_rows: int, page_size: int) -> bool:
    """Whether the catalog has more pages after the one just fetched.

    The server caps a page at 100 rows even when a larger ``pz`` was requested,
    so "page shorter than requested" no longer means "last page".  Trust the
    reported ``total`` whenever it is available and fall back to the page-size
    heuristic only when the provider omits it.

    The fallback compares against the *server* cap rather than the requested
    page size: asking for 5000 and receiving 100 is a full page as far as the
    provider is concerned, and comparing 100 against 5000 would stop after the
    first page and report a complete-looking catalog of 100 instruments.
    """

    if total > 0:
        return fetched < total
    return page_rows >= min(page_size, _EASTMONEY_SERVER_PAGE_CAP)


def _mapping_value(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _valid_empty_frame(columns: Sequence[str]) -> pd.DataFrame:
    """Build an empty frame only when the provider explicitly confirmed no rows."""

    frame = pd.DataFrame(columns=list(columns))
    frame.attrs[_EMPTY_RESPONSE_STATUS_ATTR] = _VALID_NO_DATA_STATUS
    return frame


def _is_valid_no_data(frame: pd.DataFrame) -> bool:
    status = frame.attrs.get(_EMPTY_RESPONSE_STATUS_ATTR)
    return isinstance(status, str) and status == _VALID_NO_DATA_STATUS


def _mapping_rows(value: object) -> list[Mapping[str, object]]:
    if isinstance(value, Mapping):
        return [row for row in value.values() if isinstance(row, Mapping)]
    if isinstance(value, (list, tuple)):
        return [row for row in value if isinstance(row, Mapping)]
    return []


def _number(value: object, default: float = 0.0) -> float:
    """宽松取数：eastmoney 的比例字段常是 ``null`` 或字符串。"""

    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(cast(float, value))
    except (TypeError, ValueError):
        return default
    return parsed if np.isfinite(parsed) else default


def _parse_sharebonus_rows(
    rows: Sequence[Mapping[str, object]],
) -> list[tuple[date, float, float, str]]:
    """从分红送配响应里解出 ``(除权日, 每股股本扩张倍数, 每股派息, 类型)``。

    字段口径实测自 eastmoney ``RPT_SHAREBONUS_DET``（用 600000 逐条比对过 6 个
    历史除权跳空日，全部吻合）：

    - ``BONUS_RATIO`` 是**每 10 股**送股数，10 送 3 记 3
    - ``IT_RATIO`` 是**每 10 股**转增数，10 转 5 记 5
    - ``PRETAX_BONUS_RMB`` 是**每 10 股**税前派息（元），10 派 4.2 元记 4.2

    这里统一折算成每股口径。

    只保留 ``ASSIGN_PROGRESS`` 含"实施"的记录：预案、股东大会通过但未实施的都
    可能被撤回或调整，写进事件表就是一条错数据 —— 而错因子会静默污染全部历史
    指标，比缺一条事件危险得多。

    这个接口**不含配股与回购注销**（响应里没有配股价字段）。2015 年之后配股极少，
    残留影响有限，但校验工具要能报出来。
    """

    parsed: list[tuple[date, float, float, str]] = []
    for item in rows:
        if "实施" not in str(item.get("ASSIGN_PROGRESS") or ""):
            continue
        raw_date = str(item.get("EX_DIVIDEND_DATE") or "").strip()
        if len(raw_date) < 10:
            continue
        try:
            ex_date = date.fromisoformat(raw_date[:10])
        except ValueError:
            continue
        share_ratio = (_number(item.get("BONUS_RATIO")) + _number(item.get("IT_RATIO"))) / 10.0
        cash_per_share = _number(item.get("PRETAX_BONUS_RMB")) / 10.0
        if share_ratio <= 0 and cash_per_share <= 0:
            continue
        if share_ratio > 0 and cash_per_share > 0:
            action_type = "mixed"
        elif share_ratio > 0:
            action_type = "bonus"
        else:
            action_type = "dividend"
        parsed.append((ex_date, share_ratio, cash_per_share, action_type))
    return parsed


def _nonnegative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, bytes, bytearray)):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _parse_compact_date(value: str) -> date:
    try:
        return datetime.strptime(value.replace("-", ""), "%Y%m%d").date()
    except ValueError as exc:
        raise OnlineDataError(f"在线行情日期格式无效: {value}") from exc


def _tencent_reports_shares(market: MarketCode, code: str) -> bool:
    """Whether Tencent reports volume in shares instead of lots.

    Verified against Sina's share-denominated feed on 2026-09-17: every board
    (main, SME, ChiNext, ETF, index) answers in lots of 100, while the STAR
    Market comes back as raw shares.

    STAR is not just 688: 689 is the CDR/red-chip segment of the same board and
    also answers in shares (verified on 2026-09-18 with sh689009, where
    ``amount / volume`` lands on the close price rather than a hundred times
    it). Treating 689 as lots inflated its volume a hundredfold.
    """

    return market == "SH" and code.startswith(("688", "689"))


class OnlineMarketClient:
    """Small project-owned HTTP client for the online stock data we require."""

    __version__ = "builtin-http-1"

    def __init__(
        self,
        transport: HttpTransport | None = None,
        *,
        page_size: int = _EASTMONEY_PAGE_SIZE,
        sleep: SleepFunction = time.sleep,
    ) -> None:
        if not 1 <= page_size <= _EASTMONEY_PAGE_SIZE:
            raise ValueError("在线证券列表分页大小必须在 1 到 5000 之间")
        self._tencent_history_url = _TENCENT_HISTORY_URL
        self._transport = transport or _http_transport
        self._page_size = page_size
        self._sleep = sleep

    def fetch_instruments(
        self,
        *,
        timeout: float,
        abort_check: AbortCheck | None = None,
    ) -> pd.DataFrame:
        """Fetch the SH/SZ A-share list from the public quote list endpoint.

        The filter is narrowed server-side to the boards this project serves
        (SH main/star, SZ main/ChiNext) instead of pulling every SH/SZ security
        (``m:0,m:1`` is ~59k rows including bonds, funds and indices that the
        board filter discards afterwards).  East Money hard-caps a page at 100
        rows regardless of ``pz``, so the unfiltered form costs ~590 requests;
        the narrowed one is ~56.

        服务端返回 ``total`` 且首页是满页时，剩余页并发拉取；否则按原顺序逐页拉取，
        兼容不返回总数的上游响应。
        """

        page = 1
        rows: list[Mapping[str, object]] = []
        total = 0
        while page <= _MAX_CATALOG_PAGES:
            page_rows, page_total = self._fetch_catalog_page(
                page, timeout, abort_check=abort_check, host_offset=page - 1
            )
            if not page_rows:
                break
            rows.extend(page_rows)
            if page_total:
                total = page_total
            if page == 1 and total > len(rows):
                capacity = min(self._page_size, _EASTMONEY_SERVER_PAGE_CAP)
                if len(page_rows) >= capacity:
                    page_count = min(
                        math.ceil(total / capacity),
                        _MAX_CATALOG_PAGES,
                    )
                    if page_count > 1:
                        rows.extend(
                            self._fetch_catalog_pages(
                                range(2, page_count + 1),
                                timeout,
                                abort_check=abort_check,
                            )
                        )
                        break
            if not _should_fetch_next_page(total, len(rows), len(page_rows), self._page_size):
                break
            page += 1
        # Stopping on an empty page or on the page-size heuristic is a guess.
        # When the server told us how many rows exist, hold it to that: a
        # truncated catalog silently yields a study over a handful of stocks
        # with no error anywhere, which is far harder to notice than a failure.
        if total and len(rows) < total:
            raise OnlineDataError(
                f"在线证券列表不完整：服务端声明 {total} 条，实际只取到 {len(rows)} 条"
            )
        return pd.DataFrame(
            [{"代码": row.get("f12"), "名称": row.get("f14")} for row in rows],
            columns=["代码", "名称"],
        )

    def _catalog_page_params(self, page: int) -> dict[str, object]:
        """构造东财目录单页请求参数。"""

        return {
            "pn": str(page),
            "pz": str(self._page_size),
            "po": "1",
            "np": "1",
            "ut": _EASTMONEY_UT,
            "fltt": "2",
            "invt": "2",
            "fid": "f12",
            "fs": _EASTMONEY_STOCK_FILTER,
            "fields": "f12,f14",
        }

    def _fetch_catalog_page(
        self,
        page: int,
        timeout: float,
        *,
        abort_check: AbortCheck | None = None,
        host_offset: int = 0,
    ) -> tuple[list[Mapping[str, object]], int]:
        """拉取一页证券目录，返回该页行与服务端声明的总数。"""

        _check_cancelled(abort_check)
        payload = self._request_catalog(
            _EASTMONEY_LIST_URL,
            self._catalog_page_params(page),
            timeout,
            abort_check=abort_check,
            host_offset=host_offset,
        )
        _check_cancelled(abort_check)
        data = _mapping_value(payload.get("data"))
        return _mapping_rows(data.get("diff")), _nonnegative_int(data.get("total"))

    def _fetch_catalog_pages(
        self,
        pages: range,
        timeout: float,
        *,
        abort_check: AbortCheck | None = None,
    ) -> list[Mapping[str, object]]:
        """并发拉取剩余目录页，按页码顺序合并结果。"""

        page_numbers = list(pages)
        if not page_numbers:
            return []
        if len(page_numbers) == 1:
            page = page_numbers[0]
            page_rows, _ = self._fetch_catalog_page(
                page, timeout, abort_check=abort_check, host_offset=page - 1
            )
            return page_rows

        results: dict[int, list[Mapping[str, object]]] = {}
        workers = min(_CATALOG_FETCH_WORKERS, len(page_numbers))
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="eastmoney-catalog"
        ) as executor:
            futures = {
                executor.submit(
                    self._fetch_catalog_page,
                    page,
                    timeout,
                    abort_check=abort_check,
                    host_offset=page - 1,
                ): page
                for page in page_numbers
            }
            try:
                for future in as_completed(futures):
                    results[futures[future]] = future.result()[0]
            except BaseException:
                for future in futures:
                    future.cancel()
                raise
        merged: list[Mapping[str, object]] = []
        for page in page_numbers:
            merged.extend(results.get(page, []))
        return merged

    def fetch_trading_calendar(
        self,
        start_date: date,
        end_date: date,
        *,
        timeout: float,
    ) -> tuple[date, ...]:
        """Read observed mainland sessions from the SSE Composite daily series."""

        if start_date > end_date:
            raise ValueError("交易日历开始日期不能晚于结束日期")
        try:
            return self._fetch_eastmoney_calendar(start_date, end_date, timeout=timeout)
        except OnlineProviderError as eastmoney_error:
            try:
                frame = self.fetch_tencent_benchmark_history(
                    "000001",
                    start_date.strftime("%Y%m%d"),
                    end_date.strftime("%Y%m%d"),
                    timeout=timeout,
                )
                dates = tuple(sorted(set(frame["date"].dt.date)))
                if dates:
                    return dates
                raise OnlineDataError("Tencent 上证指数未返回有效交易日")
            except OnlineProviderError as tencent_error:
                raise OnlineProviderError(
                    f"交易日历获取失败（东方财富：{eastmoney_error}；腾讯：{tencent_error}）"
                ) from tencent_error

    def _fetch_eastmoney_calendar(
        self, start_date: date, end_date: date, *, timeout: float
    ) -> tuple[date, ...]:
        payload = self._request(
            _EASTMONEY_HISTORY_URL,
            {
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
                "ut": _EASTMONEY_HISTORY_UT,
                "klt": "101",
                "fqt": "0",
                "secid": "1.000001",
                "beg": start_date.strftime("%Y%m%d"),
                "end": end_date.strftime("%Y%m%d"),
                "lmt": "1000",
            },
            timeout,
        )
        data = _mapping_value(payload.get("data"))
        raw_klines = data.get("klines")
        if not isinstance(raw_klines, (list, tuple)):
            raise OnlineDataError("East Money 指数日线响应缺少交易日列表")
        dates: set[date] = set()
        for raw in raw_klines:
            if not isinstance(raw, str):
                continue
            parsed = pd.to_datetime(raw.split(",", 1)[0], errors="coerce")
            if pd.notna(parsed):
                trading_date = parsed.date()
                if start_date <= trading_date <= end_date:
                    dates.add(trading_date)
        if not dates:
            raise OnlineDataError("East Money 指数日线未返回有效交易日")
        return tuple(sorted(dates))

    def fetch_corporate_actions(
        self,
        market: MarketCode,
        code: str,
        *,
        prev_close_for: Callable[[date], float | None],
        timeout: float,
    ) -> tuple[list[CorporateAction], list[date]]:
        """拉取分红送转明细，并用**本地**前收盘价算好每条事件的因子增量。

        ``prev_close_for`` 必须由调用方从本地行情提供：因子是用除权前收盘价算的，
        拿 provider 的价格当基准等于把复权锚在另一个数据源上，raw 与复权就再也
        对不上。

        返回 ``(可写入事件, 算不出因子被丢弃的除权日)``。第二条不是可以忽略的
        细节 —— 丢掉一条事件会在那个除权日留下一处价格跳空，污染该指标，调用方
        必须能看见并报出来，不能静默丢掉。
        """

        normalized_symbol = _clean_code(code)
        if normalized_symbol is None:
            raise OnlineDataError(f"股票代码无效: {code}")
        rows: list[Mapping[str, object]] = []
        page = 1
        pages = 1
        while page <= pages and page <= _EASTMONEY_SHAREBONUS_MAX_PAGES:
            payload = self._request(
                _EASTMONEY_SHAREBONUS_URL,
                {
                    "reportName": "RPT_SHAREBONUS_DET",
                    "columns": "ALL",
                    "filter": f'(SECURITY_CODE="{normalized_symbol}")',
                    "pageNumber": page,
                    "pageSize": _EASTMONEY_SHAREBONUS_PAGE_SIZE,
                    "sortColumns": "EX_DIVIDEND_DATE",
                    "sortTypes": -1,
                    "source": "WEB",
                    "client": "WEB",
                },
                timeout,
            )
            result = _mapping_value(_mapping_value(payload.get("result")))
            page_rows = _mapping_rows(result.get("data"))
            if not page_rows:
                break
            rows.extend(page_rows)
            pages = int(_number(result.get("pages"), 1.0)) or 1
            page += 1

        actions: list[CorporateAction] = []
        skipped: list[date] = []
        for ex_date, share_ratio, cash_per_share, action_type in _parse_sharebonus_rows(rows):
            prev_close = prev_close_for(ex_date)
            if prev_close is None or prev_close <= 0:
                skipped.append(ex_date)
                continue
            try:
                factor_ratio = compute_factor_ratio(
                    prev_close=prev_close,
                    share_ratio=share_ratio,
                    cash_per_share=cash_per_share,
                )
            except ValueError:
                skipped.append(ex_date)
                continue
            actions.append(
                CorporateAction(
                    market=str(market),
                    code=normalized_symbol,
                    ex_date=ex_date,
                    share_ratio=share_ratio,
                    cash_per_share=cash_per_share,
                    factor_ratio=factor_ratio,
                    action_type=action_type,
                )
            )
        return actions, skipped

    def fetch_daily_history(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        """Fetch unadjusted (raw) daily bars from East Money."""

        normalized_symbol = _clean_code(symbol)
        if normalized_symbol is None:
            raise OnlineDataError(f"股票代码无效: {symbol}")
        market = _market_for_stock_code(normalized_symbol)
        market_code = "1" if (market or "SZ") == "SH" else "0"
        payload = self._request(
            _EASTMONEY_HISTORY_URL,
            {
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f116",
                "ut": _EASTMONEY_HISTORY_UT,
                "klt": "101",
                # fqt=0 取不复权价。复权价不能当数据源：后复权因子从上市首日累乘，
                # 每发生一次分红除权，全部历史 bar 都会跟着变；前复权是反方向漂移，
                # 同样无法与本项目的 10 天增量回补共存 —— 历史段会停留在"当年下载时
                # 的基准"，和近期段拼出两个不同基准，累计收益直接算错（用户先前用
                # 前复权时浦发银行整段显示负收益就是这个机制）。
                # 除权跳空由 market_data.adjustment 在计算期按分红送转事件消除。
                "fqt": "0",
                "secid": f"{market_code}.{normalized_symbol}",
                "beg": start_date,
                "end": end_date,
            },
            timeout,
        )
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise OnlineDataError("East Money 日线响应缺少有效 data 对象")
        raw_klines = data.get("klines")
        if raw_klines is None:
            raise OnlineDataError("East Money 日线响应缺少 klines")
        if not isinstance(raw_klines, (list, tuple)):
            raise OnlineDataError("East Money 日线响应缺少有效 klines 列表")
        columns = [
            "日期",
            "开盘",
            "收盘",
            "最高",
            "最低",
            "成交量",
            "成交额",
            "换手率",
        ]
        if not raw_klines:
            return _valid_empty_frame(columns)
        if any(not isinstance(item, str) or not item.strip() for item in raw_klines):
            raise OnlineDataError("East Money 日线响应包含格式无效的 kline")
        rows = [item.split(",") for item in raw_klines]
        if any(len(row) < 11 for row in rows):
            raise OnlineDataError("East Money 日线响应字段数量不足")
        frame = pd.DataFrame(
            [row[:11] for row in rows],
            columns=[
                "日期",
                "开盘",
                "收盘",
                "最高",
                "最低",
                "成交量",
                "成交额",
                "振幅",
                "涨跌幅",
                "涨跌额",
                "换手率",
            ],
        )
        frame["日期"] = pd.to_datetime(frame["日期"], errors="coerce")
        for column in ("开盘", "收盘", "最高", "最低", "成交量", "成交额", "换手率"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        if frame["日期"].isna().any() or frame[columns[1:]].isna().any().any():
            raise OnlineDataError("East Money 日线响应包含无效日期或数值")
        return frame[columns]

    def fetch_benchmark_history(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        """Fetch forward-adjusted (前复权) daily closes for the SH benchmark ETF.

        日期与 ``fetch_daily_history`` 一样用紧凑的 ``YYYYMMDD``；东财的 ETF
        kline 接口对带横线的日期会返回空列表。

        前复权按最新除权基准重算，只适合整段全量覆盖；不要拿它和个股的
        不复权日线混存，两者的历史基准不同。
        """

        normalized_symbol = _clean_code(symbol)
        if normalized_symbol is None:
            raise OnlineDataError(f"基准代码无效: {symbol}")
        payload = self._request(
            _EASTMONEY_HISTORY_URL,
            {
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
                "ut": _EASTMONEY_HISTORY_UT,
                "klt": "101",
                "fqt": "1",
                "secid": f"1.{normalized_symbol}",
                "beg": start_date,
                "end": end_date,
            },
            timeout,
        )
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise OnlineDataError("基准行情响应缺少有效 data 对象")
        raw_klines = data.get("klines")
        if not isinstance(raw_klines, (list, tuple)):
            raise OnlineDataError("基准行情响应缺少有效 klines 列表")
        if not raw_klines:
            return pd.DataFrame(
                {"date": pd.Series(dtype="datetime64[ns]"), "close": pd.Series(dtype="float64")}
            )
        rows: list[tuple[pd.Timestamp, float]] = []
        for item in raw_klines:
            if not isinstance(item, str):
                raise OnlineDataError("基准行情响应包含格式无效的 kline")
            parts = item.split(",")
            if len(parts) < 3:
                raise OnlineDataError("基准行情响应字段数量不足")
            day = pd.to_datetime(parts[0], errors="coerce")
            close = pd.to_numeric(parts[2], errors="coerce")
            if pd.isna(day) or pd.isna(close):
                raise OnlineDataError("基准行情响应包含无效日期或数值")
            rows.append((day, float(close)))
        return pd.DataFrame(rows, columns=["date", "close"])

    def fetch_tencent_benchmark_history(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        """Fetch forward-adjusted ETF daily closes from Tencent (按年分页)。

        东财的 ETF kline 接口会间歇性断连；腾讯的复权日线接口稳定可用。
        两条都是前复权、按最新除权基准重算，只适合整段全量覆盖。
        """

        normalized_symbol = _clean_code(symbol)
        if normalized_symbol is None:
            raise OnlineDataError(f"基准代码无效: {symbol}")
        start = _parse_compact_date(start_date)
        end = _parse_compact_date(end_date)
        etf_symbol = f"sh{normalized_symbol}"
        rows: list[tuple[pd.Timestamp, float]] = []
        for year in range(start.year, end.year + 1):
            payload = self._request_tencent_history(
                {
                    "_var": f"kline_day{year}",
                    "param": f"{etf_symbol},day,{year}-01-01,{year + 1}-12-31,640,qfq",
                    "r": "0.8205512681390605",
                },
                timeout,
            )
            data = payload.get("data")
            if not isinstance(data, Mapping):
                raise OnlineDataError("Tencent 基准线响应缺少有效 data 对象")
            symbol_data = data.get(etf_symbol)
            if not isinstance(symbol_data, Mapping):
                raise OnlineDataError(f"Tencent 基准线响应缺少 {etf_symbol} 数据对象")
            # 复权类型跟响应 key 走：qfq 返回 qfqday，没有除权事件的品种退回 day。
            raw_rows = symbol_data.get("qfqday") or symbol_data.get("day")
            if not isinstance(raw_rows, (list, tuple)):
                raise OnlineDataError(f"Tencent 基准线响应缺少有效 {etf_symbol}.qfqday 列表")
            for row in raw_rows:
                if not isinstance(row, (list, tuple)) or len(row) < 3:
                    raise OnlineDataError("Tencent 基准线响应包含格式无效的日线行")
                day = pd.to_datetime(row[0], errors="coerce")
                close = pd.to_numeric(row[2], errors="coerce")
                if pd.isna(day) or pd.isna(close):
                    raise OnlineDataError("Tencent 基准线响应包含无效日期或数值")
                rows.append((day, float(close)))
        if not rows:
            return pd.DataFrame(
                {"date": pd.Series(dtype="datetime64[ns]"), "close": pd.Series(dtype="float64")}
            )
        frame = pd.DataFrame(rows, columns=["date", "close"])
        frame = frame.loc[(frame["date"].dt.date >= start) & (frame["date"].dt.date <= end)]
        return frame.reset_index(drop=True)

    def fetch_tencent_daily_history(
        self,
        market: MarketCode,
        code: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        """Fetch unadjusted (raw) daily bars from Tencent's year-bounded endpoint."""

        start = _parse_compact_date(start_date)
        end = _parse_compact_date(end_date)
        symbol = f"{market.lower()}{code}"
        parts: list[pd.DataFrame] = []
        for year in range(start.year, end.year + 1):
            payload = self._request_tencent_history(
                {
                    "_var": f"kline_day{year}",
                    # param 第 6 段是复权类型，留空即不复权。复权价不能当数据源：
                    # 它把历次除权累积进价格，每发生一次分红除权全部历史 bar 都会变，
                    # 和本项目的增量回补机制根本不兼容（详见 fetch_daily_history）。
                    "param": f"{symbol},day,{year}-01-01,{year + 1}-12-31,640,",
                    "r": "0.8205512681390605",
                },
                timeout,
            )
            data = payload.get("data")
            if not isinstance(data, Mapping):
                raise OnlineDataError("Tencent 日线响应缺少有效 data 对象")
            symbol_value = data.get(symbol)
            if not isinstance(symbol_value, Mapping):
                raise OnlineDataError(f"Tencent 日线响应缺少 {symbol} 数据对象")
            symbol_data = symbol_value
            # 腾讯响应的数据 key 跟随复权类型：留空（不复权）返回 day，hfq 返回 hfqday。
            raw_rows = symbol_data.get("day")
            if not isinstance(raw_rows, (list, tuple)):
                raise OnlineDataError(f"Tencent 日线响应缺少有效 {symbol}.day 列表")
            if any(not isinstance(row, (list, tuple)) or len(row) < 9 for row in raw_rows):
                raise OnlineDataError("Tencent 日线响应包含格式无效的 day 行")
            rows = list(raw_rows)
            if not rows:
                continue
            parts.append(
                pd.DataFrame(
                    [
                        [
                            row[0],
                            row[1],
                            row[2],
                            row[3],
                            row[4],
                            row[5],
                            row[7],
                            row[8],
                        ]
                        for row in rows
                    ],
                    columns=[
                        "date",
                        "open",
                        "close",
                        "high",
                        "low",
                        "volume",
                        "turnover",
                        "amount",
                    ],
                )
            )
        if not parts:
            return _valid_empty_frame(
                ["date", "open", "close", "high", "low", "volume", "turnover", "amount"]
            )
        frame = pd.concat(parts, ignore_index=True)
        dates = pd.to_datetime(frame["date"], errors="coerce")
        for column in ("open", "close", "high", "low", "volume", "turnover", "amount"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        if (
            dates.isna().any()
            or frame[["open", "close", "high", "low", "volume", "turnover", "amount"]]
            .isna()
            .any()
            .any()
        ):
            raise OnlineDataError("Tencent 日线响应包含无效日期或数值")
        # 成交量以"手"入库（与东财 f56 的口径一致）。
        # 腾讯对科创板（688/689）直接给"股"，其余品种（含 ETF 和指数）给的就是
        # "手"，所以只有科创板需要换算，方向是股 → 手。成交额一律是万元、换手率
        # 一律是百分数，这两项跟板块无关。旧实现把三者绑在同一个前缀判断里，于是
        # 被 "sz000" 误伤的深市主板成交量少算 100 倍，科创板与指数的成交额少算
        # 1 万倍。
        if _tencent_reports_shares(market, code):
            frame["volume"] = frame["volume"] / 100
        frame["turnover"] = frame["turnover"] / 100
        frame["amount"] = frame["amount"] * 10_000
        frame["date"] = dates.dt.date
        frame = frame.loc[(dates.dt.date >= start) & (dates.dt.date <= end)]
        frame = frame.reset_index(drop=True)
        if frame.empty:
            frame.attrs[_EMPTY_RESPONSE_STATUS_ATTR] = _VALID_NO_DATA_STATUS
        return frame

    def _request_tencent_history(
        self, params: Mapping[str, object], timeout: float
    ) -> Mapping[str, object]:
        preferred_url = self._tencent_history_url
        alternate_url = (
            _TENCENT_HISTORY_ALTERNATE_URL
            if preferred_url == _TENCENT_HISTORY_URL
            else _TENCENT_HISTORY_URL
        )
        try:
            return self._request(preferred_url, params, timeout)
        except OnlineProviderError as primary_error:
            if is_throttling_error(primary_error):
                raise
            try:
                payload = self._request(alternate_url, params, timeout)
            except OnlineProviderError as alternate_error:
                raise OnlineProviderError(
                    f"Tencent 两个日线入口均不可用：{primary_error}；{alternate_error}"
                ) from alternate_error
            self._tencent_history_url = alternate_url
            return payload

    def _request(
        self,
        url: str,
        params: Mapping[str, object],
        timeout: float,
    ) -> Mapping[str, object]:
        if timeout <= 0:
            raise ValueError("在线行情请求超时时间必须大于 0")
        return _reject_failed_payload(_mapping_payload(self._transport(url, params, timeout)))

    def _request_catalog(
        self,
        url: str,
        params: Mapping[str, object],
        timeout: float,
        *,
        abort_check: AbortCheck | None = None,
        host_offset: int = 0,
    ) -> Mapping[str, object]:
        """Fetch one catalog page, retrying provider-side failures across hosts.

        East Money answers throttling two different ways: HTTP 200 with
        ``rc != 0`` / ``data: null`` (now rejected by ``_reject_failed_payload``)
        and a plain dropped connection.  Either one used to surface as an empty
        security list, which made the sync report a clean success with zero
        targets.

        Throttling is tracked per host, and one ``push2`` node being closed does
        not mean the others are, so each retry rotates to the next candidate
        host.

        A full catalog is dozens of pages and every page has to succeed, so a
        fixed small attempt count is not enough: at a 50% per-request failure
        rate five attempts leave roughly a one-in-five chance that *some* page
        gives up and aborts the whole run.  Each page therefore retries until a
        time budget is spent instead of a fixed number of tries.
        """

        candidates = _catalog_url_candidates(url)
        deadline = time.monotonic() + _CATALOG_RETRY_SECONDS
        last_error: OnlineProviderError | None = None
        attempt = 0
        while True:
            _check_cancelled(abort_check)
            candidate = candidates[(attempt + host_offset) % len(candidates)]
            try:
                # 预算是硬上限：单次请求最多用掉剩余时间，不能拿 150 秒的默认
                # 超时把 45 秒的目录重试预算整个跳过。
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                response = self._request(candidate, params, min(timeout, max(1.0, remaining)))
                _check_cancelled(abort_check)
                return response
            except OnlineProviderError as exc:
                last_error = exc
                attempt += 1
                if attempt >= _CATALOG_MAX_ATTEMPTS or time.monotonic() >= deadline:
                    break
                self._sleep_catalog_retry(attempt, abort_check)
        assert last_error is not None
        raise last_error

    def _sleep_catalog_retry(
        self,
        attempt: int,
        abort_check: AbortCheck | None = None,
    ) -> None:
        delay = min(
            _CATALOG_RETRY_BASE_SECONDS * (2 ** (attempt - 1)),
            _CATALOG_RETRY_MAX_SECONDS,
        )
        remaining = delay
        while remaining > 1e-9:
            _check_cancelled(abort_check)
            interval = min(0.1, remaining)
            self._sleep(interval)
            remaining -= interval
        _check_cancelled(abort_check)


def _default_module() -> OnlineModule:
    return OnlineMarketClient()


class OnlineMarketSync:
    #: 每个同步线程自己的写缓冲（线程本地，避免 8 个线程互相等）。
    _bar_buffers: local
    """Synchronize SH/SZ stock data through the project-owned store contract."""

    def __init__(
        self,
        store: MarketDataStore | None = None,
        module_factory: OnlineModuleFactory | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: SleepFunction = time.sleep,
        request_interval_seconds: float = _REQUEST_INTERVAL_SECONDS,
        catalog_sources: tuple[str, ...] | None = None,
    ) -> None:
        if request_interval_seconds < 0:
            raise ValueError("在线行情请求间隔不能小于 0")
        self._store = store or MarketDataStore()
        self._module_factory = module_factory or _default_module
        self._clock = clock or (lambda: datetime.now(_SHANGHAI_TZ))
        self._sleep = sleep
        self._rate_limiter = _RateLimiter(request_interval_seconds, sleep)
        self._catalog_sources = tuple(
            catalog_sources if catalog_sources is not None else _DEFAULT_CATALOG_SOURCES
        )
        self._bar_buffers = local()

    def supports_process_staging(self) -> bool:
        """Return whether the provider can be reconstructed safely in a child process."""

        return self._module_factory is _default_module

    def fetch_trading_calendar(
        self,
        start_date: date,
        end_date: date,
        *,
        timeout: float,
    ) -> tuple[date, ...]:
        """Fetch recent observed sessions from the provider's broad-market index."""

        module = self._module_factory()
        fetcher = getattr(module, "fetch_trading_calendar", None)
        if not callable(fetcher):
            raise OnlineProviderUnavailable("当前行情源不支持交易日历读取")
        values = fetcher(start_date, end_date, timeout=timeout)
        dates = {
            value for value in values if isinstance(value, date) and start_date <= value <= end_date
        }
        if not dates:
            raise OnlineDataError("行情源没有返回有效交易日历")
        return tuple(sorted(dates))

    def fetch_benchmark_bars(
        self,
        start_date: date,
        end_date: date,
        *,
        timeout: float = BENCHMARK_FETCH_TIMEOUT_SECONDS,
    ) -> tuple[tuple[date, float], ...]:
        """Fetch the 510300 forward-adjusted benchmark series for the given window.

        腾讯优先、东财兜底，和个股通道同一顺序：东财的日线接口会间歇性断连，
        腾讯的复权日线一直可用；两条都是前复权，整段覆盖口径一致。
        """

        module = self._module_factory()
        fetchers: list[tuple[str, Callable[..., pd.DataFrame]]] = []
        tencent = getattr(module, "fetch_tencent_benchmark_history", None)
        if callable(tencent):
            fetchers.append(("Tencent", tencent))
        eastmoney = getattr(module, "fetch_benchmark_history", None)
        if callable(eastmoney):
            fetchers.append(("East Money", eastmoney))
        if not fetchers:
            raise OnlineProviderUnavailable("当前行情源不支持基准行情读取")
        errors: list[str] = []
        for source, fetcher in fetchers:
            try:
                frame = fetcher(
                    BENCHMARK_SYMBOL,
                    start_date.strftime("%Y%m%d"),
                    end_date.strftime("%Y%m%d"),
                    timeout=timeout,
                )
                rows: list[tuple[date, float]] = []
                for day, close in zip(frame["date"], frame["close"], strict=False):
                    parsed = day.date() if isinstance(day, datetime) else day
                    if not isinstance(parsed, date) or not start_date <= parsed <= end_date:
                        continue
                    rows.append((parsed, float(close)))
            except Exception as exc:  # noqa: BLE001 - 换下一个行情源重试
                errors.append(f"{source}：{exc}")
                continue
            if rows:
                return tuple(sorted(rows))
            errors.append(f"{source}：没有返回有效日线")
        raise OnlineDataError("基准行情下载失败，" + "；".join(errors))

    def _stage_covered_session(self, config: MarketSyncConfig, as_of: datetime) -> date | None:
        """本轮可以按「已有本交易日」裁剪到哪个交易日；判不出来就返回 None（不裁剪）。"""

        if config.full_history or self._store is None:
            return None
        return latest_completed_session(self._store, now=as_of)

    def prepare_stage_plan(
        self,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
    ) -> ProviderStagePlan:
        """Refresh the universe and build an immutable download plan in the parent."""

        _check_cancelled(abort_check)
        as_of = self._clock()
        requested_end = _sync_end_date(config, _as_shanghai(as_of).date())
        selection, new_instruments, existing_instruments = self._prepare_targets(
            config, abort_check=abort_check
        )
        existing_by_key = self._latest_existing_bars(selection.targets)
        # 本交易日已经有已收盘日线的标的直接不进下载计划：一次分组查询给出每只标的的最后一根
        # 已收盘日线，够得上判据的一只请求都不发（以前每次点同步都要把整个范围重新下一遍，
        # 因为回看重叠段是拿来逐值对照的，而当天那一段早在上一次就对照过了）。
        # 判不出交易日时一律照旧逐只下——宁可多下一轮，不能漏下该下的那只。
        session = self._stage_covered_session(config, as_of)
        # 进度里的区间右端只收「今天确定不出日线」的那些日子；下载请求本身仍然走到今天。
        display_end = None if self._store is None else range_display_bound(self._store, now=as_of)
        completed_dates = (
            self._store.last_completed_dates()
            if session is not None and self._store is not None
            else {}
        )
        stage_targets: list[StageTarget] = []
        skipped_current = 0
        for market, code, instrument_type, board, name in selection.targets:
            key = (market, code)
            last_completed = completed_dates.get(key)
            if session is not None and last_completed is not None and last_completed >= session:
                skipped_current += 1
                continue
            snapshot = existing_by_key.get(key, _ExistingBars(pd.DataFrame()))
            stage_targets.append(
                StageTarget(
                    provider="eastmoney",
                    market=market,
                    code=code,
                    instrument_type=instrument_type,
                    board=board,
                    name=name,
                    requested_ranges=tuple(_requested_ranges(snapshot, config, requested_end)),
                    existing_first_date=snapshot.first_date,
                    existing_last_date=snapshot.last_date,
                    existing_bar_count=snapshot.bar_count,
                    existing_latest_rows=serialize_latest_rows(snapshot.latest),
                )
            )
        return ProviderStagePlan(
            provider="eastmoney",
            targets=tuple(stage_targets),
            listed_instruments=selection.listed_instruments,
            filtered_instruments=selection.filtered_instruments,
            new_instruments=new_instruments,
            existing_instruments=existing_instruments,
            target_source=selection.target_source,
            provider_version=self.provider_version(),
            instrument_list_fingerprint=selection.fingerprint,
            as_of=as_of,
            covered_session=session.isoformat() if session is not None else None,
            skipped_current=skipped_current,
            range_display_end=display_end,
        )

    def fetch_stage_target(
        self,
        target: StageTarget,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
        rate_gate: Any | None = None,
    ) -> StageTargetResult:
        """Fetch one planned target without opening or modifying the main store."""

        existing = _ExistingBars(
            latest=latest_frame_from_rows(target.existing_latest_rows),
            first_date=target.existing_first_date,
            last_date=target.existing_last_date,
            bar_count=target.existing_bar_count,
        )
        fetched = self._fetch_target(
            self._module_factory(),
            cast(MarketCode, target.market),
            target.code,
            cast(InstrumentType, target.instrument_type),
            cast(InstrumentBoard, target.board),
            target.name,
            config,
            existing=existing,
            requested_ranges=target.requested_ranges,
            abort_check=abort_check,
            rate_gate=rate_gate,
        )
        if fetched.frame.empty:
            if fetched.history_source == "no_new_data":
                unchanged = _unchanged_result(
                    existing,
                    retries=fetched.retries,
                    history_source="no_new_data",
                )
                return StageTargetResult(
                    status="unchanged",
                    frame=pd.DataFrame(),
                    written_bars=0,
                    range_start=unchanged.range_start,
                    range_end=unchanged.range_end,
                    retries=unchanged.retries,
                    history_source=unchanged.history_source,
                )
            if existing.latest.empty:
                raise OnlineDataError(f"在线行情 {target.code} 没有可用日线")
            return StageTargetResult(
                status="unchanged",
                frame=pd.DataFrame(),
                range_start=(
                    target.existing_first_date.isoformat()
                    if target.existing_first_date is not None
                    else None
                ),
                range_end=(
                    target.existing_last_date.isoformat()
                    if target.existing_last_date is not None
                    else None
                ),
                retries=fetched.retries,
                history_source=fetched.history_source,
            )
        if (
            not config.full_history
            and not existing.latest.empty
            and not _has_new_data(existing.latest, fetched.frame)
        ):
            unchanged = _unchanged_result(
                existing,
                retries=fetched.retries,
                history_source=fetched.history_source,
            )
            return StageTargetResult(
                status="unchanged",
                frame=pd.DataFrame(),
                written_bars=0,
                range_start=unchanged.range_start,
                range_end=unchanged.range_end,
                retries=unchanged.retries,
                history_source=unchanged.history_source,
            )
        range_start, range_end = _frame_date_range(fetched.frame)
        return StageTargetResult(
            status="updated",
            frame=fetched.frame,
            written_bars=len(fetched.frame),
            range_start=range_start,
            range_end=range_end,
            retries=fetched.retries,
            history_source=fetched.history_source,
        )

    def provider_version(self) -> str | None:
        try:
            module = self._module_factory()
        except OnlineProviderUnavailable:
            return None
        version = getattr(module, "__version__", None)
        if isinstance(version, str) and version.strip():
            return version.strip()
        return None

    def provider_capabilities(self) -> dict[str, object]:
        try:
            version = self.provider_version()
            self._module_factory()
        except OnlineProviderUnavailable as exc:
            return {
                "provider": "eastmoney",
                "available": False,
                "version": None,
                "error": str(exc),
                "instrument_types": [],
                "boards": [],
            }
        return {
            "provider": "eastmoney",
            "available": True,
            "version": version,
            "instrument_types": ["stock"],
            "boards": sorted(_STOCK_BOARDS),
            "history_sources": [
                "tencent",
                "eastmoney",
            ],
            "fallback_policy": "Tencent（含备用域名）→ East Money",
            "adjustments": ["raw"],
            "history": "full_or_incremental",
        }

    def discover_instruments(
        self,
        config: MarketSyncConfig,
        *,
        detail_callback: DetailCallback | None = None,
    ) -> InstrumentDiscoveryReport:
        _report_detail(
            detail_callback,
            {
                "phase": "instrument_discovery",
                "provider": "eastmoney",
                "current_status": "fetching",
                "range_label": "正在刷新在线行情证券列表…",
            },
        )
        selection, new_instruments, existing_instruments = self._prepare_targets(config)
        report = InstrumentDiscoveryReport(
            total_candidates=len(selection.targets),
            listed_instruments=selection.listed_instruments,
            filtered_instruments=selection.filtered_instruments,
            new_instruments=new_instruments,
            existing_instruments=existing_instruments,
            target_source=selection.target_source,
            provider="eastmoney",
            provider_version=self.provider_version(),
            instrument_list_fingerprint=selection.fingerprint,
        )
        _report_detail(
            detail_callback,
            {
                "phase": "instrument_discovery",
                "provider": "eastmoney",
                "current_status": "completed",
                "discovery_summary": report.to_dict(),
            },
        )
        return report

    def sync(
        self,
        config: MarketSyncConfig,
        progress_callback: ProgressCallback | None = None,
        *,
        detail_callback: DetailCallback | None = None,
        abort_check: AbortCheck | None = None,
    ) -> MarketSyncReport:
        if abort_check is not None and abort_check():
            raise MarketDataCancelledError("行情同步已取消")
        selection, new_instruments, existing_instruments = self._prepare_targets(
            config, abort_check=abort_check
        )
        if abort_check is not None and abort_check():
            raise MarketDataCancelledError("行情同步已取消")
        targets = selection.targets
        total = len(targets)
        failure_reasons: Counter[str] = Counter()
        processed = 0
        updated_files = 0
        unchanged_files = 0
        written_bars = 0
        history_sources: Counter[str] = Counter()
        _report_detail(
            detail_callback,
            {
                "phase": "instrument_discovery",
                "provider": "eastmoney",
                "current_status": "completed",
                "discovery_summary": {
                    "total_candidates": total,
                    "listed_instruments": selection.listed_instruments,
                    "filtered_instruments": selection.filtered_instruments,
                    "new_instruments": new_instruments,
                    "existing_instruments": existing_instruments,
                    "target_source": selection.target_source,
                    "provider": "eastmoney",
                },
            },
        )
        if progress_callback is not None:
            progress_callback(0, total)
        if targets:
            existing_by_key = self._latest_existing_bars(targets)
            batches = _partition_targets(targets, config.sync_workers)
            progress_lock = Lock()
            progress_count = 0

            def on_target_done() -> None:
                nonlocal progress_count
                with progress_lock:
                    progress_count += 1
                    current = progress_count
                if progress_callback is not None:
                    progress_callback(current, total)

            with ThreadPoolExecutor(
                max_workers=len(batches),
                thread_name_prefix="eastmoney-sync",
            ) as executor:
                futures = {
                    executor.submit(
                        self._sync_batch,
                        batch,
                        config,
                        existing_by_key,
                        on_target_done,
                        detail_callback,
                        abort_check,
                    ): batch
                    for batch in batches
                }
                for future in as_completed(futures):
                    batch_report = future.result()
                    processed += batch_report.processed
                    updated_files += batch_report.updated_files
                    unchanged_files += batch_report.unchanged_files
                    written_bars += batch_report.written_bars
                    failure_reasons.update(batch_report.failure_reasons)
                    history_sources.update(batch_report.history_sources)
        now = self._clock().isoformat()
        self._store.set_meta("last_online_sync_at", now)
        self._store.set_meta("last_online_provider", "eastmoney")
        version = self.provider_version()
        if version is not None:
            self._store.set_meta("last_online_provider_version", version)
        return MarketSyncReport(
            total_candidates=total,
            processed=processed,
            updated_files=updated_files,
            unchanged_files=unchanged_files,
            written_bars=written_bars,
            errors=sum(failure_reasons.values()),
            failure_reasons=dict(failure_reasons),
            listed_instruments=selection.listed_instruments,
            filtered_instruments=selection.filtered_instruments,
            new_instruments=new_instruments,
            existing_instruments=existing_instruments,
            target_source=selection.target_source,
            provider="eastmoney",
            provider_version=version,
            instrument_list_fingerprint=selection.fingerprint,
            history_sources=dict(history_sources),
            execution_mode="thread_pool_direct",
            worker_count=min(config.sync_workers, total) if total else 0,
        )

    def fetch_daily_bars(
        self,
        code: str,
        *,
        market: MarketCode | None = None,
        start_date: date,
        end_date: date,
        timeout: float,
    ) -> pd.DataFrame:
        frame, _retries, _source = self._fetch_with_retries(
            self._module_factory(),
            market=market or _market_for_stock_code(code) or "SZ",
            code=code,
            start_date=start_date,
            end_date=end_date,
            timeout=timeout,
        )
        return frame

    def _prepare_targets(
        self,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
    ) -> tuple[_TargetSelection, int, int]:
        _check_cancelled(abort_check)
        wanted = _online_supported_types(config)
        if not wanted:
            return _empty_selection("eastmoney_list"), 0, 0
        if config.prefer_store_targets:
            stored = self._store.list_instruments(
                market=None if config.universe == "all" else config.universe.upper(),
                instrument_types=wanted,
                boards=config.boards,
            )
            selection = _selection_from_stored(stored, instrument_types=wanted)
        else:
            selection = self._selection_from_online_catalogs(
                config, wanted, abort_check=abort_check
            )
        _check_cancelled(abort_check)
        selection = _restrict_to_codes(selection, config.codes)
        selection = replace(selection, fingerprint=_fingerprint_targets(selection.targets))
        # 只重下一部分标的时不要覆盖全量指纹：下次常规同步会误判"标的列表变了"，
        # 从而白跑一次在线证券列表发现。
        if selection.fingerprint is not None and not config.codes:
            self._store.set_meta("instrument_list_fingerprint", selection.fingerprint)
        names: dict[tuple[str, str], str | None] = {
            (market, code): name
            for market, code, _instrument_type, _board, name in selection.targets
            if name is not None
        }
        if names:
            self._store.update_instrument_names(names)
        refs = [
            InstrumentRef(
                market=market,
                code=code,
                instrument_type=instrument_type,
                board=board,
                name=name,
            )
            for market, code, instrument_type, board, name in selection.targets
        ]
        new_instruments = self._store.ensure_instruments(refs) if refs else 0
        return selection, new_instruments, max(len(refs) - new_instruments, 0)

    def _selection_from_online_catalogs(
        self,
        config: MarketSyncConfig,
        wanted: tuple[InstrumentType, ...],
        *,
        abort_check: AbortCheck | None = None,
    ) -> _TargetSelection:
        """Build the download targets from the layered catalog sources.

        East Money's quote-list endpoint (``clist``) is the part that got blocked,
        so the catalog is no longer a single-provider concern: baostock answers
        the whole SH/SZ universe in one call and leads, East Money stays as the
        fallback.  See docs/archive/datasource-survey-2026-09-20.md section VII.
        """

        _check_cancelled(abort_check)
        module = self._module_factory()
        selections: list[_TargetSelection] = []
        frame, provider = self._fetch_catalog_frame(config, abort_check=abort_check)
        _check_cancelled(abort_check)
        if frame is not None:
            # baostock hands back every SH/SZ security at once, so one frame
            # serves every requested kind; the per-kind classifier drops the rest.
            selections.extend(
                _selection_from_online_list(
                    frame,
                    config,
                    instrument_type=instrument_type,
                    provider=provider,
                )
                for instrument_type in wanted
            )
            return _merge_selections(selections, provider=provider)
        if "stock" not in wanted:
            return _merge_selections(selections)
        try:
            frame = _fetch_instruments(module, timeout=config.timeout, abort_check=abort_check)
        except OnlineProviderError as exc:
            logger.warning("在线证券目录当前不可用：%s", exc)
            stored = self._store.list_instruments(
                market=None if config.universe == "all" else config.universe.upper(),
                instrument_types=wanted,
                boards=config.boards,
            )
            selection = _selection_from_stored(stored, instrument_types=wanted)
            if not _restrict_to_codes(selection, config.codes).targets:
                raise OnlineProviderError(
                    f"在线证券目录不可用，本地也没有匹配标的，尚未开始日线下载：{exc}"
                ) from exc
            logger.warning("本次使用本地证券目录，继续同步已有标的；不发现新标的")
            return selection
        selections.append(_selection_from_online_list(frame, config, instrument_type="stock"))
        return _merge_selections(selections)

    def _fetch_catalog_frame(
        self,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
    ) -> tuple[pd.DataFrame | None, str]:
        """Return the whole-universe catalog frame, or ``None`` to use East Money.

        baostock needs more headroom than a single bar request: a fresh
        interpreter, a TCP login and ~7.4k rows all land inside one timeout.
        """

        if "baostock" not in self._catalog_sources:
            return None, "eastmoney"
        _check_cancelled(abort_check)
        timeout = max(float(config.timeout), _BAOSTOCK_CATALOG_MIN_TIMEOUT)
        try:
            frame = fetch_all_securities(timeout=timeout)
        except (BaostockCatalogError, OnlineDataError) as exc:
            _check_cancelled(abort_check)
            self._warn_catalog_unavailable(exc)
            return None, "eastmoney"
        _check_cancelled(abort_check)
        if frame.empty:
            self._warn_catalog_unavailable(None)
            return None, "eastmoney"
        return frame, "baostock"

    @staticmethod
    def _warn_catalog_unavailable(detail: BaseException | None) -> None:
        """记录目录降级及其对新标的发现的影响。"""

        reason = f"（原因：{detail}）" if detail is not None else ""
        logger.warning(
            "证券目录源 baostock 不可用%s，已退回东方财富目录接口；"
            "若东方财富目录也不可用，本次同步可能拿不到新标的。",
            reason,
        )

    def _latest_existing_bars(
        self,
        targets: list[OnlineTarget],
    ) -> dict[tuple[str, str], _ExistingBars]:
        refs = [
            InstrumentRef(
                market=market,
                code=code,
                instrument_type=instrument_type,
                board=board,
                name=name,
            )
            for market, code, instrument_type, board, name in targets
        ]
        stored_by_key = {
            (ref.market, ref.code): ref
            for ref in self._store.list_instruments(
                include_missing=True,
                # Restrict to the targeted kind so a scoped run never re-reads
                # instruments it did not ask for.
                instrument_types=tuple(sorted({target[2] for target in targets})) or None,
            )
        }
        latest = self._store.read_latest_bars(
            refs, count=_EXISTING_SNAPSHOT_BARS, include_provisional=True
        )
        latest_by_key = (
            {
                (str(market), str(code)): group.reset_index(drop=True)
                for (market, code), group in latest.groupby(["market", "code"], sort=False)
            }
            if not latest.empty
            else {}
        )
        snapshots: dict[tuple[str, str], _ExistingBars] = {}
        for market, code, _instrument_type, _board, _name in targets:
            key = (market, code)
            stored = stored_by_key.get(key)
            latest_frame = latest_by_key.get(key, pd.DataFrame())
            snapshots[key] = _ExistingBars(
                latest=latest_frame,
                first_date=(stored.first_date if stored is not None else None)
                or _first_date(latest_frame),
                last_date=(stored.last_date if stored is not None else None)
                or _latest_date(latest_frame),
                bar_count=(stored.bar_count if stored is not None else None) or len(latest_frame),
            )
        return snapshots

    def _sync_batch(
        self,
        batch: list[OnlineTarget],
        config: MarketSyncConfig,
        existing_by_key: Mapping[tuple[str, str], _ExistingBars],
        target_done: Callable[[], None],
        detail_callback: DetailCallback | None,
        abort_check: AbortCheck | None,
    ) -> _BatchReport:
        failure_reasons: Counter[str] = Counter()
        processed = 0
        updated_files = 0
        unchanged_files = 0
        written_bars = 0
        history_sources: Counter[str] = Counter()
        module = self._module_factory()
        buffer = _BarWriteBuffer(self._store)
        self._bar_buffers.buffer = buffer
        for market, code, instrument_type, board, name in batch:
            if abort_check is not None and abort_check():
                raise MarketDataCancelledError("行情同步已取消")
            _report_detail(
                detail_callback,
                _instrument_detail(
                    market,
                    code,
                    name,
                    status="fetching",
                    range_label=(
                        "正在补齐缺失历史日线…" if config.full_history else "正在读取最新日线…"
                    ),
                )
                | {"provider": "eastmoney", "retry": 0},
            )
            try:
                sync_result = self._sync_one(
                    module,
                    market,
                    code,
                    instrument_type,
                    board,
                    name,
                    config,
                    existing=existing_by_key.get((market, code), _ExistingBars(pd.DataFrame())),
                )
                written = sync_result.written_bars
                _report_detail(
                    detail_callback,
                    _instrument_detail(
                        market,
                        code,
                        name,
                        status="updated" if written > 0 else "unchanged",
                        bar_count=sync_result.bar_count,
                        range_start=sync_result.range_start,
                        range_end=sync_result.range_end,
                        retry=sync_result.retries,
                    )
                    | {
                        "provider": "eastmoney",
                        "bar_provider": sync_result.bar_provider,
                        "history_source": sync_result.history_source,
                    },
                )
                if written > 0:
                    updated_files += 1
                    written_bars += written
                else:
                    unchanged_files += 1
                history_sources[sync_result.history_source] += 1
            except MarketDataCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate one instrument
                reason = error_reason(exc)
                failure_reasons[reason] += 1
                _report_detail(
                    detail_callback,
                    _instrument_detail(
                        market,
                        code,
                        name,
                        status="error",
                        error=reason,
                    )
                    | {"provider": "eastmoney"},
                )
            processed += 1
            target_done()
        buffer.flush()
        self._bar_buffers.buffer = None
        written_bars += buffer.written
        if buffer.failed:
            failure_reasons["批量写入失败"] += buffer.failed
        return _BatchReport(
            processed=processed,
            updated_files=updated_files,
            unchanged_files=unchanged_files,
            written_bars=written_bars,
            errors=sum(failure_reasons.values()),
            failure_reasons=dict(failure_reasons),
            history_sources=dict(history_sources),
        )

    def _sync_one(
        self,
        module: OnlineModule,
        market: MarketCode,
        code: str,
        instrument_type: InstrumentType,
        board: InstrumentBoard,
        name: str | None,
        config: MarketSyncConfig,
        *,
        existing: _ExistingBars,
    ) -> _SyncResult:
        fetched = self._fetch_target(
            module,
            market,
            code,
            instrument_type,
            board,
            name,
            config,
            existing=existing,
        )
        if fetched.frame.empty:
            if fetched.history_source == "no_new_data":
                return _unchanged_result(
                    existing,
                    retries=fetched.retries,
                    history_source="no_new_data",
                )
            if existing.latest.empty:
                raise OnlineDataError(f"在线行情 {code} 没有可用日线")
            return _unchanged_result(
                existing,
                retries=fetched.retries,
                history_source=fetched.history_source,
            )
        normalized = fetched.frame
        range_start, range_end = _frame_date_range(normalized)
        if (
            not config.full_history
            and not existing.latest.empty
            and not _has_new_data(existing.latest, normalized)
        ):
            return _unchanged_result(
                existing,
                retries=fetched.retries,
                history_source=fetched.history_source,
            )
        written, _updated = self._write_online(normalized)
        return _SyncResult(
            written_bars=written,
            bar_count=len(normalized),
            range_start=range_start,
            range_end=range_end,
            retries=fetched.retries,
            history_source=fetched.history_source,
            bar_provider=_frame_provider(normalized),
        )

    def _write_online(self, frame: pd.DataFrame) -> tuple[int, int]:
        """在线日线落库：同步线程里先攒进写缓冲，攒满一批再写；其他路径直接写。

        缓冲期间这里返回 (0, 0)，写入数在线程收尾冲刷时回填到批次报表里。
        """

        buffer: _BarWriteBuffer | None = getattr(self._bar_buffers, "buffer", None)
        if buffer is not None:
            buffer.add(frame)
            return (0, 0)
        return self._store.upsert_online_bars(frame)

    def _fetch_target(
        self,
        module: OnlineModule,
        market: MarketCode,
        code: str,
        instrument_type: InstrumentType,
        board: InstrumentBoard,
        name: str | None,
        config: MarketSyncConfig,
        *,
        existing: _ExistingBars,
        requested_ranges: Sequence[tuple[date, date]] | None = None,
        abort_check: AbortCheck | None = None,
        rate_gate: Any | None = None,
    ) -> _FetchedTarget:
        ranges = list(
            requested_ranges
            if requested_ranges is not None
            else _requested_ranges(
                existing,
                config,
                _sync_end_date(config, _as_shanghai(self._clock()).date()),
            )
        )
        if not ranges:
            return _FetchedTarget(pd.DataFrame(), 0, "already_complete")
        normalized_parts: list[pd.DataFrame] = []
        history_sources: list[str] = []
        empty_ranges: list[tuple[date, date]] = []
        valid_empty_ranges: list[tuple[date, date]] = []
        retries = 0
        for start_date, requested_end in ranges:
            if abort_check is not None and abort_check():
                raise MarketDataCancelledError("行情同步已取消")
            frame, range_retries, history_source = self._fetch_with_retries(
                module,
                market=market,
                code=code,
                start_date=start_date,
                end_date=requested_end,
                timeout=config.timeout,
                abort_check=abort_check,
                rate_gate=rate_gate,
            )
            retries += range_retries
            if frame.empty:
                if _is_valid_no_data(frame):
                    valid_empty_ranges.append((start_date, requested_end))
                    history_sources.append("no_new_data")
                else:
                    empty_ranges.append((start_date, requested_end))
                continue
            normalized = _normalize_online_frame(
                frame,
                market=market,
                code=code,
                instrument_type=instrument_type,
                board=board,
                name=name,
                now=self._clock(),
                provider=history_source,
            )
            normalized = _clip_to_range(normalized, start_date, requested_end)
            if normalized.empty:
                empty_ranges.append((start_date, requested_end))
                continue
            normalized_parts.append(normalized)
            history_sources.append(history_source)
        if not normalized_parts:
            if valid_empty_ranges and not empty_ranges:
                return _FetchedTarget(pd.DataFrame(), retries, "no_new_data")
            raise OnlineDataError(f"在线行情 {code} 没有可用日线：所有请求范围均为空")
        if empty_ranges:
            labels = ", ".join(
                f"{start.isoformat()}~{end.isoformat()}" for start, end in empty_ranges[:3]
            )
            raise OnlineDataError(
                f"在线行情 {code} 有 {len(empty_ranges)} 个请求范围没有可用日线"
                f"（{labels}）；未应用部分结果"
            )
        normalized = (
            pd.concat(normalized_parts, ignore_index=True)
            .sort_values("date", kind="stable")
            .drop_duplicates(subset=["date"], keep="last")
            .reset_index(drop=True)
        )
        return _FetchedTarget(
            normalized,
            retries,
            _combine_history_sources(history_sources),
        )

    def _fetch_with_retries(
        self,
        module: OnlineModule,
        *,
        market: MarketCode,
        code: str,
        start_date: date,
        end_date: date,
        timeout: float,
        abort_check: AbortCheck | None = None,
        rate_gate: Any | None = None,
    ) -> tuple[pd.DataFrame, int, str]:
        date_start = start_date.strftime("%Y%m%d")
        date_end = end_date.strftime("%Y%m%d")
        # Tencent leads: East Money's day-kline endpoint is only intermittently
        # reachable (measured 2026-09-20, see docs/archive/datasource-survey-2026-09-20.md
        # section II) while Tencent's stayed up across every probe and carries
        # `amount` plus full ETF history.  East Money stays as the fallback so a
        # Tencent outage does not take the channel down entirely.
        source_requests: tuple[tuple[str, str, dict[str, object]], ...] = (
            (
                "tencent",
                "fetch_tencent_daily_history",
                {
                    "market": market,
                    "code": code,
                    "start_date": date_start,
                    "end_date": date_end,
                    "timeout": timeout,
                },
            ),
            (
                "eastmoney",
                "fetch_daily_history",
                {
                    "symbol": code,
                    "start_date": date_start,
                    "end_date": date_end,
                    "timeout": timeout,
                },
            ),
        )
        errors: list[str] = []
        no_data_sources: list[str] = []
        available = False
        retries = 0
        for source_name, method_name, kwargs in source_requests:
            method = getattr(module, method_name, None)
            if not callable(method):
                continue
            available = True
            for attempt in range(_MAX_RETRIES + 1):
                if abort_check is not None and abort_check():
                    raise MarketDataCancelledError("行情同步已取消")
                if rate_gate is None:
                    self._rate_limiter.wait()
                else:
                    rate_gate.wait(source_name)
                try:
                    frame = method(**kwargs)
                    if not isinstance(frame, pd.DataFrame):
                        raise OnlineDataError(f"{source_name} 响应不是 DataFrame")
                    if rate_gate is not None:
                        rate_gate.report(success=True, provider=source_name)
                    if frame.empty:
                        if _is_valid_no_data(frame):
                            no_data_sources.append(source_name)
                        else:
                            errors.append(f"{source_name}: 空日线响应没有明确的无数据标记")
                        break
                    return frame, retries, source_name
                except OnlineDataError as exc:
                    if rate_gate is not None:
                        rate_gate.report(success=False, provider=source_name)
                    errors.append(f"{source_name}: {exc}")
                    break
                except Exception as exc:  # noqa: BLE001 - upstream errors are retriable
                    if rate_gate is not None:
                        rate_gate.report(
                            success=False,
                            throttled=is_throttling_error(exc),
                            provider=source_name,
                        )
                    errors.append(f"{source_name}: {exc}")
                    if attempt == _MAX_RETRIES:
                        break
                    retries += 1
                    self._sleep(_RETRY_BASE_SECONDS * (2**attempt))
        if not available:
            raise OnlineProviderError("在线行情未提供可用的股票日线接口")
        if errors:
            detail = "; ".join(errors[-3:])
            raise OnlineProviderError(f"在线行情获取 {code} 日线失败: {detail}")
        if no_data_sources:
            return _valid_empty_frame(_EMPTY_COLUMNS), retries, "no_new_data"
        return pd.DataFrame(), retries, "empty"


def _requested_ranges(
    existing: _ExistingBars,
    config: MarketSyncConfig,
    end_date: date,
) -> list[tuple[date, date]]:
    """Build only the date ranges that are absent from the local store."""

    if not config.full_history:
        latest_date = _latest_date(existing.latest)
        if latest_date is None:
            return [(_FULL_HISTORY_START, end_date)]
        start_date = max(
            _FULL_HISTORY_START,
            latest_date - timedelta(days=_INCREMENTAL_OVERLAP_DAYS),
        )
        return [(start_date, end_date)] if start_date <= end_date else []

    if existing.first_date is None or existing.last_date is None:
        return [(_FULL_HISTORY_START, end_date)]

    ranges: list[tuple[date, date]] = []
    if existing.first_date > _FULL_HISTORY_START:
        ranges.append((_FULL_HISTORY_START, existing.first_date - timedelta(days=1)))
    if existing.last_date < end_date:
        ranges.append((existing.last_date + timedelta(days=1), end_date))
    return ranges


def _sync_end_date(config: MarketSyncConfig, as_of: date) -> date:
    """Honor an automatic session bound without allowing requests into the future."""

    return min(as_of, config.end_date) if config.end_date is not None else as_of


def _clip_to_range(frame: pd.DataFrame, start_date: date, end_date: date) -> pd.DataFrame:
    if frame.empty:
        return frame
    dates = pd.to_datetime(frame["date"], errors="coerce").dt.date
    return frame.loc[(dates >= start_date) & (dates <= end_date)].reset_index(drop=True)


def _unchanged_result(
    existing: _ExistingBars,
    *,
    retries: int = 0,
    history_source: str,
) -> _SyncResult:
    first_date = existing.first_date or _first_date(existing.latest)
    last_date = existing.last_date or _latest_date(existing.latest)
    return _SyncResult(
        bar_count=existing.bar_count or len(existing.latest),
        range_start=first_date.isoformat() if first_date is not None else None,
        range_end=last_date.isoformat() if last_date is not None else None,
        retries=retries,
        history_source=history_source,
    )


def _combine_history_sources(sources: list[str]) -> str:
    unique = list(dict.fromkeys(sources))
    return "+".join(unique) if unique else "empty"


def _scope_can_include(
    config: MarketSyncConfig,
    *,
    instrument_type: InstrumentType,
    boards: frozenset[str],
) -> bool:
    """Whether the requested scope still overlaps one provider capability."""

    if config.instrument_types is not None and instrument_type not in config.instrument_types:
        return False
    return config.boards is None or bool(set(config.boards) & boards)


# Only stocks are researched here: ETFs tracking the same index are redundant
# and indices cannot be traded, so neither is downloadable.
_ONLINE_SUPPORTED_TYPES: tuple[tuple[InstrumentType, frozenset[str]], ...] = (
    ("stock", _STOCK_BOARDS),
)


def _online_supported_types(config: MarketSyncConfig) -> tuple[InstrumentType, ...]:
    if config.instrument_types is None:
        # An unscoped request keeps resolving to stocks only. Funds live behind
        # a second catalog request, so folding them into every unscoped run
        # would silently multiply the download volume for callers that never
        # asked for ETFs.
        return ("stock",)
    return tuple(
        instrument_type
        for instrument_type, boards in _ONLINE_SUPPORTED_TYPES
        if _scope_can_include(config, instrument_type=instrument_type, boards=boards)
    )


def _restrict_to_codes(
    selection: _TargetSelection,
    codes: tuple[str, ...],
) -> _TargetSelection:
    """Keep only the requested codes, counting the rest as filtered out."""

    if not codes:
        return selection
    wanted = set(codes)
    kept = [target for target in selection.targets if target[1] in wanted]
    return replace(
        selection,
        targets=kept,
        filtered_instruments=selection.filtered_instruments + (len(selection.targets) - len(kept)),
    )


def _empty_selection(target_source: str) -> _TargetSelection:
    return _TargetSelection([], 0, 0, target_source)


def _selection_from_stored(
    stored: list[InstrumentRef],
    *,
    instrument_types: tuple[InstrumentType, ...],
) -> _TargetSelection:
    allowed = set(instrument_types)
    targets: list[OnlineTarget] = [
        (ref.market, ref.code, ref.instrument_type, ref.board, ref.name)
        for ref in stored
        if ref.instrument_type in allowed
    ]
    return _TargetSelection(
        targets=targets,
        listed_instruments=len(targets),
        filtered_instruments=0,
        target_source="eastmoney_store",
    )


def _selection_from_online_list(
    frame: pd.DataFrame,
    config: MarketSyncConfig,
    *,
    instrument_type: InstrumentType,
    provider: str = "eastmoney",
) -> _TargetSelection:
    """Turn one catalog frame into download targets of a single kind.

    ``instrument_type`` is the kind the caller asked this frame for. Fund codes
    live in ranges the stock helper rejects (51xxxx/15xxxx), so the market has
    to be resolved with the matching helper before classification.

    The catalog no longer comes from East Money alone (baostock leads, see
    ``_fetch_catalog_frame``), so ``provider`` only decides the provenance label.
    """

    if not isinstance(frame, pd.DataFrame):
        raise OnlineDataError("在线行情证券列表响应不是 DataFrame")
    if frame.empty:
        raise OnlineDataError("在线行情证券列表为空")
    code_column = _find_column(frame, ("代码", "code", "证券代码"))
    name_column = _find_column(frame, ("名称", "name", "证券简称"))
    # baostock 这类目录会直接给出交易所；它能区分代码完全相同但分属两市的两只
    # 标的（sh.000001 上证指数 / sz.000001 平安银行），比按代码猜可靠。
    market_column = _find_column(frame, ("市场", "market", "交易所"))
    if code_column is None:
        raise OnlineDataError("在线行情证券列表缺少代码字段")
    scope = InstrumentScope.from_values(
        universe=config.universe,
        instrument_types=(instrument_type,),
        boards=config.boards,
    )
    seen: set[tuple[MarketCode, str]] = set()
    listed: set[tuple[MarketCode, str]] = set()
    targets: list[OnlineTarget] = []
    # Keep the per-kind board gate: the East Money stock catalog also lists
    # B shares, which this channel does not serve.
    allowed_boards = _STOCK_BOARDS
    for row in frame.to_dict(orient="records"):
        code = _clean_code(row.get(code_column))
        if code is None:
            continue
        stated = _clean_market(row.get(market_column)) if market_column is not None else None
        market = stated or _market_for_stock_code(code)
        if market is None:
            continue
        classified_type = classify_instrument(market, code)
        board = classify_board(market, code)
        if classified_type != instrument_type or board not in allowed_boards:
            continue
        key = (market, code)
        listed.add(key)
        name = _clean_name(row.get(name_column)) if name_column is not None else None
        if key in seen or not scope.matches(market, classified_type, board):
            continue
        seen.add(key)
        targets.append((market, code, classified_type, board, name))
    return _TargetSelection(
        targets=targets,
        listed_instruments=len(listed),
        filtered_instruments=max(len(listed) - len(targets), 0),
        target_source=f"{provider}_{instrument_type}_list",
    )


def _merge_selections(
    selections: list[_TargetSelection],
    *,
    provider: str = "eastmoney",
) -> _TargetSelection:
    """Merge per-kind catalog selections, de-duplicating by (market, code)."""

    if not selections:
        return _empty_selection(f"{provider}_list")
    if len(selections) == 1:
        return selections[0]
    targets: list[OnlineTarget] = []
    seen: set[tuple[MarketCode, str]] = set()
    for selection in selections:
        for target in selection.targets:
            key = (target[0], target[1])
            if key in seen:
                continue
            seen.add(key)
            targets.append(target)
    return _TargetSelection(
        targets=targets,
        listed_instruments=sum(item.listed_instruments for item in selections),
        filtered_instruments=sum(item.filtered_instruments for item in selections),
        target_source=f"{provider}_mixed_list",
    )


def _fingerprint_targets(targets: list[OnlineTarget]) -> str:
    canonical = "\n".join(
        f"{market}|{code}|{instrument_type}|{board}|{name or ''}"
        for market, code, instrument_type, board, name in sorted(targets)
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _find_column(frame: pd.DataFrame, candidates: tuple[str, ...]) -> str | None:
    return next((candidate for candidate in candidates if candidate in frame.columns), None)


def _clean_code(value: object) -> str | None:
    if value is None:
        return None
    missing = pd.isna(value)
    if isinstance(missing, (bool, np.bool_)) and bool(missing):
        return None
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    if not re.fullmatch(r"\d{1,6}", text):
        return None
    return text.zfill(6)


def _clean_name(value: object) -> str | None:
    if value is None:
        return None
    missing = pd.isna(value)
    if isinstance(missing, (bool, np.bool_)) and bool(missing):
        return None
    text = str(value).strip()
    return text or None


def _clean_market(value: object) -> MarketCode | None:
    """Normalize a catalog's explicit exchange into ``SH``/``SZ``.

    目录里可能写成 ``SH``/``sh``/``sh.000001``/``上海``；认不出来就返回 None，
    交给调用方按代码推断，不要让一个脏字段把整只标的丢掉。
    """

    if value is None:
        return None
    missing = pd.isna(value)
    if isinstance(missing, (bool, np.bool_)) and bool(missing):
        return None
    text = str(value).strip().upper()
    if not text:
        return None
    prefix = text.partition(".")[0]
    if prefix in {"SH", "SZ"}:
        return cast(MarketCode, prefix)
    if prefix in {"XSHG", "XSHE"}:
        return "SH" if prefix == "XSHG" else "SZ"
    if "上海" in text or "SHANGHAI" in text:
        return "SH"
    if "深圳" in text or "SHENZHEN" in text:
        return "SZ"
    return None


def _market_for_stock_code(code: str) -> MarketCode | None:
    if code.startswith("6") or code.startswith("9"):
        return "SH"
    if code.startswith(("0", "2", "3")):
        return "SZ"
    # The broad online list can also contain Beijing A shares. The current
    # store and backtest contracts are SH/SZ-only, so leave them out explicitly.
    return None


def _normalize_online_frame(
    frame: pd.DataFrame,
    *,
    market: MarketCode,
    code: str,
    instrument_type: InstrumentType,
    board: InstrumentBoard,
    name: str | None,
    now: datetime,
    provider: str = "eastmoney",
) -> pd.DataFrame:
    if not isinstance(frame, pd.DataFrame):
        raise OnlineDataError("在线行情日线响应不是 DataFrame")
    if frame.empty:
        return pd.DataFrame(
            columns=[
                *_EMPTY_COLUMNS,
                "market",
                "code",
                "name",
                "instrument_type",
                "board",
                "provider",
            ]
        )
    aliases = {
        "date": ("日期", "date"),
        "open": ("开盘", "open"),
        "high": ("最高", "high"),
        "low": ("最低", "low"),
        "close": ("收盘", "close"),
        "volume": ("成交量", "成交量(手)", "volume", "vol"),
        "amount": ("成交额", "amount"),
    }
    columns = {key: _find_column(frame, candidates) for key, candidates in aliases.items()}
    missing = [key for key, value in columns.items() if value is None]
    if missing:
        raise OnlineDataError(f"在线行情日线响应缺少字段: {', '.join(missing)}")
    normalized = frame.loc[:, [cast(str, columns[key]) for key in aliases]].copy()
    normalized.columns = list(aliases)
    normalized["date"] = pd.to_datetime(normalized["date"], errors="coerce")
    if normalized["date"].isna().any():
        raise OnlineDataError("在线行情日线响应包含无效日期")
    for column in ("open", "high", "low", "close", "volume", "amount"):
        normalized[column] = pd.to_numeric(normalized[column], errors="coerce")
    values = normalized[["open", "high", "low", "close", "volume", "amount"]].to_numpy(dtype=float)
    if not np.isfinite(values).all():
        raise OnlineDataError("在线行情日线响应包含无效数值")
    if (normalized[["open", "high", "low", "close"]] <= 0).any().any():
        raise OnlineDataError("在线行情日线响应包含非正价格")
    if (normalized[["volume", "amount"]] < 0).any().any():
        raise OnlineDataError("在线行情日线响应包含负成交数据")
    if (
        (normalized["low"] > normalized[["open", "close"]].min(axis=1))
        | (normalized["high"] < normalized[["open", "close"]].max(axis=1))
    ).any():
        raise OnlineDataError("在线行情日线响应的高低价无法覆盖开收盘价")
    current = _as_shanghai(now)
    if (normalized["date"].dt.date > current.date()).any():
        raise OnlineDataError("在线行情日线响应包含未来日期")
    normalized["bar_status"] = normalized["date"].map(
        lambda value: (
            "provisional"
            if value.date() == current.date() and (current.hour, current.minute) < _MARKET_CLOSE
            else "completed"
        )
    )
    normalized = normalized.sort_values("date", kind="stable").drop_duplicates(
        subset=["date"], keep="last"
    )
    normalized["market"] = market
    normalized["code"] = code
    normalized["name"] = name
    normalized["instrument_type"] = instrument_type
    normalized["board"] = board
    normalized["provider"] = provider
    return normalized.reset_index(drop=True)


def _latest_date(frame: pd.DataFrame) -> date | None:
    if frame.empty or "date" not in frame.columns:
        return None
    dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
    return pd.Timestamp(dates.max()).date() if not dates.empty else None


def _first_date(frame: pd.DataFrame) -> date | None:
    if frame.empty or "date" not in frame.columns:
        return None
    dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
    return pd.Timestamp(dates.min()).date() if not dates.empty else None


#: 用于「有无变化」比对的现有行情快照行数。
#:
#: 增量同步取回的是一段回补窗口（默认最近十来个自然日），而 ``_has_new_data`` 是
#: 逐行比对的：只要帧里有一个日期不在快照里就判「有变化」。快照只取最后 2 根时，
#: 窗口里靠前的日期必然不在其中 ⇒ 判定恒为真 ⇒ 每轮全库重写、报表里
#: ``unchanged_files`` 恒为 0。快照要覆盖住回补窗口，留足余量。
_EXISTING_SNAPSHOT_BARS = 40


def _has_new_data(existing: pd.DataFrame, latest: pd.DataFrame) -> bool:
    if latest.empty:
        return False
    if existing.empty:
        return True
    existing_by_date = {
        pd.Timestamp(row.date).date(): row for row in existing.itertuples(index=False)
    }
    for row in latest.itertuples(index=False):
        current_date = pd.Timestamp(row.date).date()
        previous = existing_by_date.get(current_date)
        if previous is None:
            return True
        if row.bar_status != previous.bar_status:
            return True
        # Provider corrections are meaningful only when both rows have known
        # provenance. Older rows without this column remain unknown rather than
        # being guessed from the current provider preference.
        current_provider = getattr(row, "provider", None)
        previous_provider = getattr(previous, "provider", None)
        if (
            getattr(previous, "source", None) != "local"
            and current_provider in {"tencent", "eastmoney"}
            and previous_provider in {"tencent", "eastmoney"}
            and current_provider != previous_provider
        ):
            return True
        for column in ("open", "high", "low", "close", "volume", "amount"):
            if float(getattr(row, column)) != float(getattr(previous, column)):
                return True
    return False


def _frame_provider(frame: pd.DataFrame) -> str:
    if "provider" not in frame.columns:
        return "unknown"
    providers = list(dict.fromkeys(str(item) for item in frame["provider"].dropna()))
    if not providers:
        return "unknown"
    return providers[0] if len(providers) == 1 else "mixed"


def _frame_date_range(frame: pd.DataFrame) -> tuple[str | None, str | None]:
    if frame.empty or "date" not in frame.columns:
        return None, None
    dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
    if dates.empty:
        return None, None
    return (
        pd.Timestamp(dates.iloc[0]).strftime("%Y-%m-%d"),
        pd.Timestamp(dates.iloc[-1]).strftime("%Y-%m-%d"),
    )


def _as_shanghai(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=_SHANGHAI_TZ)
    return value.astimezone(_SHANGHAI_TZ)


def _partition_targets(targets: list[OnlineTarget], worker_count: int) -> list[list[OnlineTarget]]:
    batch_count = min(max(worker_count, 1), len(targets))
    return [targets[index::batch_count] for index in range(batch_count)]


__all__ = [
    "OnlineDataError",
    "OnlineMarketClient",
    "OnlineMarketSync",
    "OnlineModule",
    "OnlineProviderError",
    "OnlineProviderUnavailable",
]
