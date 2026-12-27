"""Shared online market provider primitives, constants, and HTTP helpers."""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import ssl
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from threading import Lock
from typing import Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, getproxies, proxy_bypass, urlopen
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from aquest.market_data.adjustment import CorporateAction
from aquest.market_data.models import InstrumentBoard, InstrumentType, MarketCode
from aquest.market_data.store_base import HISTORY_START

from .market_sync import AbortCheck, MarketDataCancelledError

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


def _as_shanghai(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=_SHANGHAI_TZ)
    return value.astimezone(_SHANGHAI_TZ)
