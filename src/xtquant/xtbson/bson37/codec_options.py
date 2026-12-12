# 版权所有 © 2014 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""BSON 编解码选项工具。"""

import abc
import datetime
import enum
from collections.abc import MutableMapping as _MutableMapping
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Mapping,
    NamedTuple,
    Optional,
    Type,
    TypeVar,
    Union,
    cast,
)

from .binary import (
    ALL_UUID_REPRESENTATIONS,
    UUID_REPRESENTATION_NAMES,
    UuidRepresentation,
)


def _abstractproperty(func: Callable[..., Any]) -> property:
    return property(abc.abstractmethod(func))


_RAW_BSON_DOCUMENT_MARKER = 101


def _raw_document_class(document_class: Any) -> bool:
    """确定 document_class 是否为 RawBSONDocument 类。"""
    marker = getattr(document_class, "_type_marker", None)
    return marker == _RAW_BSON_DOCUMENT_MARKER


class TypeEncoder(abc.ABC):
    """基类，用于定义类型编解码类，描述自定义类型如何转换为 BSON 所理解的类型。

    Codec 类必须实现 ``python_type`` 属性，并实现 ``transform_python`` 方法以支持编码。

    见 :ref:`custom-type-type-codec` 文档以获取示例。
    """

    @_abstractproperty
    def python_type(self) -> Any:
        """要转换为可序列化的 Python 类型。"""
        pass

    @abc.abstractmethod
    def transform_python(self, value: Any) -> Any:
        """将给定的Python对象转换为可序列化的形式。"""
        pass


class TypeDecoder(abc.ABC):
    """BSON 编解码和 Python 接口的基础类，用于定义类型编解码类，描述如何将 BSON 类型转换为自定义类型。

    编码类必须实现``bson_type``属性，并实现``transform_bson``方法以支持解码。

    见 :ref:`custom-type-type-codec` 文档以获取示例。
    """

    @_abstractproperty
    def bson_type(self) -> Any:
        """要转换为我们的类型的是 BSON 类型。"""
        pass

    @abc.abstractmethod
    def transform_bson(self, value: Any) -> Any:
        """将给定的BSON值转换为我们的类型。"""
        pass


class TypeCodec(TypeEncoder, TypeDecoder):
    """类型编解码器的基类。子类描述自定义类型与 :mod:`bson` 已支持类型之间的转换。

    Codec 类必须实现 ``python_type`` 属性，以及 ``transform_python`` 方法以支持编码，
    同时实现 ``bson_type`` 属性，以及 ``transform_bson`` 方法以支持解码。

    见 :ref:`custom-type-type-codec` 文档以获取示例。
    """

    pass


_Codec = Union[TypeEncoder, TypeDecoder, TypeCodec]
_Fallback = Callable[[Any], Any]
_DocumentType = TypeVar("_DocumentType", bound=Mapping[str, Any])


class TypeRegistry(object):
    """封装用于 BSON 编码和 / 或 解码的类型编解码器，以及回退编码器。类型注册表在实例化后不能被修改。

    ``TypeRegistry`` 可以通过类型编码器的可迭代对象和一个备用编码器的可调用对象进行初始化::

      >>> from .codec_options import TypeRegistry
      >>> type_registry = TypeRegistry([Codec1, Codec2, Codec3, ...],
      ...                              fallback_encoder)

    见 :ref:`custom-type-type-registry` 文档以获取示例。

    :Parameters:
      - `type_codecs` (optional): 可迭代的类型编解码器实例集合。如果
        ``type_codecs`` 包含多个编码器，它们将单一的 Python 或 BSON 类型进行转换，类型编码器指定的转换在最后发生时生效。
        如果一个或多个类型编码器修改了内置的 :mod:`bson` 类型的编码行为，将引发 TypeError。
      - `fallback_encoder` (optional): 可调用对象，接受一个单一的，
        将Python中的不可编码值转换为:mod:`bson`可以编码的类型。有关示例，
        请参阅:ref:`fallback-encoder-callable`文档。
    """

    def __init__(
        self,
        type_codecs: Optional[Iterable[_Codec]] = None,
        fallback_encoder: Optional[_Fallback] = None,
    ) -> None:
        self.__type_codecs = list(type_codecs or [])
        self._fallback_encoder = fallback_encoder
        self._encoder_map: Dict[Any, Any] = {}
        self._decoder_map: Dict[Any, Any] = {}

        if self._fallback_encoder is not None:
            if not callable(fallback_encoder):
                raise TypeError("fallback_encoder %r is not a callable" % (fallback_encoder))

        for codec in self.__type_codecs:
            is_valid_codec = False
            if isinstance(codec, TypeEncoder):
                self._validate_type_encoder(codec)
                is_valid_codec = True
                self._encoder_map[codec.python_type] = codec.transform_python
            if isinstance(codec, TypeDecoder):
                is_valid_codec = True
                self._decoder_map[codec.bson_type] = codec.transform_bson
            if not is_valid_codec:
                raise TypeError(
                    "Expected an instance of %s, %s, or %s, got %r instead"
                    % (TypeEncoder.__name__, TypeDecoder.__name__, TypeCodec.__name__, codec)
                )

    def _validate_type_encoder(self, codec: _Codec) -> None:
        from . import _BUILT_IN_TYPES

        for pytype in _BUILT_IN_TYPES:
            if issubclass(cast(TypeCodec, codec).python_type, pytype):
                err_msg = (
                    "TypeEncoders cannot change how built-in types are "
                    "encoded (encoder %s transforms type %s)" % (codec, pytype)
                )
                raise TypeError(err_msg)

    def __repr__(self):
        return "%s(type_codecs=%r, fallback_encoder=%r)" % (
            self.__class__.__name__,
            self.__type_codecs,
            self._fallback_encoder,
        )

    def __eq__(self, other: Any) -> Any:
        if not isinstance(other, type(self)):
            return NotImplemented
        return (
            (self._decoder_map == other._decoder_map)
            and (self._encoder_map == other._encoder_map)
            and (self._fallback_encoder == other._fallback_encoder)
        )


class DatetimeConversion(int, enum.Enum):
    """解码 BSON 时间日期的选项。"""

    DATETIME = 1
    """解码一个 BSON UTC datetime 为一个 :class:`datetime.datetime`。

    BSON UTC 无法作为
    :class:`~datetime.datetime` will raise an :class:`OverflowError`
    或触发 :class:`ValueError`。

    .. 版本添加 4.3
    """

    DATETIME_CLAMP = 2
    """解码一个 BSON UTC datetime 为一个 :class:`datetime.datetime`，并进行截断处理。
    至 :attr:`~datetime.datetime.min` 和 :attr:`~datetime.datetime.max`。

    .. 版本添加 4.3
    """

    DATETIME_MS = 3
    """解码一个 BSON UTC 日期时间为一个 :class:`~bson.datetime_ms.DatetimeMS` 对象。

    .. 版本添加 4.3
    """

    DATETIME_AUTO = 4
    """解码一个 BSON UTC 时间戳为 :class:`datetime.datetime` 若可能，
    否则解码为 :class:`~bson.datetime_ms.DatetimeMS`。

    .. 版本添加 4.3
    """


class _BaseCodecOptions(NamedTuple):
    document_class: Type[Mapping[str, Any]]
    tz_aware: bool
    uuid_representation: int
    unicode_decode_error_handler: str
    tzinfo: Optional[datetime.tzinfo]
    type_registry: TypeRegistry
    datetime_conversion: Optional[DatetimeConversion]


class CodecOptions(_BaseCodecOptions):
    """封装用于编码和/或解码 BSON 的选项。

    `document_class` 选项用于定义解码 BSON 文档时使用的自定义类型。
    可通过 :class:`~bson.raw_bson.RawBSONDocument` 访问文档的底层原始 BSON 字节。
    type::

      >>> from .raw_bson import RawBSONDocument
      >>> from .codec_options import CodecOptions
      >>> codec_options = CodecOptions(document_class=RawBSONDocument)
      >>> coll = db.get_collection('test', codec_options=codec_options)
      >>> doc = coll.find_one()
      >>> doc.raw
      '\\x16\\x00\\x00\\x00\\x07_id\\x00[0\\x165\\x91\\x10\\xea\\x14\\xe8\\xc5\\x8b\\x93\\x00'

    该文档类可以是任何继承自:class:`~collections.abc.MutableMapping`::的类。

      >>> class AttributeDict(dict):
      ...     # 一个支持属性访问的字典。
      ...     def __getattr__(self, key):
      ...         return self[key]
      ...     def __setattr__(self, key, value):
      ...         self[key] = value
      ...
      >>> codec_options = CodecOptions(document_class=AttributeDict)
      >>> coll = db.get_collection('test', codec_options=codec_options)
      >>> doc = coll.find_one()
      >>> doc._id
      ObjectId('5b3016359110ea14e8c58b93')

    见 :doc:`/examples/datetimes` 以了解如何使用 `tz_aware` 和 `tzinfo` 选项。

    见 :doc:`/examples/uuid` 以获取使用 `uuid_representation` 选项的示例。

    :Parameters:
      - `document_class`: BSON 返回的文档将被解码
        指向这个类的某个实例。必须是:class:`~collections.abc.MutableMapping`的子类。默认情况下，
        指的是:class:`dict`子类。
      - `tz_aware`: 如果 ``True`` 为 True，则 BSON 类型的日期时间将被解码为时区 aware 类型。
        aware instances of :class:`~datetime.datetime`. 否则将为 naive。
        默认值为 ``False``.
      - `uuid_representation`: 编码时使用的 BSON 表示方式
        以及:class:`~uuid.UUID`的解码实例。
        默认值为:data:`~bson.binary.UuidRepresentation.UNSPECIFIED`。对于需要跨语言兼容的应用，
        建议将此值设置为:data:`~bson.binary.UuidRepresentation.STANDARD`。
        详情请参考:ref:`handling-uuid-data-example`。
      - `unicode_decode_error_handler`: 当发生解码错误时应用的处理程序。
        在 BSON 解码过程中发生与 Unicode 相关的错误，否则会引发 :exc:`UnicodeDecodeError`。
        有效选项包括 'strict'、'replace'、'backslashreplace'、'surrogateescape' 和 'ignore'。
        默认值为 'strict'。
      - `tzinfo`: 一个 :class:`~datetime.tzinfo` 子类，用于指定时区信息。
        :class:`~datetime.datetime`: 用于编码/解码的时区。
      - `type_registry`: :class:`TypeRegistry` 类实例，用于自定义
        编码和解码行为。
      - `datetime_conversion`: 指定 UTC 日期时间应如何解码
        指定 BSON 中日期时间的解码方式。'datetime_ms' 返回 DatetimeMS；
        默认值 'datetime' 返回 datetime.datetime，日期越界时抛出 ValueError；
        'datetime_auto' 仅对越界日期返回 DatetimeMS；'datetime_clamp' 将越界值限制在可表示的最小或最大日期。
    .. versionchanged:: 4.0
       变量`uuid_representation`的默认值已从:const:`~bson.binary.UuidRepresentation.PYTHON_LEGACY`更改为:const:`~bson.binary.UuidRepresentation.UNSPECIFIED`。

    .. versionadded:: 3.8
       `type_registry` 属性。

    .. warning:: 必须谨慎处理
       `unicode_decode_error_handler` 从其默认值（'strict'）处获取。
       'replace' 和 'ignore' 模式在从服务器检索的文档在客户端应用中被修改并重新存储回服务器时不应使用。
    """

    def __new__(
        cls: Type["CodecOptions"],
        document_class: Optional[Type[Mapping[str, Any]]] = None,
        tz_aware: bool = False,
        uuid_representation: Optional[int] = UuidRepresentation.UNSPECIFIED,
        unicode_decode_error_handler: str = "strict",
        tzinfo: Optional[datetime.tzinfo] = None,
        type_registry: Optional[TypeRegistry] = None,
        datetime_conversion: Optional[DatetimeConversion] = DatetimeConversion.DATETIME,
    ) -> "CodecOptions":
        doc_class = document_class or dict
        # issubclass 可能因通用别名如 SON[str, Any] 而引发 TypeError。
        # 在这种情况下我们可以使用基类进行比较。
        is_mapping = False
        try:
            is_mapping = issubclass(doc_class, _MutableMapping)
        except TypeError:
            if hasattr(doc_class, "__origin__"):
                is_mapping = issubclass(doc_class.__origin__, _MutableMapping)  # type: ignore[union-attr]
        if not (is_mapping or _raw_document_class(doc_class)):
            raise TypeError(
                "document_class must be dict, bson.son.SON, "
                "bson.raw_bson.RawBSONDocument, or a "
                "subclass of collections.abc.MutableMapping"
            )
        if not isinstance(tz_aware, bool):
            raise TypeError("tz_aware must be True or False")
        if uuid_representation not in ALL_UUID_REPRESENTATIONS:
            raise ValueError(
                "uuid_representation must be a value from .binary.UuidRepresentation"
            )
        if not isinstance(unicode_decode_error_handler, str):
            raise ValueError("unicode_decode_error_handler must be a string")
        if tzinfo is not None:
            if not isinstance(tzinfo, datetime.tzinfo):
                raise TypeError("tzinfo must be an instance of datetime.tzinfo")
            if not tz_aware:
                raise ValueError("cannot specify tzinfo without also setting tz_aware=True")

        type_registry = type_registry or TypeRegistry()

        if not isinstance(type_registry, TypeRegistry):
            raise TypeError("type_registry must be an instance of TypeRegistry")

        return tuple.__new__(
            cls,
            (
                doc_class,
                tz_aware,
                uuid_representation,
                unicode_decode_error_handler,
                tzinfo,
                type_registry,
                datetime_conversion,
            ),
        )

    def _arguments_repr(self) -> str:
        """表示用于创建此对象的参数的表示。"""
        document_class_repr = "dict" if self.document_class is dict else repr(self.document_class)

        uuid_rep_repr = UUID_REPRESENTATION_NAMES.get(
            self.uuid_representation, self.uuid_representation
        )

        return (
            "document_class=%s, tz_aware=%r, uuid_representation=%s, "
            "unicode_decode_error_handler=%r, tzinfo=%r, "
            "type_registry=%r, datetime_conversion=%s"
            % (
                document_class_repr,
                self.tz_aware,
                uuid_rep_repr,
                self.unicode_decode_error_handler,
                self.tzinfo,
                self.type_registry,
                self.datetime_conversion,
            )
        )

    def _options_dict(self) -> Dict[str, Any]:
        """字典，用于创建该对象的参数。"""
        # TODO: PYTHON-2442 使用 _asdict() 代替
        return {
            "document_class": self.document_class,
            "tz_aware": self.tz_aware,
            "uuid_representation": self.uuid_representation,
            "unicode_decode_error_handler": self.unicode_decode_error_handler,
            "tzinfo": self.tzinfo,
            "type_registry": self.type_registry,
            "datetime_conversion": self.datetime_conversion,
        }

    def __repr__(self):
        return "%s(%s)" % (self.__class__.__name__, self._arguments_repr())

    def with_options(self, **kwargs: Any) -> "CodecOptions":
        """复制这个 CodecOptions，覆盖一些选项::

            >>> from .codec_options import DEFAULT_CODEC_OPTIONS
            >>> DEFAULT_CODEC_OPTIONS.tz_aware
            False
            >>> options = DEFAULT_CODEC_OPTIONS.with_options(tz_aware=True)
            >>> options.tz_aware
            True

        .. versionadded:: 3.5
        """
        opts = self._options_dict()
        opts.update(kwargs)
        return CodecOptions(**opts)


DEFAULT_CODEC_OPTIONS = CodecOptions()


def _parse_codec_options(options: Any) -> CodecOptions:
    """解析 BSON 编码器选项。"""
    kwargs = {}
    for k in set(options) & {
        "document_class",
        "tz_aware",
        "uuidrepresentation",
        "unicode_decode_error_handler",
        "tzinfo",
        "type_registry",
        "datetime_conversion",
    }:
        if k == "uuidrepresentation":
            kwargs["uuid_representation"] = options[k]
        else:
            kwargs[k] = options[k]
    return CodecOptions(**kwargs)
