from typing import Dict

from pytdx.exhq import TdxExHq_API

from chanlun import fun
from chanlun.exchange.exchange import Tick
from chanlun.exchange.tdx_extended import TDXExtendedMarket
from chanlun.market import Market


@fun.singleton
class ExchangeTDXNYFutures(TDXExtendedMarket):
    """通达信纽约期货行情。"""

    screening_time_contract_verified = False
    _MARKET_IDS = {16, 17}
    _MARKET = Market.NY_FUTURES
    _CATEGORY = 3

    @staticmethod
    def _client(*, auto_retry=True):
        return TdxExHq_API(raise_exception=True, auto_retry=auto_retry)

    def default_code(self):
        return "CO.GC00W"

    def support_frequencys(self):
        return {
            "y": "Y",
            "m": "M",
            "w": "W",
            "d": "D",
            "60m": "60m",
            "30m": "30m",
            "15m": "15m",
            "5m": "5m",
            "1m": "1m",
        }

    def all_ticks(self) -> Dict[str, Tick]:
        client = self._client()
        with client.connect(self.connect_info["ip"], self.connect_info["port"]):
            return self._futures_ticks(client, require_volume=True)

    def now_trading(self, market: str):
        """产品会话和提供商分钟数标签尚未得到确认。"""
        return None
