from pytdx.exhq import TdxExHq_API

from chanlun import fun
from chanlun.exchange.exchange import convert_overseas_tdx_kline_frequency
from chanlun.exchange.tdx_extended import TDXExtendedMarket
from chanlun.market import Market


@fun.singleton
class ExchangeTDXFX(TDXExtendedMarket):
    """通达信外汇行情。"""

    screening_time_contract_verified = False
    _PAGES = 10
    _FREQUENCIES = {**TDXExtendedMarket._FREQUENCIES, "10m": 0}
    _MARKET = Market.FX
    _CATEGORY = 4

    @staticmethod
    def _client(*, auto_retry=True):
        return TdxExHq_API(multithread=True, raise_exception=True, auto_retry=auto_retry)

    def default_code(self):
        """返回默认外汇代码"""
        return "FX.USDEUR"

    def support_frequencys(self):
        """返回支持的周期及其展示名映射"""
        return {
            "y": "Y",
            "q": "Q",
            "m": "M",
            "w": "W",
            "d": "D",
            "60m": "60m",
            "30m": "30m",
            "15m": "15m",
            "10m": "10m",
            "5m": "5m",
            "1m": "1m",
        }

    def _adjust_klines(self, code, frequency, frame):
        # 缓存中的 10m 数据仍是通达信原生 5m，每次返回前都需合成。
        if frequency == "10m":
            return convert_overseas_tdx_kline_frequency(frame, frequency)
        return frame

    def now_trading(self, market: str):
        """无已验证的仪器会话可用于此混合 FX 数据流。"""
        return None
