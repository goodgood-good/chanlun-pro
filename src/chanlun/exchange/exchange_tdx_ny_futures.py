import datetime
import traceback
from typing import Dict, List, Union

import pandas as pd
import pytz
from pytdx.errors import TdxConnectionError
from pytdx.exhq import TdxExHq_API
from tenacity import retry, retry_if_result, stop_after_attempt, wait_random

from chanlun import fun
from chanlun.market import Market
from chanlun.persistence.db import db
from chanlun.exchange.exchange import Tick
from chanlun.exchange.kline_precision import normalize_kline_precision
from chanlun.persistence.file_db import FileCacheDB
from chanlun.exchange.tdx_extended import TDXExtendedMarket


@fun.singleton
class ExchangeTDXNYFutures(TDXExtendedMarket):
    """通达信纽约期货行情适配器（market=16/17，category=3）。"""

    g_all_stocks = []
    # 显示数据存在，但此适配器未通过验证的日内标签合约用于结构筛选。不要仅因未下载而拒绝它。
    screening_time_contract_verified = False

    # 连接超时与 ExchangeTDXFutures 保持一致；auto_retry=False 避免 pytdx 内部叠加重试导致 60s+ 卡顿
    _CONNECT_TIMEOUT = 5
    _INIT_MAX_RETRY = 2

    def __init__(self):
        self.tz = pytz.timezone("Asia/Shanghai")
        self.fdb = FileCacheDB()

        # @fun.singleton 缓存实例，init_failed 让调用方短路而不是再次触发超时
        self.init_failed = False
        self.market_maps = {}

        try:
            self.connect_info = db.cache_get("tdxex_connect_ip")
            if self.connect_info is None:
                self.connect_info = self.reset_tdx_ip()

            retry_count = 0
            last_error = None
            while retry_count < self._INIT_MAX_RETRY:
                try:
                    client = TdxExHq_API(raise_exception=True, auto_retry=False)
                    with client.connect(
                        self.connect_info["ip"],
                        self.connect_info["port"],
                        time_out=self._CONNECT_TIMEOUT,
                    ):
                        all_markets = client.get_markets()
                        for _m in all_markets:
                            if _m["category"] == 3 and _m["market"] in [16, 17]:
                                self.market_maps[_m["short_name"]] = {
                                    "market": _m["market"],
                                    "category": _m["category"],
                                    "name": _m["name"],
                                }
                    break
                except TdxConnectionError as e:
                    last_error = e
                    retry_count += 1
                    if retry_count < self._INIT_MAX_RETRY:
                        self.reset_tdx_ip()
            else:
                raise last_error if last_error else RuntimeError("TDX init retry exhausted")
        except Exception:
            self.init_failed = True
            print(traceback.format_exc())
            print("通达信 期货行情接口初始化失败，期货行情不可用")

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

    def all_stocks(self):
        """获取纽约期货标的列表（category=3，market 16/17），过滤无 tick 标的。"""
        if len(self.g_all_stocks) > 0:
            return self.g_all_stocks

        __all_stocks = []
        client = TdxExHq_API(raise_exception=True, auto_retry=True)
        with client.connect(self.connect_info["ip"], self.connect_info["port"]):
            start_i = 0
            count = 1000
            market_map_short_names = {
                _m_i["market"]: _m_s for _m_s, _m_i in self.market_maps.items()
            }
            while True:
                instruments = client.get_instrument_info(start_i, count)
                for _i in instruments:
                    if (
                        _i["category"] != 3
                        or _i["market"] not in market_map_short_names.keys()
                    ):
                        continue

                    __all_stocks.append(
                        {
                            "code": f"{market_map_short_names[_i['market']]}.{_i['code']}",
                            "name": _i["name"],
                        }
                    )
                start_i += count
                if len(instruments) < count:
                    break

        # 过滤无实时 tick 的标的（已下市合约），避免无效请求
        ticks = self.all_ticks()
        tick_codes = [_c for _c, _t in ticks.items()]
        __all_stocks = [_s for _s in __all_stocks if _s["code"] in tick_codes]

        self.g_all_stocks = __all_stocks
        return self.g_all_stocks

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_random(min=1, max=5),
        retry=retry_if_result(lambda _r: _r is None),
    )
    def klines(
        self,
        code: str,
        frequency: str,
        start_date: str = None,
        end_date: str = None,
        args=None,
    ) -> Union[pd.DataFrame, None]:
        """通达信不支持按时间区间查找，分页拉取后与文件缓存合并去重；夜盘时间由 fix_yp_date 修正。"""
        if args is None:
            args = {}
        if "pages" not in args.keys():
            args["pages"] = 8
        else:
            args["pages"] = int(args["pages"])

        frequency_map = {
            "y": 11,
            "q": 10,
            "m": 6,
            "w": 5,
            "d": 9,
            "60m": 3,
            "30m": 2,
            "15m": 1,
            "5m": 0,
            "1m": 8,
        }
        market, tdx_code = self.to_tdx_code(code)
        if market is None:
            print("不支持的调用参数")
            return None
        # 通达信不支持按时间区间查询；收到 start_date/end_date 时忽略它们，
        # 仍按“分页拉最新 + 文件缓存合并”返回（tv_history 后续会按窗口切片）。

        try:
            client = TdxExHq_API(raise_exception=True, auto_retry=True)
            with client.connect(self.connect_info["ip"], self.connect_info["port"]):
                klines: pd.DataFrame = self.fdb.get_tdx_klines(
                    Market.NY_FUTURES.value, code, frequency
                )
                if klines is None or len(klines) == 0:  # 空数据帧也走全量拉取
                    klines = pd.concat(
                        [
                            client.to_df(
                                client.get_instrument_bars(
                                    frequency_map[frequency],
                                    market,
                                    tdx_code,
                                    (i - 1) * 700,
                                    700,
                                )
                            )
                            for i in range(1, args["pages"] + 1)
                        ],
                        axis=0,
                        sort=False,
                    )
                    if len(klines) == 0:
                        return pd.DataFrame([])
                    klines.loc[:, "date"] = pd.to_datetime(klines["datetime"])
                    klines["date"] = klines.apply(
                        lambda x: self.fix_yp_date(code, x["date"]), axis=1
                    )
                    klines.sort_values("date", inplace=True)
                else:
                    cache_end_dt = klines.iloc[-1]["date"]
                    _fresh_pages = []
                    _bridged = False
                    for i in range(1, args["pages"] + 1):
                        _ks = client.to_df(
                            client.get_instrument_bars(
                                frequency_map[frequency],
                                market,
                                tdx_code,
                                (i - 1) * 700,
                                700,
                            )
                        )
                        if len(_ks) == 0:
                            break
                        _ks.loc[:, "date"] = pd.to_datetime(_ks["datetime"])
                        _ks["date"] = _ks.apply(
                            lambda x: self.fix_yp_date(code, x["date"]), axis=1
                        )
                        _ks.sort_values("date", inplace=True)
                        new_start_dt = _ks.iloc[0]["date"]
                        _fresh_pages.append(_ks)
                        # 新一页起始时间早于缓存末尾，说明已覆盖，无需继续
                        if cache_end_dt >= new_start_dt:
                            _bridged = True
                            break
                    if _fresh_pages:
                        if _bridged:
                            klines = pd.concat([klines] + _fresh_pages, ignore_index=True)
                        else:
                            # pages 耗尽仍未衔接: 弃陈旧缓存仅留连续新页, 防中间留洞永久落盘
                            print(
                                f"⚠ tdx_ny_futures 增量分页耗尽未衔接缓存(cache_end={cache_end_dt} < "
                                f"最旧新页={new_start_dt}), 弃陈旧缓存防留洞: {code} {frequency}"
                            )
                            klines = pd.concat(_fresh_pages, ignore_index=True)

            # 去重：分页重叠时保留最新一条
            klines = klines.drop_duplicates(["date"], keep="last").sort_values("date")
            self.fdb.save_tdx_klines(Market.NY_FUTURES.value, code, frequency, klines)

            klines.loc[:, "code"] = code
            klines.loc[:, "volume"] = klines["trade"]
            klines.loc[:, "date"] = pd.to_datetime(klines["date"]).dt.tz_localize(
                self.tz
            )
            klines.sort_values("date", inplace=True)

            klines[["volume"]] = klines[["volume"]].astype(float)

            klines = normalize_kline_precision(klines[["code", "date", "open", "close", "high", "low", "volume"]], "ny_futures", code)
            return klines
        except TdxConnectionError:
            self.reset_tdx_ip()
        except Exception as e:
            print(f"获取行情异常 {code} Exception ：{str(e)}")
            traceback.print_exc()
        finally:
            pass
        return None

    @staticmethod
    def fix_yp_date(code: str, dt: datetime.datetime):
        """纽约期货 00-05 点数据归属次一交易日（TDX 夜盘时间错位修正）。"""
        if dt.hour in [0, 1, 2, 3, 4, 5]:
            dt = dt + datetime.timedelta(days=1)
        return dt

    def ticks(self, codes: List[str]) -> Dict[str, Tick]:
        client = TdxExHq_API(raise_exception=True, auto_retry=True)
        with client.connect(self.connect_info["ip"], self.connect_info["port"]):
            return self._instrument_ticks(client, codes)

    def all_ticks(self) -> Dict[str, Tick]:
        client = TdxExHq_API(raise_exception=True, auto_retry=True)
        with client.connect(self.connect_info["ip"], self.connect_info["port"]):
            return self._futures_ticks(client, require_volume=True)

    def now_trading(self, market: str):
        """产品会话和提供商分钟数标签尚未得到确认。"""
        return None

    @staticmethod
    def __convert_date(dt: datetime.datetime):
        # 通达信日线后对齐，统一设为 00:00
        return dt.replace(hour=0, minute=0)
