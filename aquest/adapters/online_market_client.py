"""HTTP client for the online stock catalog, daily bars, and corporate actions."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

import pandas as pd

from aquest.market_data.adjustment import CorporateAction, compute_factor_ratio
from aquest.market_data.market_caps import MarketCapDailyRecord
from aquest.market_data.models import MarketCode
from aquest.market_data.staging import is_throttling_error

from .market_sync import AbortCheck
from .online_provider import (
    _CATALOG_FETCH_WORKERS,
    _CATALOG_MAX_ATTEMPTS,
    _CATALOG_RETRY_BASE_SECONDS,
    _CATALOG_RETRY_MAX_SECONDS,
    _CATALOG_RETRY_SECONDS,
    _EASTMONEY_HISTORY_URL,
    _EASTMONEY_HISTORY_UT,
    _EASTMONEY_LIST_URL,
    _EASTMONEY_PAGE_SIZE,
    _EASTMONEY_SERVER_PAGE_CAP,
    _EASTMONEY_SHAREBONUS_MAX_PAGES,
    _EASTMONEY_SHAREBONUS_PAGE_SIZE,
    _EASTMONEY_SHAREBONUS_URL,
    _EASTMONEY_STOCK_FILTER,
    _EASTMONEY_UT,
    _EMPTY_RESPONSE_STATUS_ATTR,
    _MAX_CATALOG_PAGES,
    _TENCENT_HISTORY_ALTERNATE_URL,
    _TENCENT_HISTORY_URL,
    _VALID_NO_DATA_STATUS,
    HttpTransport,
    OnlineDataError,
    OnlineModule,
    OnlineProviderError,
    SleepFunction,
    _catalog_url_candidates,
    _check_cancelled,
    _clean_code,
    _http_transport,
    _mapping_payload,
    _mapping_rows,
    _mapping_value,
    _market_for_stock_code,
    _nonnegative_int,
    _number,
    _parse_compact_date,
    _parse_sharebonus_rows,
    _reject_failed_payload,
    _should_fetch_next_page,
    _tencent_reports_shares,
    _valid_empty_frame,
)

_VALUE_ANALYSIS_PAGE_SIZE = 10_000
_VALUE_ANALYSIS_MAX_PAGES = 20
_VALUE_ANALYSIS_COLUMNS = (
    "SECURITY_CODE,TRADE_DATE,CLOSE_PRICE,TOTAL_MARKET_CAP,"
    "NOTLIMITED_MARKETCAP_A,TOTAL_SHARES,FREE_SHARES_A"
)


def _benchmark_market_for_code(code: str) -> MarketCode:
    """基准/指数代码所属市场：深市 ETF 以 1 开头，其余沿用沪市前缀。"""

    return "SZ" if code.startswith("1") else "SH"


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

        rows = self._fetch_catalog_rows(timeout=timeout, abort_check=abort_check, fields="f12,f14")
        return pd.DataFrame(
            [{"代码": row.get("f12"), "名称": row.get("f14")} for row in rows],
            columns=["代码", "名称"],
        )

    def fetch_market_caps(
        self,
        *,
        timeout: float,
        symbols: Sequence[str] | None = None,
        abort_check: AbortCheck | None = None,
    ) -> dict[str, float]:
        """拉取流通市值（亿元）：有证券列表时用腾讯批量报价，否则回退东财目录。"""

        if symbols:
            return self._fetch_tencent_market_caps(symbols, timeout, abort_check)
        rows = self._fetch_catalog_rows(timeout=timeout, abort_check=abort_check, fields="f12,f21")
        caps: dict[str, float] = {}
        for row in rows:
            code = _clean_code(row.get("f12"))
            market = _market_for_stock_code(code) if code else None
            value = _number(row.get("f21"))
            if not code or market is None or value is None or value <= 0:
                continue
            caps[f"{market}{code}"] = value / 1e8
        if not caps:
            raise OnlineDataError("在线证券列表没有返回有效市值")
        return caps

    def _fetch_tencent_market_caps(
        self,
        symbols: Sequence[str],
        timeout: float,
        abort_check: AbortCheck | None,
    ) -> dict[str, float]:
        """用腾讯批量报价补齐全市场流通市值；每批 60 只，单批失败重试一次。"""

        caps: dict[str, float] = {}
        batch_size = 60
        normalized = [f"{symbol[:2].lower()}{symbol[2:]}" for symbol in symbols if len(symbol) > 2]
        for index in range(0, len(normalized), batch_size):
            _check_cancelled(abort_check)
            batch = normalized[index : index + batch_size]
            text = ""
            for attempt in range(2):
                try:
                    raw = self._transport("https://qt.gtimg.cn/q", {"q": ",".join(batch)}, timeout)
                    if isinstance(raw, (bytes, bytearray)):
                        text = bytes(raw).decode("gbk", errors="replace")
                    elif isinstance(raw, str):
                        text = raw
                    else:
                        text = ""
                except Exception as exc:  # noqa: BLE001 - 单批失败重试一次
                    if attempt == 1:
                        raise OnlineDataError(f"腾讯市值快照批次失败：{exc}") from exc
                    self._sleep(0.5)
                    continue
                if text:
                    break
                if attempt == 0:
                    self._sleep(0.5)
            for line in text.strip().split(";"):
                if '="' not in line:
                    continue
                head, _, body = line.partition('="')
                key = head.strip().removeprefix("v_")
                parts = body.rstrip('"').split("~")
                if len(parts) <= 44 or len(key) < 8:
                    continue
                try:
                    value = float(parts[44])
                except ValueError:
                    continue
                if value <= 0:
                    continue
                symbol = f"{key[:2].upper()}{key[2:]}"
                caps[symbol] = round(value, 4)
        if not caps:
            raise OnlineDataError("腾讯批量报价没有返回有效市值")
        return caps

    def _fetch_catalog_rows(
        self,
        *,
        timeout: float,
        abort_check: AbortCheck | None,
        fields: str,
    ) -> list[Mapping[str, object]]:
        """按目录分页规则拉取并返回东财原始行，供证券列表和市值快照复用。"""

        page = 1
        rows: list[Mapping[str, object]] = []
        total = 0
        while page <= _MAX_CATALOG_PAGES:
            page_rows, page_total = self._fetch_catalog_page(
                page,
                timeout,
                abort_check=abort_check,
                host_offset=page - 1,
                fields=fields,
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
                                fields=fields,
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
        return rows

    def _catalog_page_params(self, page: int, fields: str = "f12,f14") -> dict[str, object]:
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
            "fields": fields,
        }

    def _fetch_catalog_page(
        self,
        page: int,
        timeout: float,
        *,
        abort_check: AbortCheck | None = None,
        host_offset: int = 0,
        fields: str = "f12,f14",
    ) -> tuple[list[Mapping[str, object]], int]:
        """拉取一页证券目录，返回该页行与服务端声明的总数。"""

        _check_cancelled(abort_check)
        payload = self._request_catalog(
            _EASTMONEY_LIST_URL,
            self._catalog_page_params(page, fields),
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
        fields: str = "f12,f14",
    ) -> list[Mapping[str, object]]:
        """并发拉取剩余目录页，按页码顺序合并结果。"""

        page_numbers = list(pages)
        if not page_numbers:
            return []
        if len(page_numbers) == 1:
            page = page_numbers[0]
            page_rows, _ = self._fetch_catalog_page(
                page,
                timeout,
                abort_check=abort_check,
                host_offset=page - 1,
                fields=fields,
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
                    fields=fields,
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

    def fetch_market_cap_history(
        self,
        trade_date: date,
        *,
        timeout: float,
        abort_check: AbortCheck | None = None,
    ) -> list[MarketCapDailyRecord]:
        """拉取指定交易日全市场的收盘总市值、流通A股市值与股本。

        数据来自东财数据中心估值分析报告 ``RPT_VALUEANALYSIS_DET``：覆盖自
        2018-01-02 起至最新交易日，非交易日返回空列表，不当作错误。

        Args:
            trade_date: 目标交易日。
            timeout: 单次请求超时秒数。
            abort_check: 取消检查回调。

        Returns:
            按代码排序的市值记录列表。

        Raises:
            OnlineDataError: 响应格式无效或上游返回非空数据错误。
        """

        rows: list[Mapping[str, object]] = []
        page = 1
        pages = 1
        expected_rows = 0
        while page <= pages and page <= _VALUE_ANALYSIS_MAX_PAGES:
            _check_cancelled(abort_check)
            payload = self._request(
                _EASTMONEY_SHAREBONUS_URL,
                {
                    "reportName": "RPT_VALUEANALYSIS_DET",
                    "columns": _VALUE_ANALYSIS_COLUMNS,
                    "filter": f"(TRADE_DATE='{trade_date.isoformat()}')",
                    "pageNumber": page,
                    "pageSize": _VALUE_ANALYSIS_PAGE_SIZE,
                    "sortColumns": "SECURITY_CODE",
                    "sortTypes": 1,
                    "source": "WEB",
                    "client": "WEB",
                },
                timeout,
            )
            _check_cancelled(abort_check)
            result_value = payload.get("result")
            if not isinstance(result_value, Mapping):
                if page == 1:
                    error_code = _nonnegative_int(payload.get("code"))
                    message = str(payload.get("message") or "")
                    if error_code in {0, 9201} or "为空" in message:
                        return []
                raise OnlineDataError("东财历史市值响应缺少 result")
            reported_pages = _nonnegative_int(result_value.get("pages"))
            if page == 1:
                pages = max(1, reported_pages)
                expected_rows = _nonnegative_int(result_value.get("count"))
                if pages > _VALUE_ANALYSIS_MAX_PAGES:
                    raise OnlineDataError("东财历史市值页数超过上限，无法确认数据完整")
            elif reported_pages != pages:
                raise OnlineDataError("东财历史市值分页总数发生变化，请重试")
            page_rows = _mapping_rows(result_value.get("data"))
            if not page_rows:
                if page == 1 and pages == 1 and expected_rows == 0:
                    return []
                raise OnlineDataError(f"东财历史市值分页不完整：第 {page}/{pages} 页为空")
            rows.extend(page_rows)
            page += 1

        if expected_rows and len(rows) != expected_rows:
            raise OnlineDataError("东财历史市值返回条数与分页总数不一致")

        records: list[MarketCapDailyRecord] = []
        for row in rows:
            code = _clean_code(row.get("SECURITY_CODE"))
            market = _market_for_stock_code(code) if code else None
            if code is None or market is None:
                continue
            close = _number(row.get("CLOSE_PRICE"))
            total_mv = _number(row.get("TOTAL_MARKET_CAP"))
            float_mv = _number(row.get("NOTLIMITED_MARKETCAP_A"))
            total_shares = _number(row.get("TOTAL_SHARES"))
            float_shares = _number(row.get("FREE_SHARES_A"))
            if close <= 0 or total_mv <= 0 or float_mv <= 0 or total_shares <= 0:
                continue
            if float_shares <= 0:
                continue
            records.append(
                MarketCapDailyRecord(
                    market=market,
                    code=code,
                    trade_date=trade_date,
                    close_price=close,
                    total_market_cap=total_mv,
                    float_market_cap=float_mv,
                    total_shares=total_shares,
                    float_shares=float_shares,
                )
            )
        records.sort(key=lambda item: (item.market, item.code))
        return records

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
        return self._parse_daily_klines(raw_klines)

    @staticmethod
    def _parse_daily_klines(raw_klines: object) -> pd.DataFrame:
        """把东财日线 kline 字符串列表解析为数值化 DataFrame。"""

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
        market_code = "1" if _benchmark_market_for_code(normalized_symbol) == "SH" else "0"
        payload = self._request(
            _EASTMONEY_HISTORY_URL,
            {
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
                "ut": _EASTMONEY_HISTORY_UT,
                "klt": "101",
                "fqt": "1",
                "secid": f"{market_code}.{normalized_symbol}",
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
        market = _benchmark_market_for_code(normalized_symbol)
        etf_symbol = f"{market.lower()}{normalized_symbol}"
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

    def _tencent_year_frame(
        self,
        symbol: str,
        year: int,
        timeout: float,
    ) -> pd.DataFrame | None:
        """请求并解析腾讯单年日线，空年份返回 None。"""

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
        # 腾讯响应的数据 key 跟随复权类型：留空（不复权）返回 day，hfq 返回 hfqday。
        raw_rows = symbol_value.get("day")
        if not isinstance(raw_rows, (list, tuple)):
            raise OnlineDataError(f"Tencent 日线响应缺少有效 {symbol}.day 列表")
        if any(not isinstance(row, (list, tuple)) or len(row) < 9 for row in raw_rows):
            raise OnlineDataError("Tencent 日线响应包含格式无效的 day 行")
        rows = list(raw_rows)
        if not rows:
            return None
        return pd.DataFrame(
            [[row[0], row[1], row[2], row[3], row[4], row[5], row[7], row[8]] for row in rows],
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

    @staticmethod
    def _normalize_tencent_history(
        frame: pd.DataFrame,
        *,
        market: MarketCode,
        code: str,
        start: date,
        end: date,
    ) -> pd.DataFrame:
        """校验并归一化腾讯日线数值、单位与日期窗口。"""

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
        parts = [
            year_frame
            for year in range(start.year, end.year + 1)
            if (year_frame := self._tencent_year_frame(symbol, year, timeout)) is not None
        ]
        if not parts:
            return _valid_empty_frame(
                ["date", "open", "close", "high", "low", "volume", "turnover", "amount"]
            )
        return self._normalize_tencent_history(
            pd.concat(parts, ignore_index=True),
            market=market,
            code=code,
            start=start,
            end=end,
        )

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
