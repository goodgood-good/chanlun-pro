from typing import Dict, List

import ccxt
import pytz
from tzlocal import get_localzone

from chanlun import fun
from chanlun.market import Market
from chanlun.exchange.exchange import Tick
from chanlun.exchange.exchange_binance_common import BinanceMarketData, configure_spot_public_market_data
from chanlun.exchange.exchange_db import ExchangeDB
from chanlun.http_proxy import ConfiguredProxySession
from chanlun.utils import config_get_proxy


@fun.singleton
class ExchangeBinanceSpot(BinanceMarketData):
    """
    数字货币交易所接口(现货交易)
    """

    market = Market.CURRENCY_SPOT.value
    g_all_stocks = []

    def __init__(self):
        # 此适配器仅用于市场数据。限制 CCXT 为现货是重要的：
        # ccxt.binance 否则会加载 Spot + USD-M + COIN-M 交易所元数据，
        # 因此被阻塞的期货端点可能导致工作中的公开 Spot 服务器失败。
        params = {
            "options": {
                "defaultType": "spot",
                "fetchCurrencies": False,
                "fetchMarkets": {"types": ["spot"]},
            },
            "session": ConfiguredProxySession(proxy_reader=lambda: config_get_proxy()),
        }

        # 公共现货 quotes/K-lines 无需账户凭证。不要将 API 密钥加载到此进程；适配器没有私有交易方法。
        self.exchange = configure_spot_public_market_data(ccxt.binance(params))

        self.db_exchange = ExchangeDB(self.market)

        # 使用本机时区，与 ExchangeBinance(合约) 保持一致
        self.tz = pytz.timezone(str(get_localzone()))

    def ticks(self, codes: List[str]) -> Dict[str, Tick]:
        res_ticks = {}
        _ts = self.exchange.fetch_tickers(codes)
        for _s, _t in _ts.items():
            if _t["last"] is None or _t["bid"] is None or _t["ask"] is None:
                continue
            res_ticks[_s] = Tick(
                code=_s,
                last=_t["last"],
                buy1=_t["bid"],
                sell1=_t["ask"],
                high=_t["high"],
                low=_t["low"],
                open=_t["open"],
                volume=_t["quoteVolume"],
                rate=_t["percentage"],
            )

        return res_ticks
