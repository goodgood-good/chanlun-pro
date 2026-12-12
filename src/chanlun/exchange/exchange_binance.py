from typing import Dict, List

import ccxt
import pytz
from tzlocal import get_localzone

from chanlun import fun
from chanlun.market import Market
from chanlun.exchange.exchange import Tick
from chanlun.exchange.exchange_binance_common import BinanceMarketData
from chanlun.exchange.exchange_db import ExchangeDB
from chanlun.http_proxy import ConfiguredProxySession
from chanlun.utils import config_get_proxy


@fun.singleton
class ExchangeBinance(BinanceMarketData):
    """
    数字货币交易所接口
    """

    market = Market.CURRENCY.value
    g_all_stocks = []

    def __init__(self):
        params = {"options": {"fetchCurrencies": False},
                  "session": ConfiguredProxySession(proxy_reader=lambda: config_get_proxy())}

        # binanceusdm：币安 U 本位合约（永续/交割），区别于现货 ccxt.binance
        self.exchange = ccxt.binanceusdm(params)

        self.db_exchange = ExchangeDB(self.market)

        # 使用本机时区，让 K 线时间戳与用户本地时间一致（避免强制转上海时区影响非中国用户）
        self.tz = pytz.timezone(str(get_localzone()))

    def ticks(self, codes: List[str]) -> Dict[str, Tick]:
        res_ticks = {}
        _ts = self.exchange.fetch_tickers(codes)
        for _s, _t in _ts.items():
            if _t["last"] is None:
                continue
            _c = _s.split(":")[0]
            res_ticks[_c] = Tick(
                code=_c,
                last=_t["last"],
                buy1=_t["last"],
                sell1=_t["last"],
                high=_t["high"],
                low=_t["low"],
                open=_t["open"],
                volume=_t["quoteVolume"],
                rate=_t["percentage"],
            )

        return res_ticks
