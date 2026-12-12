# 版权所有 © 2010-2015 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""时间相关工具用于 BSON。"""

from datetime import datetime, timedelta, tzinfo
from typing import Optional, Tuple, Union

ZERO: timedelta = timedelta(0)


class FixedOffset(tzinfo):
    """固定偏移时区，以分钟为单位东偏 UTC。

    基于 Python 的标准库文档实现
    <http://docs.python.org/library/datetime.html#tzinfo-objects>`_.
    定义 __getinitargs__ 可以启用序列化 / 复制。
    """

    def __init__(self, offset: Union[float, timedelta], name: str) -> None:
        if isinstance(offset, timedelta):
            self.__offset = offset
        else:
            self.__offset = timedelta(minutes=offset)
        self.__name = name

    def __getinitargs__(self) -> Tuple[timedelta, str]:
        return self.__offset, self.__name

    def utcoffset(self, dt: Optional[datetime]) -> timedelta:
        return self.__offset

    def tzname(self, dt: Optional[datetime]) -> str:
        return self.__name

    def dst(self, dt: Optional[datetime]) -> timedelta:
        return ZERO


utc: FixedOffset = FixedOffset(0, "UTC")
"""固定偏移时区，表示 UTC。"""
