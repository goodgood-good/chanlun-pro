import copy
import datetime
import traceback
import warnings
from typing import Dict, List, Union

import pandas as pd
import pytz
from pytdx.errors import TdxConnectionError
from pytdx.hq import TdxHq_API
from tenacity import retry, retry_if_result, stop_after_attempt, wait_random

from chanlun import fun
from chanlun.market import Market
from chanlun.config import get_data_path
from chanlun.persistence.db import db
from chanlun.exchange.exchange import Exchange, Tick, convert_stock_kline_frequency
from chanlun.exchange.quote_change import quote_change_rate, quote_price
from chanlun.exchange.kline_precision import normalize_kline_precision
from chanlun.exchange.trading_session import a_share_quote_session_open
from chanlun.exchange.tdx_a_codes import tdx_codes_by_bj, tdx_codes_by_error
from chanlun.exchange.tdx_history import load_tdx_history
from chanlun.persistence.file_db import FileCacheDB
from chanlun.tools import tdx_best_ip as best_ip


@fun.singleton
class ExchangeTDX(Exchange):
    """通达信沪深 A 股行情适配器（含复权处理）。"""

    def __init__(self):
        self.g_all_stocks = []
        self._stocks_by_code = {}
        try:
            # 优先从 cache 读取上次选出的最优服务器，避免每次启动都重新测速
            self.connect_info = db.cache_get("tdx_connect_ip")
            if self.connect_info is None:
                self.connect_info = self.reset_tdx_ip()
        except Exception:
            print(traceback.format_exc())
            print("通达信 沪深行情接口初始化失败，沪深行情不可用")

        self.fdb = FileCacheDB()
        self.tz = pytz.timezone("Asia/Shanghai")

    def reset_tdx_ip(self):
        """
        重新选择tdx最优ip，并返回
        """
        connect_info = best_ip.select_best_ip("stock")
        connect_info = {"ip": connect_info["ip"], "port": int(connect_info["port"])}
        db.cache_set("tdx_connect_ip", connect_info)
        self.connect_info = connect_info
        return connect_info

    def default_code(self):
        return "SH.000001"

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
        """沪深目录按代码去重，再补充北交所。连接失败只换一次服务器。"""
        if self.g_all_stocks:
            return self.g_all_stocks
        try:
            stocks = self._load_stocks()
        except TdxConnectionError:
            self.reset_tdx_ip()
            stocks = self._load_stocks()

        for code, name in tdx_codes_by_bj.items():
            stocks[code] = dict(code=code, name=name, type="stock_cn", precision=100)
        for code in tdx_codes_by_error:
            stocks.pop(code, None)
        self._stocks_by_code = stocks
        self.g_all_stocks = list(stocks.values())
        return self.g_all_stocks

    def _load_stocks(self):
        stocks = {}
        for market, prefix, classify in ((0, "SZ", self.for_sz), (1, "SH", self.for_sh)):
            client = TdxHq_API(raise_exception=True, auto_retry=True)
            with client.connect(self.connect_info["ip"], self.connect_info["port"]):
                for offset in range(0, client.get_security_count(market), 1000):
                    for row in client.get_security_list(market, offset):
                        code = f"{prefix}.{row['code']}"
                        if code in stocks:
                            continue
                        kind = classify(row["code"])
                        if kind not in {"bond_cn", "undefined", "stockB_cn"}:
                            stocks[code] = dict(code=code, name=row["name"], type=kind,
                                                precision=100 if kind == "stock_cn" else 1000)
        return stocks

    def to_tdx_code(self, code):
        """上证指数在通达信目录中使用 999999。"""
        if code == "SH.000001":
            code = "SH.999999"
        market = {"SH.": 1, "SZ.": 0, "BJ.": 2}.get(code[:3])
        if market == 2:
            return market, code[-6:], "stock_cn"
        stock = self.stock_info(code) if market is not None else None
        return market, code[-6:], stock["type"] if stock else None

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
        """获取 K 线数据，不支持按时间区间筛选（通达信接口限制），通过分页拉取最新 N*700 条。"""
        args = args or {}
        fq = args.get("fq", "qfq")
        # 周线由复权后的日线合成，需要更多原始数据。
        pages = 12 if frequency == "w" else int(args.get("pages", 8))
        frequency_map = {
            "y": 11,
            "m": 6,
            "w": 9,
            "d": 9,
            "120m": 3,
            "60m": 3,
            "30m": 2,
            "15m": 1,
            "10m": 0,
            "5m": 0,
            "2m": 8,
            "1m": 8,
        }
        market, tdx_code, _type = self.to_tdx_code(code)
        if market is None or _type is None:
            return None

        try:
            client = TdxHq_API(raise_exception=True, auto_retry=True)
            with client.connect(self.connect_info["ip"], self.connect_info["port"]):
                get_bars = client.get_index_bars if "index" in _type else client.get_security_bars

                def read_page(offset, size):
                    return client.to_df(get_bars(frequency_map[frequency], market, tdx_code, offset, size))

                ks = load_tdx_history(self.fdb, Market.A.value, code, frequency, pages, read_page)
            if ks.empty:
                return ks
            ks.loc[:, "code"] = code
            ks.loc[:, "volume"] = ks["vol"]

            ks["date"] = ks["date"].dt.tz_localize(self.tz)
            # 日线及以上统一设为 15:00（A 股收盘），便于与分钟线时间轴对齐
            if frequency in ["d", "w", "m", "q", "y"]:
                ks["date"] = ks["date"].apply(lambda _d: _d.replace(hour=15, minute=0))

            # 月线时间戳规整到月初，年线规整到年初，保持惯例
            if frequency == "m":
                ks["date"] = ks["date"].apply(lambda _d: _d.replace(day=1))
            if frequency == "y":
                ks["date"] = ks["date"].apply(lambda _d: _d.replace(month=1, day=1))
            ks = ks.drop_duplicates(["date"], keep="last").sort_values("date")

            if fq in ["qfq", "hfq"]:
                ks = self.klines_fq(ks, self.xdxr(market, code, tdx_code), fq)

            ks.reset_index(inplace=True)
            if frequency in ["w", "120m", "10m", "2m"]:
                ks = convert_stock_kline_frequency(ks, frequency)

            ks = ks[["code", "date", "open", "close", "high", "low", "volume"]]
            ks = normalize_kline_precision(ks, "a", code)
            return ks
        except TdxConnectionError:
            print("连接失败，重新选择最优服务器")
            self.reset_tdx_ip()
        except Exception as e:
            print(f"获取行情异常 {code} Exception ：{str(e)}")
            print(traceback.format_exc())
        return None

    def stock_info(self, code: str) -> Union[Dict, None]:
        self.all_stocks()
        return self._stocks_by_code.get(code)

    def ticks(self, codes: List[str]) -> Dict[str, Tick]:
        """每批最多 80 个标的。市场和代码共同标识报价，避免沪深同号串用价格单位。"""
        requested = {}
        for code in codes:
            market, symbol, kind = self.to_tdx_code(code)
            if market in (0, 1):
                requested[market, symbol] = (code, kind)
        if not requested:
            return {}

        ticks = {}
        client = TdxHq_API(raise_exception=True, auto_retry=True)
        with client.connect(self.connect_info["ip"], self.connect_info["port"]):
            keys = list(requested)
            for i in range(0, len(keys), 80):
                try:
                    quotes = client.get_security_quotes(keys[i:i + 80])
                except Exception as exc:
                    print(f"获取数据失败: {exc}")
                    continue
                for quote in quotes:
                    item = requested.get((quote["market"], quote["code"]))
                    if item is None:
                        continue
                    code, kind = item
                    # 通达信 ETF 报价需要按十倍比例换算，保持原始行情对象不变。
                    divisor = 10 if kind == "etf_cn" else 1
                    reference = quote_price(quote.get("last_close"))
                    if reference is not None:
                        reference /= divisor
                    price = quote["price"] / divisor
                    ticks[code] = Tick(
                        code=code, last=price, buy1=quote["bid1"] / divisor,
                        sell1=quote["ask1"] / divisor, low=quote["low"] / divisor,
                        high=quote["high"] / divisor, volume=quote["vol"],
                        open=quote["open"] / divisor, reference_price=reference,
                        rate=quote_change_rate(price, reference, positive_reference=False),
                    )
        return ticks

    def now_trading(self, market: str):
        return a_share_quote_session_open(datetime.datetime.now())

    @staticmethod
    def for_sz(code):
        """深市代码分类
        参数
            code {[type]} -- [描述]
        返回值
            [type] -- [描述]
        """

        if str(code)[:2] in ["00", "30", "02"]:
            return "stock_cn"
        elif str(code)[:2] in ["39"]:
            return "index_cn"
        elif str(code)[:2] in ["15", "16"]:
            return "etf_cn"
        elif str(code)[:3] in [
            "101",
            "104",
            "105",
            "106",
            "107",
            "108",
            "109",
            "111",
            "112",
            "114",
            "115",
            "116",
            "117",
            "118",
            "119",
            "123",
            "127",
            "128",
            "131",
            "139",
        ]:
            # 10xxxx 国债现货
            # 11xxxx 债券
            # 12xxxx 可转换债券

            # 123
            # 127
            # 12xxxx 国债回购
            return "bond_cn"

        elif str(code)[:2] in ["20"]:
            return "stockB_cn"
        else:
            return "undefined"

    @staticmethod
    def for_sh(code):
        if str(code)[0] == "6":
            return "stock_cn"
        elif str(code)[:3] in ["000", "880", "999"]:
            return "index_cn"
        elif str(code)[:2] in ["51", "58"]:
            return "etf_cn"
        # 110×××120×××企业债券；
        # 129×××100×××可转换债券；
        # 113A股对应可转债 132
        elif str(code)[:3] in [
            "102",
            "110",
            "113",
            "120",
            "122",
            "124",
            "130",
            "132",
            "133",
            "134",
            "135",
            "136",
            "140",
            "141",
            "143",
            "144",
            "147",
            "148",
        ]:
            return "bond_cn"
        else:
            return "undefined"

    def xdxr(self, market: int, project_code: str, code: str):
        """
        读取除权除息信息
        """
        xdxr_path = get_data_path() / "xdxr"
        xdxr_path.mkdir(exist_ok=True)
        xdxr_file = xdxr_path / f"new_xdxr_{market}_{project_code}.pkl"
        now_day = fun.datetime_to_str(datetime.datetime.now(), "%Y-%m-%d")
        need_update = False  # 判断是否需要更新
        if (
            xdxr_file.is_file() is False
            or fun.timeint_to_str(int(xdxr_file.stat().st_mtime), "%Y-%m-%d") != now_day
        ):
            need_update = True
        if need_update:
            client = TdxHq_API(raise_exception=True, auto_retry=True)
            with client.connect(self.connect_info["ip"], self.connect_info["port"]):
                data = client.to_df(client.get_xdxr_info(market, code))
            if len(data) > 0:
                data.loc[:, "date"] = (
                    data["year"].map(str)
                    + "-"
                    + data["month"].map(str)
                    + "-"
                    + data["day"].map(str)
                )
                data["date"] = pd.to_datetime(data["date"])
            data.to_pickle(str(xdxr_file))
        else:
            data = pd.read_pickle(str(xdxr_file))

        return data

    def klines_fq(self, fq_klines: pd.DataFrame, xdxr_data, fq_type: str):
        """对 K 线进行前复权（qfq）或后复权（hfq）处理，先处理扩缩股（category=11），再处理分红配股（category=1）。"""
        if len(xdxr_data) == 0:
            return fq_klines

        suogu_info = copy.deepcopy(xdxr_data.query("category==11"))
        if len(suogu_info) > 0:
            # 扩缩股：对事件日期之前的历史价格除以 suogu 系数，成交量乘以 suogu（保持总额不变）
            suogu_info.loc[:, "idx_date"] = (
                suogu_info["date"].dt.tz_localize(self.tz).dt.tz_convert("UTC")
            )
            suogu_info.set_index("idx_date", inplace=True)

            fq_klines = fq_klines.assign(if_trade=1)
            fq_klines.loc[:, "idx_date"] = fq_klines["date"].dt.tz_convert("UTC")
            fq_klines.set_index("idx_date", inplace=True)

            # 对每个扩缩股事件，将日期之前的行情数据除以suogu值
            for idx, row in suogu_info.iterrows():
                if "suogu" in row and row["suogu"] > 0:
                    # 找到该日期之前的所有K线数据
                    before_data = fq_klines.loc[fq_klines.index < idx]
                    if len(before_data) > 0:
                        for col in ["open", "high", "low", "close"]:
                            if col in before_data.columns:
                                fq_klines.loc[fq_klines.index < idx, col] = (
                                    fq_klines.loc[fq_klines.index < idx, col]
                                    / row["suogu"]
                                )
                        if "volume" in before_data.columns:
                            fq_klines.loc[fq_klines.index < idx, "volume"] = (
                                fq_klines.loc[fq_klines.index < idx, "volume"]
                                * row["suogu"]
                            )
                        elif "vol" in before_data.columns:
                            fq_klines.loc[fq_klines.index < idx, "vol"] = (
                                fq_klines.loc[fq_klines.index < idx, "vol"]
                                * row["suogu"]
                            )

            fq_klines = fq_klines.reset_index(drop=True)
            fq_klines = fq_klines.drop(columns=["idx_date"], errors="ignore")

        # 再处理除权除息数据（分红/配股/送转股，category=1）
        info = copy.deepcopy(xdxr_data.query("category==1"))
        if len(info) == 0:
            return fq_klines
        info.loc[:, "idx_date"] = (
            info["date"].dt.tz_localize(self.tz).dt.tz_convert("UTC")
        )
        info.set_index("idx_date", inplace=True)

        # 若未经过扩缩股处理，需补建 idx_date 索引用于后续 concat 对齐
        if "idx_date" not in fq_klines.columns:
            fq_klines = fq_klines.assign(if_trade=1)
            fq_klines.loc[:, "idx_date"] = fq_klines["date"].dt.tz_convert("UTC")
            fq_klines.set_index("idx_date", inplace=True)

        if len(info) > 0:
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", category=FutureWarning)
                data = pd.concat(
                    [
                        fq_klines,
                        info.loc[
                            fq_klines.index[0] : fq_klines.index[-1], ["category"]
                        ],
                    ],
                    axis=1,
                )
                data["if_trade"].fillna(value=0, inplace=True)
                data = data.fillna(method="ffill")
                data = pd.concat(
                    [
                        data,
                        info.loc[
                            fq_klines.index[0] : fq_klines.index[-1],
                            ["fenhong", "peigu", "peigujia", "songzhuangu"],
                        ],
                    ],
                    axis=1,
                )
        else:
            data = pd.concat(
                [
                    fq_klines,
                    info.loc[
                        :, ["category", "fenhong", "peigu", "peigujia", "songzhuangu"]
                    ],
                ],
                axis=1,
            )

        data = data.fillna(0)

        # 前日收盘价 = (前收盘*10 - 分红 + 配股价*配股数) / (10 + 配股数 + 送转股数)
        data["preclose"] = (
            data["close"].shift(1) * 10
            - data["fenhong"]
            + data["peigu"] * data["peigujia"]
        ) / (10 + data["peigu"] + data["songzhuangu"])

        # 前复权：adj 从最新往历史累积，历史价格乘以 adj 使最新价保持原始价格
        if fq_type == "qfq":
            data["adj"] = (
                (data["preclose"].shift(-1) / data["close"]).fillna(1)[::-1].cumprod()
            )
            for col in ["open", "high", "low", "close"]:
                data[col] = round(data[col] * data["adj"], 3)

        # 后复权：adj 从历史往最新累积，历史价格除以 adj 还原未复权基准
        if fq_type == "hfq":
            data["adj"] = (
                (data["close"] / data["preclose"].shift(-1))
                .cumprod()
                .shift(1)
                .fillna(1)
            )
            for col in ["open", "high", "low", "close"]:
                data[col] = round(data[col] / data["adj"], 3)

        data = data.query("if_trade==1 and open != 0")

        return data[["code", "date", "open", "close", "high", "low", "volume"]]
