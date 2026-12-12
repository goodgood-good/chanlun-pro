"""币安现货和 U 本位合约共用的公开行情读取逻辑。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd
from tenacity import retry, retry_if_result, stop_after_attempt, wait_random

from chanlun import fun
from chanlun.exchange.exchange import Exchange, convert_currency_kline_frequency
from chanlun.exchange.kline_precision import (
    normalize_kline_precision,
    resolve_structure_price_quantum,
)
from chanlun.exchange.price_basis import (
    attach_price_basis_metadata,
    build_provider_price_basis_metadata,
)


# Binance 文档中此主机专门用于未认证的现货市场数据。
BINANCE_SPOT_PUBLIC_API_URL = "https://data-api.binance.vision/api/v3"

# 严格结构的运行时将此修订版本与市场、符号、调整和价格量子一起进行哈希处理。每当Binance OHLC归一化语义发生变化时，需增加版本号，
# 以确保缓存的结构快照不会跨越价格基准。
BINANCE_OHLC_NORMALIZATION_REVISION = (
    "kline-precision-round-half-up-v1;native-binary64-v1"
)


# 项目频率 -> CCXT/Binance 原生时间周期。三个来源时间周期不同的条目在下载K线后本地合成。
BINANCE_KLINE_TIMEFRAMES = {
    "m": "1M",
    "w": "1w",
    "3d": "3d",
    "d": "1d",
    "12h": "12h",
    "8h": "8h",
    "6h": "6h",
    "4h": "4h",
    "3h": "1h",
    "120m": "2h",
    "60m": "1h",
    "30m": "30m",
    "15m": "15m",
    "10m": "5m",
    "5m": "5m",
    "3m": "3m",
    "2m": "1m",
    "1m": "1m",
}

BINANCE_SYNTHETIC_FREQUENCIES = frozenset({"2m", "10m", "3h"})

BINANCE_SUPPORTED_FREQUENCIES = {
    "m": "Month",
    "w": "Week",
    "3d": "3 Days",
    "d": "Day",
    "12h": "12H",
    "8h": "8H",
    "6h": "6H",
    "4h": "4H",
    "3h": "3H",
    "120m": "2H",
    "60m": "1H",
    "30m": "30m",
    "15m": "15m",
    "10m": "10m",
    "5m": "5m",
    "3m": "3m",
    "2m": "2m",
    "1m": "1m",
}


def normalize_binance_kline_frame(
    frame: pd.DataFrame | None,
    *,
    market: str,
    code: str,
) -> pd.DataFrame | None:
    """归一化 Binance OHLC 并附加严格的价格基础合约。"""

    if market not in {"currency", "currency_spot"}:
        raise ValueError(f"unsupported Binance market for price basis: {market}")
    normalized = normalize_kline_precision(frame, market, code)
    if normalized is None:
        return None
    quantum = resolve_structure_price_quantum(market, code)
    if quantum is None:
        raise ValueError(
            f"Binance structure price quantum is unavailable: {market}:{code}"
        )
    metadata = build_provider_price_basis_metadata(
        provider="binance",
        market=market,
        code=code,
        adjustment="none",
        structure_price_quantum=quantum,
        normalization_revision=BINANCE_OHLC_NORMALIZATION_REVISION,
    )
    result = attach_price_basis_metadata(normalized, metadata)
    # Binance/CCXT 的第一个 OHLCV 字段是开盘时间。消费者在移至收盘边界前必须移除未完成的尾部。
    # https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints
    result.attrs["bar_time_label"] = "start"
    return result


def configure_spot_public_market_data(exchange: Any) -> Any:
    """限制 CCXT Binance 客户端仅连接官方公开现货数据主机。"""

    api_urls = exchange.urls.get("api")
    if not isinstance(api_urls, dict) or "public" not in api_urls:
        raise RuntimeError("ccxt Binance public API URL is unavailable")
    api_urls["public"] = BINANCE_SPOT_PUBLIC_API_URL
    return exchange


def _timestamp_ms(date: str) -> int:
    return int(datetime.strptime(date, "%Y-%m-%d %H:%M:%S").timestamp()) * 1000


class BinanceMarketData(Exchange):
    """具体适配器提供其客户端、数据库和市场标识。"""

    market: str

    def default_code(self):
        return "BTC/USDT"

    def support_frequencys(self):
        return dict(BINANCE_SUPPORTED_FREQUENCIES)

    def now_trading(self, market: str):
        return True

    def stock_info(self, code: str):
        return next((s for s in self.all_stocks() if s["code"] == code), None)

    def all_stocks(self):
        if self.g_all_stocks:
            return self.g_all_stocks
        stocks = []
        for market in self.exchange.load_markets(reload=True).values():
            if market["active"] and market["quote"] == "USDT":
                code = market["base"] + "/" + market["quote"]
                stocks.append(
                    {
                        "code": code,
                        "name": code,
                        "precision": fun.reverse_decimal_to_power_of_ten(
                            market["precision"]["price"]
                        ),
                    }
                )
        self.g_all_stocks = stocks
        return stocks

    def _fetch_page(self, code, frequency, params):
        if frequency not in BINANCE_KLINE_TIMEFRAMES:
            raise ValueError(f"不支持的周期: {frequency}")
        return self.exchange.fetch_ohlcv(
            symbol=code,
            timeframe=BINANCE_KLINE_TIMEFRAMES[frequency],
            limit=1000,
            params=params,
        )

    def _kline_frame(self, rows, code, frequency, *, deduplicate=False):
        frame = pd.DataFrame(
            rows, columns=["date", "open", "high", "low", "close", "volume"]
        )
        frame["code"] = code
        frame["date"] = pd.to_datetime(
            frame["date"], unit="ms", utc=True
        ).dt.tz_convert(self.tz)
        frame = frame[["code", "date", "open", "close", "high", "low", "volume"]]
        if deduplicate:
            frame = frame.drop_duplicates(subset="date", keep="last")
        if frequency in BINANCE_SYNTHETIC_FREQUENCIES and not frame.empty:
            frame = convert_currency_kline_frequency(frame, frequency)
        return frame

    def online_klines(self, code, frequency, start_date=None, end_date=None, args=None):
        """读取一个公共页面直接进行，绕过本地数据库。"""
        params = {}
        if start_date is not None:
            params["startTime"] = _timestamp_ms(start_date)
        if end_date is not None:
            params["endTime"] = _timestamp_ms(end_date)
        frame = self._kline_frame(
            self._fetch_page(code, frequency, params), code, frequency
        )
        return normalize_binance_kline_frame(frame, market=self.market, code=code)

    def increment_klines_by_online(self, code, frequency, start_date=None, args=None):
        """回补最新的10,000根K线，或从缓存的开盘数据中向前获取。"""
        rows = []
        if start_date is None:
            params = {}
            while len(rows) < 10000:
                page = self._fetch_page(code, frequency, params)
                rows = page + rows
                if len(page) < 1000:
                    break
                end = page[0][0] - 1
                if "endTime" in params and end >= params["endTime"]:
                    raise ValueError("Binance history did not move to an earlier page")
                params = {"endTime": end}
        else:
            start = _timestamp_ms(start_date)
            while True:
                page = self._fetch_page(code, frequency, {"startTime": start})
                rows.extend(page)
                if len(page) < 1000:
                    break
                # Binance 包含在响应中的开盘时间 startTime。
                next_start = page[-1][0] + 1
                if next_start <= start:
                    raise ValueError("Binance history did not move to a later page")
                start = next_start
        if not rows:
            return None
        return self._kline_frame(rows, code, frequency, deduplicate=True)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_random(min=1, max=5),
        retry=retry_if_result(lambda result: result is None),
    )
    def klines(self, code, frequency, start_date=None, end_date=None, args=None):
        if args and args.get("use_online"):
            return self.online_klines(code, frequency, start_date, end_date, args)

        from chanlun.persistence.kline_precision_schema import KLINE_BINARY64_REVISION

        try:
            revision = KLINE_BINARY64_REVISION
            cached = self.db_exchange.klines(
                code,
                frequency,
                args={
                    "limit": 10000,
                    "precision_revision": revision,
                },
            )
            if cached.attrs.get("kline_storage_precision_revision") != revision:
                cached = cached.iloc[:0]
            # 重新读取之前的开盘以替换最后一个可能未完成的K线。
            since = None
            if not cached.empty:
                since = (
                    cached["date"]
                    .iloc[-min(2, len(cached))]
                    .strftime("%Y-%m-%d %H:%M:%S")
                )
            fresh = self.increment_klines_by_online(code, frequency, start_date=since)
            has_fresh = fresh is not None and not fresh.empty
            if has_fresh:
                self.db_exchange.insert_klines(
                    code, frequency, fresh, precision_revision=revision
                )

            if cached.empty:
                frame = fresh if has_fresh else pd.DataFrame()
            else:
                frame = cached
                if has_fresh:
                    frame = pd.concat([cached, fresh], ignore_index=True)
                frame = (
                    frame.drop_duplicates(subset="date", keep="last")
                    .sort_values("date")
                    .tail(10000)
                )
            return normalize_binance_kline_frame(frame, market=self.market, code=code)
        except Exception as exc:
            print(f"{code} - {frequency} Error : {exc}")
            return None
