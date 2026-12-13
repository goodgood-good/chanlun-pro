"""图表、选股和持仓复核共用的价格边界与反向点顺序。"""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING

import numpy as np

from chanlun.core.segment_evidence import _tick


def price_ticks(prices, quantum: Decimal) -> np.ndarray:
    """按线段的 HALF_UP 口径批量取价，半档附近回到原始十进制值。"""
    if not quantum.is_finite() or quantum <= 0:
        raise ValueError("价格最小单位无效")
    raw = np.asarray(prices)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        scaled = raw.astype(float, copy=False) / float(quantum)
    if scaled.ndim != 1 or not np.isfinite(scaled).all() or (scaled < 0).any():
        raise ValueError("行情价格无效")
    if ((scaled >= 2**52).any() or raw.dtype.kind == "f" and raw.itemsize != 8
            or raw.dtype.kind in "iu" and (raw >= 2**53).any()):
        # 单精度转为双精度会暴露额外尾数，可能改变半档取整。超大档位也需保留 Python 整数。
        return np.array([_tick(value, quantum) for value in raw], dtype=object)
    floor = np.floor(scaled)
    fraction = scaled - floor
    ticks = (floor + (fraction >= 0.5)).astype(np.int64)
    for i in np.flatnonzero(np.abs(fraction - 0.5) <= np.spacing(scaled) * 4):
        ticks[i] = _tick(raw[i], quantum)
    return ticks


def first_break(ticks, start: int, threshold: int, trigger: str) -> int | None:
    """返回首次严格越界的下标。触及边界不触发已确认点的失效条件。"""
    if trigger not in ("lt", "gt"):
        raise ValueError("结构失效条件无效")
    values = ticks[start:]
    crossed = values < threshold if trigger == "lt" else values > threshold
    if not crossed.size:
        return None
    index = int(crossed.argmax())
    return start + index if crossed[index] else None


def first_holding_break(frame, *, bound_cutoff, cutoff, quantum, stop_price):
    """只复核绑定之后、当前截止以内的收盘，提醒与配图都取首次越界。"""
    times = frame.date.array.as_unit("s").asi8
    start, end = times.searchsorted([bound_cutoff, cutoff], side="right")
    lows = price_ticks(frame.low.to_numpy()[start:end], quantum)
    # 新旧报价精度不同时，严格小于原价等价于小于向上取整后的档位。
    threshold = int((stop_price / quantum).to_integral_value(rounding=ROUND_CEILING))
    crossing = first_break(lows, 0, threshold, "lt")
    if crossing is None:
        return None
    index = start + crossing
    return int(times[index]), float(frame.low.iat[index])


def reverse_order(point):
    """先看反向点何时可知，同时可知时按拐点时间和标识稳定排序。"""
    return point["available_at"], point["anchor_at"], point["point_id"]
