# 版权所有 © 2009-2015 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""MongoDB 和 ObjectIds 工具。"""

import binascii
import calendar
import datetime
import os
import struct
import threading
import time
from random import SystemRandom
from typing import Any, NoReturn, Optional, Type, Union

from .errors import InvalidId
from .tz_util import utc

_MAX_COUNTER_VALUE = 0xFFFFFF


def _raise_invalid_id(oid: str) -> NoReturn:
    raise InvalidId(
        "%r is not a valid ObjectId, it must be a 12-byte input"
        " or a 24-character hex string" % oid
    )


def _random_bytes() -> bytes:
    """获取 5-字节随机字段的 ObjectId。"""
    return os.urandom(5)


class ObjectId(object):
    """MongoDB 文档的对象标识符。"""

    _pid = os.getpid()

    _inc = SystemRandom().randint(0, _MAX_COUNTER_VALUE)
    _inc_lock = threading.Lock()

    __random = _random_bytes()

    __slots__ = ("__id",)

    _type_marker = 7

    def __init__(self, oid: Optional[Union[str, "ObjectId", bytes]] = None) -> None:
        """初始化一个新的 ObjectId。

        一个 ObjectId 是一个 12 字节的唯一标识符，由：

          - 一个 4字节的值，表示自Unix纪元以来的秒数。
          - 一个 5 字节的随机值，
          - 一个 3字节的计数器，初始值为随机值。

        默认情况下，``ObjectId()``会创建一个新的唯一标识符。可选参数`oid`可以是一个:class:`ObjectId`，
        或者任何12或:class:`bytes`。

        例如，12字节 b'foo-bar-quux' 不符合 ObjectId 规范，但它们是可接受的输入::

          >>> ObjectId(b'foo-bar-quux')
          ObjectId('666f6f2d6261722d71757578')

        `oid` 也可以是 :class:`str` 的 24 位十六进制数字::

          >>> ObjectId('0123456789ab0123456789ab')
          ObjectId('0123456789ab0123456789ab')

        引发 :class:`~bson.errors.InvalidId` 若 `oid` 不是 12 字节或 24 十六进制数字，
        或 :class:`TypeError` 若 `oid` 不是接受的类型。

        :Parameters:
          - `oid` (可选): 一个有效的 ObjectId。

        .. seealso:: MongoDB 的 `ObjectIds <http://dochub.mongodb.org/core/objectids>`_ 文档。

        .. versionchanged:: 3.8
           :class:`~bson.objectid.ObjectId`现在已经实现了`ObjectID specification version 0.2 <https://github.com/mongodb/specifications/blob/master/source/ objectid.rst>`的功能。
        """
        if oid is None:
            self.__generate()
        elif isinstance(oid, bytes) and len(oid) == 12:
            self.__id = oid
        else:
            self.__validate(oid)

    @classmethod
    def from_datetime(cls: Type["ObjectId"], generation_time: datetime.datetime) -> "ObjectId":
        """创建一个具有特定生成时间的 dummy ObjectId 实例。

        此方法有助于对字段进行范围查询。
        包含 :class:`ObjectId` 实例。

        .. warning::
           生成的ObjectId不安全，不应插入包含其的文档。此方法有意取消ObjectIds通常提供的唯一性保证。
           用此方法生成的ObjectIds应仅用于查询。

        `generation_time` 将被转换为 UTC。 naive datetime 实例将被视为已包含 UTC。

        使用这个辅助函数来获取在1年1月之前生成了``"_id"``的文档的一个例子，而2010则对应于以下情况：

        >>> gen_time = datetime.datetime(2010, 1, 1)
        >>> dummy_id = ObjectId.from_datetime(gen_time)
        >>> result = collection.find({"_id": {"$lt": dummy_id}})

        :Parameters:
          - `generation_time`: :class:`~datetime.datetime` 用于编码解码
            作为生成 ObjectId 的时间。
        """
        offset = generation_time.utcoffset()
        if offset is not None:
            generation_time = generation_time - offset
        timestamp = calendar.timegm(generation_time.timetuple())
        oid = struct.pack(">I", int(timestamp)) + b"\x00\x00\x00\x00\x00\x00\x00\x00"
        return cls(oid)

    @classmethod
    def is_valid(cls: Type["ObjectId"], oid: Any) -> bool:
        """检查 `oid` 字符串是否有效。

        :Parameters:
          - `oid`: 需要验证的对象ID

        .. versionadded:: 2.3
        """
        if not oid:
            return False

        try:
            ObjectId(oid)
            return True
        except (InvalidId, TypeError):
            return False

    @classmethod
    def _random(cls) -> bytes:
        """生成每个进程一次的 5 字节随机数。"""
        pid = os.getpid()
        if pid != cls._pid:
            cls._pid = pid
            cls.__random = _random_bytes()
        return cls.__random

    def __generate(self) -> None:
        """生成一个新的 ObjectId 值。"""

        # 4 当前时间的字节表示
        oid = struct.pack(">I", int(time.time()))

        # 5 字节随机
        oid += ObjectId._random()

        # 3 字节增量
        with ObjectId._inc_lock:
            oid += struct.pack(">I", ObjectId._inc)[1:4]
            ObjectId._inc = (ObjectId._inc + 1) % (_MAX_COUNTER_VALUE + 1)

        self.__id = oid

    def __validate(self, oid: Any) -> None:
        """验证并使用给定的 id 用于此 ObjectId。

        若 id 既非 ObjectId 也非允许的字符串类型（Python 3 中为 :class:`str` 或 :class:`bytes`），
        则抛出 TypeError。内容不是有效 ObjectId 时抛出 InvalidId。

        :Parameters:
          - `oid`: 有效 ObjectId
        """
        if isinstance(oid, ObjectId):
            self.__id = oid.binary
        elif isinstance(oid, str):
            if len(oid) == 24:
                try:
                    self.__id = bytes.fromhex(oid)
                except (TypeError, ValueError):
                    _raise_invalid_id(oid)
            else:
                _raise_invalid_id(oid)
        else:
            raise TypeError(
                "id must be an instance of (bytes, str, ObjectId), not %s" % (type(oid),)
            )

    @property
    def binary(self) -> bytes:
        """12-这个ObjectId的字节二进制表示。"""
        return self.__id

    @property
    def generation_time(self) -> datetime.datetime:
        """一个表示此 :class:`ObjectId` 生成时间的 :class:`datetime.datetime` 实例。

        :class:`datetime.datetime` 是时区感知的，表示生成时间，采用 UTC 标准，精确到秒。
        """
        timestamp = struct.unpack(">I", self.__id[0:4])[0]
        return datetime.datetime.fromtimestamp(timestamp, utc)

    def __getstate__(self) -> bytes:
        """返回用于序列化的对象值。
        由于定义了 __slots__，此处需要显式实现。
        """
        return self.__id

    def __setstate__(self, value: Any) -> None:
        """显式状态从序列化设置"""
        # 兼容 pymongo-1.9 及更早版本用 pickle 保存的对象标识。
        if isinstance(value, dict):
            oid = value["_ObjectId__id"]
        else:
            oid = value
        # ObjectIds 在 Python 中被序列化 2.x 用于 `str` 的 __id.
        # Python 中 3.x 需要通过 latin-1 编码转换为 `bytes`。
        if isinstance(oid, str):
            self.__id = oid.encode("latin-1")
        else:
            self.__id = oid

    def __str__(self) -> str:
        return binascii.hexlify(self.__id).decode()

    def __repr__(self):
        return "ObjectId('%s')" % (str(self),)

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, ObjectId):
            return self.__id == other.binary
        return NotImplemented

    def __ne__(self, other: Any) -> bool:
        if isinstance(other, ObjectId):
            return self.__id != other.binary
        return NotImplemented

    def __lt__(self, other: Any) -> bool:
        if isinstance(other, ObjectId):
            return self.__id < other.binary
        return NotImplemented

    def __le__(self, other: Any) -> bool:
        if isinstance(other, ObjectId):
            return self.__id <= other.binary
        return NotImplemented

    def __gt__(self, other: Any) -> bool:
        if isinstance(other, ObjectId):
            return self.__id > other.binary
        return NotImplemented

    def __ge__(self, other: Any) -> bool:
        if isinstance(other, ObjectId):
            return self.__id >= other.binary
        return NotImplemented

    def __hash__(self) -> int:
        """获取此 :class:`ObjectId` 的哈希值。"""
        return hash(self.__id)
