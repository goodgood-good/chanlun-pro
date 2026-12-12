# 版权所有 © 2010-2015 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""用于表示 MongoDB 内部时间戳的工具。"""

import calendar
import datetime
from typing import Any, Union

from ._helpers import _getstate_slots, _setstate_slots
from .tz_util import utc

UPPERBOUND = 4294967296


class Timestamp(object):
    """MongoDB 内部时间戳，用于 opLog。"""

    __slots__ = ("__time", "__inc")

    __getstate__ = _getstate_slots
    __setstate__ = _setstate_slots

    _type_marker = 17

    def __init__(self, time: Union[datetime.datetime, int], inc: int) -> None:
        """创建用于 MongoDB 操作日志的 :class:`Timestamp`。普通时间值使用 :class:`~datetime.datetime`。

        `time` 须为整数或 :class:`~datetime.datetime`，`inc` 须为整数；
        类型不符时抛出 :class:`TypeError`。秒数或计数值不在 [0, 2**32) 内时抛出 :class:`ValueError`。

        参数：
          - `time`：自 UTC 纪元起的秒数、不带时区的 UTC 日期时间，或带时区的日期时间。
          - `inc`：递增计数器。
        """
        if isinstance(time, datetime.datetime):
            offset = time.utcoffset()
            if offset is not None:
                time = time - offset
            time = int(calendar.timegm(time.timetuple()))
        if not isinstance(time, int):
            raise TypeError("time must be an instance of int")
        if not isinstance(inc, int):
            raise TypeError("inc must be an instance of int")
        if not 0 <= time < UPPERBOUND:
            raise ValueError("time must be contained in [0, 2**32)")
        if not 0 <= inc < UPPERBOUND:
            raise ValueError("inc must be contained in [0, 2**32)")

        self.__time = time
        self.__inc = inc

    @property
    def time(self) -> int:
        """获取此 :class:`Timestamp` 的时间部分。"""
        return self.__time

    @property
    def inc(self) -> int:
        """获取此 :class:`Timestamp` 的 inc 部分。"""
        return self.__inc

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, Timestamp):
            return self.__time == other.time and self.__inc == other.inc
        else:
            return NotImplemented

    def __hash__(self) -> int:
        return hash(self.time) ^ hash(self.inc)

    def __ne__(self, other: Any) -> bool:
        return not self == other

    def __lt__(self, other: Any) -> bool:
        if isinstance(other, Timestamp):
            return (self.time, self.inc) < (other.time, other.inc)
        return NotImplemented

    def __le__(self, other: Any) -> bool:
        if isinstance(other, Timestamp):
            return (self.time, self.inc) <= (other.time, other.inc)
        return NotImplemented

    def __gt__(self, other: Any) -> bool:
        if isinstance(other, Timestamp):
            return (self.time, self.inc) > (other.time, other.inc)
        return NotImplemented

    def __ge__(self, other: Any) -> bool:
        if isinstance(other, Timestamp):
            return (self.time, self.inc) >= (other.time, other.inc)
        return NotImplemented

    def __repr__(self):
        return "Timestamp(%s, %s)" % (self.__time, self.__inc)

    def as_datetime(self) -> datetime.datetime:
        """返回对应于此 :class:`Timestamp` 的时间部分的 :class:`~datetime.datetime` 实例。

        返回的 datetime 的时区是 UTC。
        """
        return datetime.datetime.fromtimestamp(self.__time, utc)
