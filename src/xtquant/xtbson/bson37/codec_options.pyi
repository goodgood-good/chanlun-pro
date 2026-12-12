# 版权所有 © 2022 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""规避 https://bugs.python.org/issue43923.
ideally 我们应使用一个类来实现，但泛型子类 *必须* 指定参数，
并且在 Python 3.9 或 Python 3.7 和 3.8 且使用 `from __future__ import annotations` 时，
会报错："TypeError: 'type' 对象不可索引"。
"""

import datetime
import abc
import enum
from typing import Tuple, Generic, Optional, Mapping, Any, TypeVar, Type, Dict, Iterable, Tuple, MutableMapping, Callable, Union


class TypeEncoder(abc.ABC, metaclass=abc.ABCMeta):
    @property
    @abc.abstractmethod
    def python_type(self) -> Any: ...
    @abc.abstractmethod
    def transform_python(self, value: Any) -> Any: ...

class TypeDecoder(abc.ABC, metaclass=abc.ABCMeta):
    @property
    @abc.abstractmethod
    def bson_type(self) -> Any: ...
    @abc.abstractmethod
    def transform_bson(self, value: Any) -> Any: ...

class TypeCodec(TypeEncoder, TypeDecoder, metaclass=abc.ABCMeta): ...

Codec = Union[TypeEncoder, TypeDecoder, TypeCodec]
Fallback = Callable[[Any], Any]

class TypeRegistry:
    _decoder_map: Dict[Any, Any]
    _encoder_map: Dict[Any, Any]
    _fallback_encoder: Optional[Fallback]

    def __init__(self, type_codecs: Optional[Iterable[Codec]] = ..., fallback_encoder: Optional[Fallback] = ...) -> None: ...
    def __eq__(self, other: Any) -> Any: ...


_DocumentType = TypeVar("_DocumentType", bound=Mapping[str, Any])

class DatetimeConversion(int, enum.Enum):
    DATETIME = ...
    DATETIME_CLAMP = ...
    DATETIME_MS = ...
    DATETIME_AUTO = ...

class CodecOptions(Tuple, Generic[_DocumentType]):
    document_class: Type[_DocumentType]
    tz_aware: bool
    uuid_representation: int
    unicode_decode_error_handler: Optional[str]
    tzinfo: Optional[datetime.tzinfo]
    type_registry: TypeRegistry
    datetime_conversion: Optional[int]

    def __new__(
        cls: Type[CodecOptions],
        document_class: Optional[Type[_DocumentType]] = ...,
        tz_aware: bool = ...,
        uuid_representation: Optional[int] = ...,
        unicode_decode_error_handler: Optional[str] = ...,
        tzinfo: Optional[datetime.tzinfo] = ...,
        type_registry: Optional[TypeRegistry] = ...,
        datetime_conversion: Optional[int] = ...,
    ) -> CodecOptions[_DocumentType]: ...

    # CodecOptions 配置接口
    def with_options(self, **kwargs: Any) -> CodecOptions[_DocumentType]: ...

    def _arguments_repr(self) -> str: ...

    def _options_dict(self) -> Dict[Any, Any]: ...

    # NamedTuple 兼容接口
    @classmethod
    def _make(cls, obj: Iterable) -> CodecOptions[_DocumentType]: ...

    def _asdict(self) -> Dict[str, Any]: ...

    def _replace(self, **kwargs: Any) -> CodecOptions[_DocumentType]: ...

    _source: str
    _fields: Tuple[str]


DEFAULT_CODEC_OPTIONS: CodecOptions[MutableMapping[str, Any]]
_RAW_BSON_DOCUMENT_MARKER: int

def _raw_document_class(document_class: Any) -> bool: ...

def _parse_codec_options(options: Any) -> CodecOptions: ...
