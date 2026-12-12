"""图表时间轴、行情标签和等长数值列。"""

from chanlun.tools.log_util import LogUtil

_US_FREQUENCIES = frozenset({"1m", "5m", "30m"})
_LABELS = ("start", "end")
CHART_ARRAY_FIELDS = (
    "t", "o", "h", "l", "c", "v",
    "macd_dif", "macd_dea", "macd_hist", "macd_area",
    "higher_macd_dif", "higher_macd_dea", "higher_macd_hist",
    "higher_macd_raw_dif", "higher_macd_raw_dea", "higher_macd_raw_hist",
)


def align_value_columns_to_t(chart_data, symbol="", resolution=""):
    """按时间轴截断或补齐非空数值列，缺列和空列仍表示无数据。"""
    size = len(chart_data.get("t") or [])
    for field in CHART_ARRAY_FIELDS[1:]:
        values = chart_data.get(field) or []
        if values and len(values) != size:
            LogUtil.warning("[chart] 列 %s 长 %s != t %s，已对齐 %s %s",
                            field, len(values), size, symbol, resolution)
            chart_data[field] = list(values[:size]) + [None] * max(0, size - len(values))


def chart_bar_time_fields(chart_data):
    label = chart_data.get("bar_time_label")
    if label is None:
        return {}
    if label not in _LABELS:
        raise ValueError("chart bar_time_label must be start or end")
    return {"bar_time_label": label}


def attach_chart_bar_time_label(frame, *, market, frequency, exchange):
    """将实际行情适配器的约定绑定到其显示的数据帧上。

    其他市场和日历K线保持其现有的显示契约。
    一个未声明的适配器不会根据市场名称进行猜测。
    """
    if market != "us" or frequency not in _US_FREQUENCIES or frame is None:
        return frame
    declared = getattr(exchange, "kline_time_label", None)
    existing = frame.attrs.get("bar_time_label")
    if existing is not None and existing not in _LABELS:
        raise ValueError("source bar_time_label must be start or end")
    if declared is None:
        return frame
    if declared not in _LABELS:
        raise ValueError("exchange kline_time_label must be start or end")
    if existing is not None and existing != declared:
        raise ValueError("source and exchange bar time labels differ")
    result = frame.copy(deep=False)
    result.attrs = dict(frame.attrs)
    result.attrs["bar_time_label"] = declared
    return result
