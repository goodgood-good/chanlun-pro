"""根据独立提供的标的信息剔除上市前用于占位的零成交量记录。"""
from collections import OrderedDict
from collections.abc import Mapping
from datetime import datetime
from time import monotonic


class QmtListingBoundary:
    """绑定元数据读取；调用者持有QMT原生API锁。"""
    def __init__(self):
        self._cache = OrderedDict()

    def listing_date(self, code, provider):
        now = monotonic()
        cached = self._cache.get(code)
        if cached is not None and now < cached[0]:
            self._cache.move_to_end(code)
            return cached[1]
        listed = None
        try:
            kinds = provider.get_instrument_type(code)
            if isinstance(kinds, Mapping) and kinds.get("stock") is True and not kinds.get("index") and not kinds.get("etf"):
                details = provider.get_instrument_detail(code, False)
                symbol, market = code.split(".")
                if (isinstance(details, Mapping) and str(details.get("InstrumentID", "")).zfill(6) == symbol
                        and str(details.get("ExchangeID", "")).upper() == market):
                    value = str(details.get("OpenDate", ""))
                    # 这些值描述的是订阅/证券类别，而非日期：参见供应商的股票数据字典。
                    if len(value) == 8 and value.isdigit() and value not in {f"1970010{i}" for i in range(1, 7)}:
                        listed = datetime.strptime(value, "%Y%m%d").date()
        except Exception:
            # 缺失日期无法授权修剪任何源历史。
            listed = None
        self._cache[code] = (now + (3600 if listed is not None else 60), listed)
        self._cache.move_to_end(code)
        while len(self._cache) > 2048:
            self._cache.popitem(last=False)
        return listed


def normalize_stock_listing_rows(frame, listed, *, code):
    if listed is None or frame.empty:
        return frame
    before = frame.date.dt.date < listed
    metadata = {"qmt_listing_date": listed.isoformat(), "qmt_listing_code": code,
                "qmt_listing_source": "xtdata.get_instrument_detail.OpenDate"}
    if not before.any():
        # Listing 是独立提供证据的提供者，即使在此期间没有零成交量占位符需要移除（例如原生 30m）。
        result = frame.copy(deep=False)
        result.attrs.update(metadata, qmt_prelisting_rows_removed=0)
        return result
    if (frame.loc[before, "volume"] != 0).any():
        # 冲突的实际交易必须调查，绝不可丢弃以使破碎的历史看起来完整。
        result = frame.copy()
        result.attrs.update(metadata, qmt_listing_history_conflict=True)
        return result
    result = frame.loc[~before].copy().reset_index(drop=True)
    result.attrs.update(metadata, qmt_prelisting_rows_removed=int(before.sum()))
    return result
