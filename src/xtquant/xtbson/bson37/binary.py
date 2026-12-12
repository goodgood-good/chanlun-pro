# 版权所有 © 2009 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

from typing import TYPE_CHECKING, Any, Tuple, Type, Union
from uuid import UUID

"""用于表示 BSON 二进制数据的工具。"""

BINARY_SUBTYPE = 0
"""BSON 二进制数据的二进制子类型。

这是二进制数据的默认子类型。
"""

FUNCTION_SUBTYPE = 1
"""BSON 二进制子类型用于函数。"""

OLD_BINARY_SUBTYPE = 2
"""旧的 BSON 二进制子类型用于二进制数据。

这是旧的默认子类型，当前默认是 :data:`BINARY_SUBTYPE`。
"""

OLD_UUID_SUBTYPE = 3
"""旧的 BSON 二进制子类型用于 UUID。

:class:`uuid.UUID` instances will automatically be encoded
by :mod:`bson` 使用此子类型进行解码时
:data:`UuidRepresentation.PYTHON_LEGACY`,
:data:`UuidRepresentation.JAVA_LEGACY`, or
:data:`UuidRepresentation.CSHARP_LEGACY`.

.. versionadded:: 2.1
"""

UUID_SUBTYPE = 4
"""BSON 用于 UUID 的二进制子类型。

这是 BSON 的标准二进制子类型用于 UUIDs。
:class:`uuid.UUID` instances will automatically be encoded
by :mod:`bson` 使用此子类型进行解码时
:data:`UuidRepresentation.STANDARD`.
"""


if TYPE_CHECKING:
    from array import array as _array
    from mmap import mmap as _mmap


class UuidRepresentation:
    UNSPECIFIED = 0
    """未指定的 UUID 表示。

    当配置时，:class:`uuid.UUID` 实例将**不会**自动编码为或解码为:class:`~bson.binary.Binary`。
    当编码一个 :class:`uuid.UUID` 实例时，将引发错误。
    为了将:class:`uuid.UUID`实例进行编码，必须由应用代码将其封装在:class:`~bson.binary.Binary`类中。
    当解码BSON二进制字段且子类型为UUID时，
    :class:`~bson.binary.Binary` instance will be returned instead of a
    :class:`uuid.UUID` instance.

    见 :ref:`unspecified-representation-details` 以获取详细信息。

    .. versionadded:: 3.11
    """

    STANDARD = UUID_SUBTYPE
    """标准 UUID 表示。

    :class:`uuid.UUID` instances will automatically be encoded to
    并从二进制中解码，使用 RFC-4122 字节序，二进制子类型为 :data:`UUID_SUBTYPE`。

    见 :ref:`standard-representation-details` 以获取详细信息。

    .. versionadded:: 3.11
    """

    PYTHON_LEGACY = OLD_UUID_SUBTYPE
    """Python 旧版 UUID 表示方式。

    :class:`uuid.UUID` instances will automatically be encoded to
    并从二进制中解码，使用 RFC-4122 字节序，二进制子类型为 :data:`OLD_UUID_SUBTYPE`。

    见 :ref:`python-legacy-representation-details` 以获取详情。

    .. versionadded:: 3.11
    """

    JAVA_LEGACY = 5
    """Java 传统 UUID 表示。

    :class:`uuid.UUID` instances will automatically be encoded to
    并从 :data:`OLD_UUID_SUBTYPE` 类型的二进制子类型解码，使用 Java 驱动的旧字节顺序。

    见 :ref:`java-legacy-representation-details` 以获取详细信息。

    .. versionadded:: 3.11
    """

    CSHARP_LEGACY = 6
    """C#/.net 旧版 UUID 表示方式。

    :class:`uuid.UUID` instances will automatically be encoded to
    并从 :data:`OLD_UUID_SUBTYPE` 类型的二进制子类型解码，使用 C# 驱动程序的旧字节顺序。

    见 :ref:`csharp-legacy-representation-details` 以获取详细信息。

    .. versionadded:: 3.11
    """


STANDARD = UuidRepresentation.STANDARD
""":data:`UuidRepresentation.STANDARD`=:data:`UuidRepresentation.STANDARD` 的别名。

.. versionadded:: 3.0
"""

PYTHON_LEGACY = UuidRepresentation.PYTHON_LEGACY
""":data:`UuidRepresentation.PYTHON_LEGACY`=:data:`UuidRepresentation.PYTHON_LEGACY` 的别名。

.. versionadded:: 3.0
"""

JAVA_LEGACY = UuidRepresentation.JAVA_LEGACY
""":data:`UuidRepresentation.JAVA_LEGACY`=:data:`UuidRepresentation.JAVA_LEGACY` 的别名。

.. versionchanged:: 3.6
   BSON binary subtype 4 是使用 RFC-4122 字节序进行解码的。
.. versionadded:: 2.3
"""

CSHARP_LEGACY = UuidRepresentation.CSHARP_LEGACY
""":data:`UuidRepresentation.CSHARP_LEGACY`=:data:`UuidRepresentation.CSHARP_LEGACY` 的别名。

.. versionchanged:: 3.6
   BSON binary subtype 4 是使用 RFC-4122 字节序进行解码的。
.. versionadded:: 2.3
"""

ALL_UUID_SUBTYPES = (OLD_UUID_SUBTYPE, UUID_SUBTYPE)
ALL_UUID_REPRESENTATIONS = (
    UuidRepresentation.UNSPECIFIED,
    UuidRepresentation.STANDARD,
    UuidRepresentation.PYTHON_LEGACY,
    UuidRepresentation.JAVA_LEGACY,
    UuidRepresentation.CSHARP_LEGACY,
)
UUID_REPRESENTATION_NAMES = {
    UuidRepresentation.UNSPECIFIED: "UuidRepresentation.UNSPECIFIED",
    UuidRepresentation.STANDARD: "UuidRepresentation.STANDARD",
    UuidRepresentation.PYTHON_LEGACY: "UuidRepresentation.PYTHON_LEGACY",
    UuidRepresentation.JAVA_LEGACY: "UuidRepresentation.JAVA_LEGACY",
    UuidRepresentation.CSHARP_LEGACY: "UuidRepresentation.CSHARP_LEGACY",
}

MD5_SUBTYPE = 5
"""BSON 用于 MD5 哈希的二进制子类型。"""

COLUMN_SUBTYPE = 7
"""BSON 二进制子类型用于列。

.. versionadded:: 4.0
"""

USER_DEFINED_SUBTYPE = 128
"""BSON 二进制子类型，用于任何用户定义的结构。"""


class Binary(bytes):
    """BSON二进制数据的表示。

    这需要做到是因为我们希望将Python字符串表示为BSON字符串类型。我们需要对二进制数据进行封装，
    以便在编码为BSON时能够区分哪些数据应被视为二进制数据，哪些应被视为字符串。

    如果`data`不是:class:`bytes`的实例（在Python中即为:class:`str`不在2范围内），
    或者`subtype`不是:class:`int`的实例，则触发TypeError。如果`subtype`不在[0, 256]范围内，
    则触发ValueError。

    .. note::
      Python 中 3 类型的 Binary 实例，其子类型为 0 时，将直接解码为 :class:`bytes`。

    :Parameters:
      - `data`: 要表示的二进制数据。可以是任何字节类型。
        that 实现了缓冲区协议。
      - `subtype` (可选): `binary subtype`
        <https://bsonspec.org/spec.html>`_
        使用

    .. versionchanged:: 3.9
      支持任何实现缓冲协议的字节类型。
    """

    _type_marker = 5
    __subtype: int

    def __new__(
        cls: Type["Binary"],
        data: Union[memoryview, bytes, "_mmap", "_array"],
        subtype: int = BINARY_SUBTYPE,
    ) -> "Binary":
        if not isinstance(subtype, int):
            raise TypeError("subtype must be an instance of int")
        if subtype >= 256 or subtype < 0:
            raise ValueError("subtype must be contained in [0, 256)")
        # 支持任何实现缓冲协议的数据类型。
        self = bytes.__new__(cls, memoryview(data).tobytes())
        self.__subtype = subtype
        return self

    @classmethod
    def from_uuid(
        cls: Type["Binary"], uuid: UUID, uuid_representation: int = UuidRepresentation.STANDARD
    ) -> "Binary":
        """创建一个 BSON 二进制对象从一个 Python UUID。

        从:class:`uuid.UUID`实例中创建一个:class:`~bson.binary.Binary`对象。
        假设当前的:class:`uuid.UUID`实例使用由``uuid_representation``所指定的字节序。

        如果`uuid`不是:class:`~uuid.UUID`的实例，则触发:exc:`TypeError`的调用。

        :Parameters:
          - `uuid`: 一个 :class:`uuid.UUID` 实例。
          - `uuid_representation`: 一个成员的 BSON 表示。
            :class:`~bson.binary.UuidRepresentation`。默认设置：
            :const:`~bson.binary.UuidRepresentation.STANDARD`.
            见 :ref:`handling-uuid-data-example` 以获取详情。

        .. versionadded:: 3.11
        """
        if not isinstance(uuid, UUID):
            raise TypeError("uuid must be an instance of uuid.UUID")

        if uuid_representation not in ALL_UUID_REPRESENTATIONS:
            raise ValueError(
                "uuid_representation must be a value from .binary.UuidRepresentation"
            )

        if uuid_representation == UuidRepresentation.UNSPECIFIED:
            raise ValueError(
                "cannot encode native uuid.UUID with "
                "UuidRepresentation.UNSPECIFIED. UUIDs can be manually "
                "converted to bson.Binary instances using "
                "bson.Binary.from_uuid() or a different UuidRepresentation "
                "can be configured. See the documentation for "
                "UuidRepresentation for more information."
            )

        subtype = OLD_UUID_SUBTYPE
        if uuid_representation == UuidRepresentation.PYTHON_LEGACY:
            payload = uuid.bytes
        elif uuid_representation == UuidRepresentation.JAVA_LEGACY:
            from_uuid = uuid.bytes
            payload = from_uuid[0:8][::-1] + from_uuid[8:16][::-1]
        elif uuid_representation == UuidRepresentation.CSHARP_LEGACY:
            payload = uuid.bytes_le
        else:
            # 此处为 UUID 的标准表示形式。
            subtype = UUID_SUBTYPE
            payload = uuid.bytes

        return cls(payload, subtype)

    def as_uuid(self, uuid_representation: int = UuidRepresentation.STANDARD) -> UUID:
        """从这个 BSON 二进制对象创建一个 Python UUID。

        将此二进制对象解码为提供的 ``uuid_representation`` 所指定的 :class:`uuid.UUID` 实例。

        引发 :exc:`ValueError` 如果此 :class:`~bson.binary.Binary` 实例不包含 UUID。

        :Parameters:
          - `uuid_representation`: 一个成员的 BSON 表示。
            :class:`~bson.binary.UuidRepresentation`。默认设置：
            :const:`~bson.binary.UuidRepresentation.STANDARD`.
            见 :ref:`handling-uuid-data-example` 以获取详情。

        .. versionadded:: 3.11
        """
        if self.subtype not in ALL_UUID_SUBTYPES:
            raise ValueError("cannot decode subtype %s as a uuid" % (self.subtype,))

        if uuid_representation not in ALL_UUID_REPRESENTATIONS:
            raise ValueError(
                "uuid_representation must be a value from .binary.UuidRepresentation"
            )

        if uuid_representation == UuidRepresentation.UNSPECIFIED:
            raise ValueError("uuid_representation cannot be UNSPECIFIED")
        elif uuid_representation == UuidRepresentation.PYTHON_LEGACY:
            if self.subtype == OLD_UUID_SUBTYPE:
                return UUID(bytes=self)
        elif uuid_representation == UuidRepresentation.JAVA_LEGACY:
            if self.subtype == OLD_UUID_SUBTYPE:
                return UUID(bytes=self[0:8][::-1] + self[8:16][::-1])
        elif uuid_representation == UuidRepresentation.CSHARP_LEGACY:
            if self.subtype == OLD_UUID_SUBTYPE:
                return UUID(bytes_le=self)
        else:
            # 此处为 UUID 的标准表示形式。
            if self.subtype == UUID_SUBTYPE:
                return UUID(bytes=self)

        raise ValueError(
            "cannot decode subtype %s to %s"
            % (self.subtype, UUID_REPRESENTATION_NAMES[uuid_representation])
        )

    @property
    def subtype(self) -> int:
        """二进制数据的子类型。"""
        return self.__subtype

    def __getnewargs__(self) -> Tuple[bytes, int]:  # type: ignore[override]
        # 绕过 http://bugs.python.org/issue7382
        data = super(Binary, self).__getnewargs__()[0]
        if not isinstance(data, bytes):
            data = data.encode("latin-1")
        return data, self.__subtype

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, Binary):
            return (self.__subtype, bytes(self)) == (other.subtype, bytes(other))
        # 我们不返回 NotImplemented 这里是因为如果返回的话则
        # Binary("foo") == "foo" 会返回 True，因为Binary是str的子类……
        return False

    def __hash__(self) -> int:
        return super(Binary, self).__hash__() ^ hash(self.__subtype)

    def __ne__(self, other: Any) -> bool:
        return not self == other

    def __repr__(self):
        return "Binary(%s, %s)" % (bytes.__repr__(self), self.__subtype)
