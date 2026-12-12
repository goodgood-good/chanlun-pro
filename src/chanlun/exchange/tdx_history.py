"""通达信行情按页倒序读取，按行情时间正序缓存。"""

import pandas as pd

from chanlun.market import Market
from chanlun.tools.log_util import LogUtil


def _bar_dates(raw, market, code, frequency):
    """衔接缓存前先将供应商时间转换为缓存使用的本地时间。"""
    # 国内期货部分历史页混用日期、分钟和带秒时间戳。
    dates = pd.to_datetime(raw, format="mixed")
    if dates.isna().any():
        raise ValueError("通达信行情页含无效时间")
    if market == Market.A.value and frequency.endswith("m"):
        lunch = (dates.dt.hour == 13) & (dates.dt.minute == 0)
        return dates.mask(lunch, dates - pd.Timedelta(minutes=90))
    if market == Market.FUTURES.value:
        night = dates.dt.hour >= (17 if code.startswith("PR") else 21)
        return dates.mask(night, dates - pd.Timedelta(days=1))
    if market == Market.NY_FUTURES.value:
        return dates.mask(dates.dt.hour < 6, dates + pd.Timedelta(days=1))
    return dates


def load_tdx_history(cache, market, code, frequency, pages, read_page):
    """仅在新页与本地末根衔接时合并历史。缓存始终保存未复权、未重采样的原始周期。"""
    cached = cache.get_tdx_klines(market, code, frequency)
    last = cached["date"].iloc[-1] if cached is not None and not cached.empty else None
    volume = {Market.A.value: "vol", Market.HK.value: "amount"}.get(market, "trade")
    fresh = []
    bridged = False
    for page in range(pages):
        frame = read_page(page * 700, 700)
        if frame.empty:
            break
        if not {"datetime", "open", "close", "high", "low", volume}.issubset(frame.columns):
            raise ValueError("通达信行情页缺少时间、价格或成交量列")
        frame["date"] = _bar_dates(frame["datetime"], market, code, frequency)
        fresh.append(frame)
        if last is not None and frame["date"].min() <= last:
            bridged = True
            break

    if not fresh:
        # 读取缓存时已去掉可能未收盘的末根，行情源无返回时回写会逐次截短历史。
        return cached.copy() if last is not None else pd.DataFrame()
    if bridged:
        fresh.insert(0, cached)
    elif last is not None:
        LogUtil.warning("通达信分页未衔接缓存，仅使用连续新页 %s %s %s", market, code, frequency)
    data = pd.concat(fresh, ignore_index=True).drop_duplicates("date", keep="last").sort_values("date")
    cache.save_tdx_klines(market, code, frequency, data)
    return data
