"""跨市场统一的已收盘 K 线边界处理。"""

from __future__ import annotations

from copy import deepcopy

import pandas as pd


def bar_epoch_seconds(dates):
    """整秒行情批量转为 Unix 秒，其他输入保留原有的逐值时间戳语义。"""
    if isinstance(dates.dtype, pd.DatetimeTZDtype) and not dates.hasnans:
        seconds = dates.array.as_unit("s")
        if seconds.as_unit(dates.dtype.unit).equals(dates.array):
            return seconds.asi8.tolist()
    return [int(stamp.timestamp()) for stamp in dates]


def frame_time_metadata(frame):
    """只复制行情源明确提供的时间口径和本帧实际包含的辅助事件。"""
    metadata = {}
    if "source_time_contract" in frame.attrs:
        metadata["source_time_contract"] = deepcopy(frame.attrs["source_time_contract"])
    if "source_auxiliary_events" in frame.attrs:
        events = frame.attrs["source_auxiliary_events"]
        stamps = set(bar_epoch_seconds(pd.DatetimeIndex(frame["date"]))) if events else set()
        metadata["source_auxiliary_events"] = [
            deepcopy(event) for event in events
            if isinstance(event, dict) and type(event.get("time")) is int and event["time"] in stamps
        ]
    return metadata


def frequency_to_minutes(frequency: str) -> int | float | None:
    """返回秒级或分钟级周期的分钟宽度，其他周期返回 ``None``。"""

    value = str(frequency).strip().lower()
    if value.endswith("s"):
        try:
            return max(int(value[:-1]), 1) / 60.0
        except ValueError:
            return None
    if value.endswith("m"):
        try:
            return max(int(value[:-1]), 1)
        except ValueError:
            return None
    return None


def _timestamp_at(value: object | None, reference: pd.Timestamp) -> pd.Timestamp:
    """把观测时刻投影到行情标签的时区口径。"""

    if value is None:
        return (
            pd.Timestamp.now(tz=reference.tz)
            if reference.tz is not None
            else pd.Timestamp.now()
        )
    try:
        observed = pd.Timestamp(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("as_of must be a valid datetime") from exc
    if pd.isna(observed):
        raise ValueError("as_of must be a valid datetime")
    if reference.tz is None:
        return observed.tz_localize(None) if observed.tz is not None else observed
    if observed.tz is None:
        return observed.tz_localize(reference.tz)
    return observed.tz_convert(reference.tz)


def drop_unclosed_last_bar(
    frame: pd.DataFrame,
    frequency: str,
    *,
    time_label: str = "start",
    as_of: object | None = None,
) -> pd.DataFrame:
    """返回在冻结观测时刻已经完整收盘的连续前缀。

    端点标签的收盘时刻就是标签本身；起点标签的收盘时刻为标签加一个周期。函数
    只从尾部裁剪，历史会话缺口不会导致已收盘 K 线被误删。显式传入 ``as_of``
    可以确保一次多周期计算即使跨过新的收盘边界，也始终使用同一因果截面。
    """

    if time_label not in {"start", "end"}:
        raise ValueError("time_label must be start or end")
    minutes = frequency_to_minutes(frequency)
    if minutes is None or frame is None or len(frame) == 0:
        return frame
    dates = frame["date"]
    last = pd.Timestamp(dates.iloc[-1])
    if pd.isna(last):
        raise ValueError("bar timestamps must be valid datetimes")
    # 一次裁剪只读取一次时钟，以免计算过程中跨过下一收盘边界。
    observed = _timestamp_at(as_of, last)
    cutoff = observed if time_label == "end" else observed - pd.Timedelta(minutes=minutes)
    if last <= cutoff:
        return frame
    if pd.api.types.is_datetime64_any_dtype(dates) and dates.is_monotonic_increasing:
        return frame.iloc[:dates.searchsorted(cutoff, side="right")]

    end = len(frame) - 1
    while end:
        stamp = pd.Timestamp(dates.iloc[end - 1])
        if pd.isna(stamp):
            raise ValueError("bar timestamps must be valid datetimes")
        if stamp <= _timestamp_at(cutoff, stamp):
            break
        end -= 1
    return frame.iloc[:end]


def normalize_completed_bar_labels(
    frame: pd.DataFrame,
    frequency: str,
    *,
    time_label: str,
) -> pd.DataFrame:
    """返回基于一个标准完成K线时间戳轴的分钟K线。

    某些提供者按开盘边界标记K线，而QMT按完成边界标记。结构时间戳跨越不同频率，因此交易系统绝不可混用两种约定。
    调用者首先使用提供者约定移除任何未闭合的尾部，然后通过本函数将保留的起始标签标准化为其完成时间。
    """

    if time_label not in {"start", "end"}:
        raise ValueError("time_label must be start or end")
    minutes = frequency_to_minutes(frequency)
    if frame is None or len(frame) == 0 or minutes is None or time_label == "end":
        return frame
    if "date" not in frame.columns:
        raise ValueError("bar frame requires a date column")
    dates = pd.to_datetime(frame["date"], errors="coerce")
    if dates.isna().any():
        raise ValueError("bar timestamps must be valid datetimes")
    normalized = frame.copy()
    normalized["date"] = dates + pd.Timedelta(minutes=minutes)
    normalized.attrs = dict(frame.attrs)
    return normalized


__all__ = (
    "bar_epoch_seconds",
    "frame_time_metadata",
    "drop_unclosed_last_bar",
    "frequency_to_minutes",
    "normalize_completed_bar_labels",
)
