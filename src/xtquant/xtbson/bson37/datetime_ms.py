# 版权所有 © 2022 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""用于表示 BSON 日期时间类型的工具。

.. versionadded:: 4.3
"""

import calendar
import datetime
import functools
from typing import Any, Union, cast

from .codec_options import DEFAULT_CODEC_OPTIONS, CodecOptions, DatetimeConversion
from .tz_util import utc

EPOCH_AWARE = datetime.datetime.fromtimestamp(0, utc)
EPOCH_NAIVE = datetime.datetime.utcfromtimestamp(0)


class DatetimeMS:
    """表示一个 BSON UTC 日期时间。"""

    __slots__ = ("_value",)

    def __init__(self, value: Union[int, datetime.datetime]):
        """表示一个 BSON UTC 日期时间。

        BSON和UTC表示的时间戳是以毫秒为单位，从Unix纪元开始计算。
        DatetimeMS的主要用途是在使用Python内置类:class:`~datetime.datetime`时，表示超出其范围的时间戳。
        而encoding/decoding和BSON则用于指定其他用途。

        要将UTC这些时间戳解码为``DatetimeMS``格式，
        则:class:`~bson.CodecOptions`中的`datetime_conversion`必须设置为'datetime_ms'或'datetime_auto'。
        详情请参考:ref:`handling-out-of-range-datetimes`。

        :Parameters:
          - `value`: 一个 :class:`datetime.datetime` 实例用于
            表示自 Unix 时间戳起的毫秒数，或整数形式的自 Unix 时间戳起的毫秒数。
        """
        if isinstance(value, int):
            if not (-(2**63) <= value <= 2**63 - 1):
                raise OverflowError("Must be a 64-bit integer of milliseconds")
            self._value = value
        elif isinstance(value, datetime.datetime):
            self._value = _datetime_to_millis(value)
        else:
            raise TypeError(f"{type(value)} is not a valid type for DatetimeMS")

    def __hash__(self) -> int:
        return hash(self._value)

    def __repr__(self) -> str:
        return type(self).__name__ + "(" + str(self._value) + ")"

    def __lt__(self, other: Union["DatetimeMS", int]) -> bool:
        return self._value < other

    def __le__(self, other: Union["DatetimeMS", int]) -> bool:
        return self._value <= other

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, DatetimeMS):
            return self._value == other._value
        return False

    def __ne__(self, other: Any) -> bool:
        if isinstance(other, DatetimeMS):
            return self._value != other._value
        return True

    def __gt__(self, other: Union["DatetimeMS", int]) -> bool:
        return self._value > other

    def __ge__(self, other: Union["DatetimeMS", int]) -> bool:
        return self._value >= other

    _type_marker = 9

    def as_datetime(self, codec_options: CodecOptions = DEFAULT_CODEC_OPTIONS) -> datetime.datetime:
        """创建一个 Python :class:`~datetime.datetime` 从这个 DatetimeMS 对象。

        :Parameters:
          - `codec_options`: 一个 CodecOptions 实例，用于指定如何解码 BSON 数据。
            最终生成的DatetimeMS对象将使用``tz_aware``和``tz_info``进行格式化。
            默认值为:const:`~bson.codec_options.DEFAULT_CODEC_OPTIONS`。
        """
        return cast(datetime.datetime, _millis_to_datetime(self._value, codec_options))

    def __int__(self) -> int:
        return self._value


# 包容性及排除性的时间区最小最大值。
# 时区是根据偏移量进行哈希处理的，而偏移量是一个时间差，因此可能存在超过 24 个时区。
@functools.lru_cache(maxsize=None)
def _min_datetime_ms(tz=datetime.timezone.utc):
    return _datetime_to_millis(datetime.datetime.min.replace(tzinfo=tz))


@functools.lru_cache(maxsize=None)
def _max_datetime_ms(tz=datetime.timezone.utc):
    return _datetime_to_millis(datetime.datetime.max.replace(tzinfo=tz))


def _millis_to_datetime(millis: int, opts: CodecOptions) -> Union[datetime.datetime, DatetimeMS]:
    """将自纪元以来的毫秒数 UTC 转换为日期时间。"""
    if (
        opts.datetime_conversion == DatetimeConversion.DATETIME
        or opts.datetime_conversion == DatetimeConversion.DATETIME_CLAMP
        or opts.datetime_conversion == DatetimeConversion.DATETIME_AUTO
    ):
        tz = opts.tzinfo or datetime.timezone.utc
        if opts.datetime_conversion == DatetimeConversion.DATETIME_CLAMP:
            millis = max(_min_datetime_ms(tz), min(millis, _max_datetime_ms(tz)))
        elif opts.datetime_conversion == DatetimeConversion.DATETIME_AUTO:
            if not (_min_datetime_ms(tz) <= millis <= _max_datetime_ms(tz)):
                return DatetimeMS(millis)

        diff = ((millis % 1000) + 1000) % 1000
        seconds = (millis - diff) // 1000
        micros = diff * 1000

        if opts.tz_aware:
            dt = EPOCH_AWARE + datetime.timedelta(seconds=seconds, microseconds=micros)
            if opts.tzinfo:
                dt = dt.astimezone(tz)
            return dt
        else:
            return EPOCH_NAIVE + datetime.timedelta(seconds=seconds, microseconds=micros)
    elif opts.datetime_conversion == DatetimeConversion.DATETIME_MS:
        return DatetimeMS(millis)
    else:
        raise ValueError("datetime_conversion must be an element of DatetimeConversion")


def _datetime_to_millis(dtm: datetime.datetime) -> int:
    """将日期时间转换为自纪元以来的毫秒数 UTC。"""
    if dtm.utcoffset() is not None:
        dtm = dtm - dtm.utcoffset()  # type: ignore
    return int(calendar.timegm(dtm.timetuple()) * 1000 + dtm.microsecond // 1000)
