"""通达信扩展行情共用连接、证券目录、历史分页和实时报价。"""

import pytz
from pytdx.errors import TdxConnectionError
from tenacity import retry, retry_if_result, stop_after_attempt, wait_random

from chanlun.exchange.exchange import Exchange, Tick
from chanlun.exchange.kline_precision import normalize_kline_precision
from chanlun.exchange.quote_change import quote_change_rate, quote_price
from chanlun.exchange.tdx_history import load_tdx_history
from chanlun.market import Market
from chanlun.persistence.db import db
from chanlun.persistence.file_db import FileCacheDB
from chanlun.tools import tdx_best_ip
from chanlun.tools.log_util import LogUtil


class TDXExtendedMarket(Exchange):
    _CONNECT_TIMEOUT = 5
    _INIT_MAX_RETRY = 2
    _MARKET_IDS = None
    _PAGES = 8
    _FREQUENCIES = {
        "y": 11, "q": 10, "m": 6, "w": 5, "d": 9,
        "60m": 3, "30m": 2, "15m": 1, "5m": 0, "1m": 8,
    }

    def __init__(self):
        self.tz = pytz.timezone("Asia/Shanghai")
        self.fdb = FileCacheDB()
        self.g_all_stocks = []
        self._stocks_by_code = {}
        self.init_failed = False
        self.connect_info = None
        self.market_maps = {}
        try:
            self.connect_info = db.cache_get("tdxex_connect_ip") or self.reset_tdx_ip()
            self._load_markets()
        except Exception:
            # 外汇初始化失败必须向上传播，避免单例缓存失败的实例。
            if self._MARKET == Market.FX:
                raise
            self.init_failed = True
            LogUtil.exception("通达信 %s 行情接口初始化失败", self._MARKET.value)

    def _load_markets(self):
        hk = self._MARKET == Market.HK
        for attempt in range(self._INIT_MAX_RETRY):
            try:
                client = self._client(auto_retry=hk)
                options = {} if hk else {"time_out": self._CONNECT_TIMEOUT}
                with client.connect(self.connect_info["ip"], self.connect_info["port"], **options):
                    markets = client.get_markets()
                self.market_maps = {
                    item["short_name"]: {key: item[key] for key in ("market", "category", "name")}
                    for item in markets if item["category"] == self._CATEGORY
                    and (self._MARKET_IDS is None or item["market"] in self._MARKET_IDS)
                }
                if self._MARKET == Market.FX and not self.market_maps:
                    raise TdxConnectionError("FX market catalog is unavailable")
                return
            except Exception as exc:
                # 港股还需处理未被 pytdx 包装的套接字超时。
                if attempt + 1 == self._INIT_MAX_RETRY or not (hk or isinstance(exc, TdxConnectionError)):
                    raise
                self.reset_tdx_ip()

    def reset_tdx_ip(self):
        server = tdx_best_ip.select_best_ip("future")
        connection = {"ip": server["ip"], "port": int(server["port"])}
        db.cache_set("tdxex_connect_ip", connection)
        self.connect_info = connection
        return connection

    def to_tdx_code(self, code):
        parts = str(code).split(".")
        return self.market_maps[parts[0]]["market"], parts[1]

    def all_stocks(self):
        if self.g_all_stocks:
            return self.g_all_stocks
        if self.init_failed or not self.connect_info or not self.market_maps:
            return []

        prefixes = {info["market"]: key for key, info in self.market_maps.items()}
        client = self._client()
        stocks = {}
        with client.connect(self.connect_info["ip"], self.connect_info["port"]):
            offset = 0
            while True:
                rows = client.get_instrument_info(offset, 1000)
                for row in rows:
                    if row["category"] != self._CATEGORY or row["market"] not in prefixes:
                        continue
                    code = f"{prefixes[row['market']]}.{row['code']}"
                    stocks.setdefault(code, {"code": code, "name": row["name"]})
                if len(rows) < 1000:
                    break
                offset += 1000

        if self._MARKET == Market.NY_FUTURES and stocks:
            # 纽约期货只保留有实时报价的合约。
            ticks = self.all_ticks()
            stocks = {code: row for code, row in stocks.items() if code in ticks}
        self._stocks_by_code = stocks
        self.g_all_stocks = list(stocks.values())
        return self.g_all_stocks

    def stock_info(self, code: str):
        self.all_stocks()
        stock = self._stocks_by_code.get(code)
        return dict(stock) if stock else None

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_random(min=1, max=5),
        retry=retry_if_result(lambda result: result is None),
    )
    def klines(self, code: str, frequency: str, start_date=None, end_date=None, args=None):
        """通达信按页取最新行情，日期范围由上层裁剪。"""
        pages = int((args or {}).get("pages", self._PAGES))
        market, symbol = self.to_tdx_code(code)
        if market is None:
            return None

        try:
            client = self._client()
            with client.connect(self.connect_info["ip"], self.connect_info["port"]):
                def read_page(offset, size):
                    return client.to_df(client.get_instrument_bars(
                        self._FREQUENCIES[frequency], market, symbol, offset, size,
                    ))

                raw = load_tdx_history(self.fdb, self._MARKET.value, code, frequency, pages, read_page)
            if raw.empty:
                return raw
            frame = raw[["open", "close", "high", "low"]].copy()
            frame.insert(0, "date", raw["date"].dt.tz_localize(self.tz))
            frame.insert(0, "code", code)
            frame["volume"] = raw["amount"] if self._MARKET == Market.HK else raw["trade"].astype(float)
            result = self._adjust_klines(code, frequency, frame)
            return normalize_kline_precision(result, self._MARKET.value, code)
        except TdxConnectionError:
            self.reset_tdx_ip()
        except Exception:
            LogUtil.exception("通达信 %s 获取行情失败 %s %s", self._MARKET.value, code, frequency)
        return None

    def _adjust_klines(self, code, frequency, frame):
        return frame

    def ticks(self, codes):
        fx = self._MARKET == Market.FX
        client = self._client(auto_retry=not fx)
        options = {"time_out": self._CONNECT_TIMEOUT} if fx else {}
        with client.connect(self.connect_info["ip"], self.connect_info["port"], **options):
            return self._instrument_ticks(client, codes)

    def _instrument_ticks(self, client, codes):
        ticks = {}
        for code in codes:
            market, symbol = self.to_tdx_code(code)
            if market is None:
                continue
            rows = client.get_instrument_quote(market, symbol)
            if rows:
                quote = rows[0]
                ticks[code] = Tick(
                    code=code,
                    last=quote["price"],
                    buy1=quote["bid1"],
                    sell1=quote["ask1"],
                    low=quote["low"],
                    high=quote["high"],
                    volume=quote["zongliang"],
                    open=quote["open"],
                    reference_price=quote_price(quote.get("pre_close")),
                    rate=quote_change_rate(quote["price"], quote.get("pre_close")),
                )
        return ticks

    def _futures_ticks(self, client, *, require_volume):
        ticks = {}
        for prefix, info in self.market_maps.items():
            start = 0
            while True:
                rows = client.get_instrument_quote_list(
                    info["market"], info["category"], start=start, count=80
                )
                for quote in rows:
                    if quote["MaiChu"] == 0 or (
                        require_volume and quote["ZongLiang"] == 0
                    ):
                        continue
                    code = f"{prefix}.{quote['code']}"
                    ticks[code] = Tick(
                        code=code,
                        last=quote["MaiChu"],
                        buy1=quote["MaiRuJia"],
                        sell1=quote["MaiChuJia"],
                        low=quote["ZuiDi"],
                        high=quote["ZuiGao"],
                        volume=quote["ZongLiang"],
                        open=quote["JinKai"],
                        reference_price=quote_price(quote.get("ZuoJie")),
                        rate=quote_change_rate(quote["MaiChu"], quote.get("ZuoJie")),
                    )
                if len(rows) < 80:
                    break
                start += 80
        return ticks
