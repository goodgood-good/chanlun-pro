"""显式区分不同精度的缓存表，旧 FLOAT 记录保留原有含义。

原始的binary64数据生成过程仅基于提供商的读取数据进行。其表格开始时是空的：没有旧价格被复制、四舍五入，也没有通过类型转换进行验证。
默认读者仍能看到原始表和原始历史。
"""
import hashlib

KLINE_BINARY64_REVISION = "binary64_native_v1"


def precision_table_name(table_name, market, precision_revision):
    if precision_revision is None:
        return table_name
    if precision_revision != KLINE_BINARY64_REVISION:
        raise ValueError("unsupported kline precision revision")
    if market not in {"currency", "currency_spot"}:
        raise ValueError("native precision cache is only enabled for Binance markets")
    suffix = "_p64_v1"
    if len(table_name) + len(suffix) > 64:
        table_name = table_name[:48] + "_" + hashlib.sha256(table_name.encode()).hexdigest()[:8]
    return table_name + suffix
