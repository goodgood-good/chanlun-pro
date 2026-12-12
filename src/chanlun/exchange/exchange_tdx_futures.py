import datetime
from typing import Dict

from pytdx.exhq import TdxExHq_API

from chanlun import fun
from chanlun.exchange.exchange import Tick, convert_tdx_futures_kline_frequency
from chanlun.exchange.trading_session import futures_quote_session_open
from chanlun.exchange.tdx_extended import TDXExtendedMarket
from chanlun.market import Market


@fun.singleton
class ExchangeTDXFutures(TDXExtendedMarket):
    """通达信期货行情接口。"""

    # 香港金融期货、郑商所、大商所、上期所、商品指数、中金所、广期所。
    _MARKET_IDS = {23, 28, 29, 30, 42, 47, 66}
    _FREQUENCIES = {**TDXExtendedMarket._FREQUENCIES, "2m": 8, "3m": 8}
    _MARKET = Market.FUTURES
    _CATEGORY = 3

    @staticmethod
    def _client(*, auto_retry=True):
        return TdxExHq_API(raise_exception=True, auto_retry=auto_retry)

    def default_code(self):
        return "QS.RBL8"

    def support_frequencys(self):
        return {
            "m": "M",
            "w": "W",
            "d": "D",
            "60m": "60m",
            "30m": "30m",
            "15m": "15m",
            "5m": "5m",
            "3m": "3m",
            "2m": "2m",
            "1m": "1m",
        }

    def _adjust_klines(self, code, frequency, frame):
        if frequency in {"y", "q", "m", "w", "d"}:
            frame["date"] = frame["date"].map(lambda date: date.replace(hour=23, minute=0))
        if frequency in {"2m", "3m"}:
            return convert_tdx_futures_kline_frequency(frame, frequency)
        return frame

    def all_ticks(self) -> Dict[str, Tick]:
        client = self._client()
        with client.connect(self.connect_info["ip"], self.connect_info["port"]):
            return self._futures_ticks(client, require_volume=False)

    def now_trading(self, market: str):
        return futures_quote_session_open(datetime.datetime.now())
