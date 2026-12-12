import datetime
import time

import akshare as ak
import pandas as pd
from pytdx.exhq import TdxExHq_API

from chanlun import fun
from chanlun.config import get_data_path
from chanlun.exchange.tdx_extended import TDXExtendedMarket
from chanlun.market import Market


@fun.singleton
class ExchangeTDXHK(TDXExtendedMarket):
    """通达信香港行情。"""

    _INIT_MAX_RETRY = 3
    _MARKET = Market.HK
    _CATEGORY = 2

    @staticmethod
    def _client(*, auto_retry=True):
        return TdxExHq_API(raise_exception=True, auto_retry=auto_retry)

    def default_code(self):
        return "KH.00700"

    def support_frequencys(self):
        return {
            "y": "Y",
            "q": "Q",
            "m": "M",
            "w": "W",
            "d": "D",
            "60m": "60m",
            "30m": "30m",
            "15m": "15m",
            "5m": "5m",
            "1m": "1m",
        }

    def _adjust_klines(self, code, frequency, frame):
        return self.klines_qfq(code, frame)

    def now_trading(self, market: str):
        """返回当前是否是港股交易时间（简化判断：09:00-15:59）。"""
        return 9 <= time.localtime().tm_hour < 16

    def klines_qfq(self, code: str, klines: pd.DataFrame):
        try:
            xdxr_path = get_data_path() / "xdxr"
            xdxr_path.mkdir(exist_ok=True)
            xdxr_file = xdxr_path / f"hk_qfq_factor_{code.replace('.', '_')}.csv"
            now_day = fun.datetime_to_str(datetime.datetime.now(), "%Y-%m-%d")
            if (
                xdxr_file.is_file() is False
                or fun.timeint_to_str(int(xdxr_file.stat().st_mtime), "%Y-%m-%d")
                != now_day
            ):
                qfq_factor_df = ak.stock_hk_daily(
                    symbol=code.split(".")[1], adjust="qfq-factor"
                )
                if qfq_factor_df is not None and len(qfq_factor_df) > 0:
                    qfq_factor_df.to_csv(xdxr_file, index=False)
            else:
                qfq_factor_df = pd.read_csv(xdxr_file)

            if qfq_factor_df is None or len(qfq_factor_df) == 0:
                return klines

            qfq_factor_df["qfq_date"] = pd.to_datetime(
                qfq_factor_df["date"]
            ).dt.tz_localize(self.tz)
            qfq_factor_df["qfq_factor"] = qfq_factor_df["qfq_factor"].astype(float)
            qfq_factor_df = qfq_factor_df.drop(columns=["date"])

            # 合并 K 线与复权因子，向前填充 qfq_factor 后相乘
            df = pd.concat([klines, qfq_factor_df], axis=0)
            df["qfq_date"] = df["qfq_date"].fillna(df["date"])
            df.sort_values(by="qfq_date", inplace=True)
            df["qfq_factor"] = df["qfq_factor"].ffill()
            df.dropna(inplace=True)
            df.reset_index(drop=True, inplace=True)

            df["open"] = df["open"] * df["qfq_factor"]
            df["high"] = df["high"] * df["qfq_factor"]
            df["low"] = df["low"] * df["qfq_factor"]
            df["close"] = df["close"] * df["qfq_factor"]
            return df[["code", "date", "open", "high", "low", "close", "volume"]]
        except Exception as e:
            print(f"计算 {code} 复权异常： {e}")
            return klines
