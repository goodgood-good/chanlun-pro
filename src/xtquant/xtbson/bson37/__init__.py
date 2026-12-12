# 版权所有 © 2009 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""支持 Python 与 BSON 之间的编码和解码。各类型支持的转换方向见下表。

=======================================  =============  ===================
Python 类型                              BSON 类型      支持的转换方向
=======================================  =============  ===================
None                                     null           双向
bool                                     boolean        双向
int [#int]_                              int32 / int64  Python 转 BSON
`bson.int64.Int64`                       int64          双向
float                                    number (real)  双向
str                                      string         双向
list                                     array          双向
dict / `SON`                             object         双向
datetime.datetime [#dt]_ [#dt2]_         date           双向
`bson.regex.Regex`                       regex          双向
compiled re [#re]_                       regex          Python 转 BSON
`bson.binary.Binary`                     binary         双向
`bson.objectid.ObjectId`                 oid            双向
`bson.dbref.DBRef`                       dbref          双向
None                                     undefined      BSON 转 Python
`bson.code.Code`                         code           双向
str                                      symbol         BSON 转 Python
bytes [#bytes]_                          binary         双向
=======================================  =============  ===================

.. [#int] Python int 根据大小编码为 BSON int32 或 BSON int64。int32 解码为 Python int，int64 解码为 :class:`~bson.int64.Int64`。
.. [#dt] 存储 datetime.datetime 时，时间保留至毫秒。
.. [#dt2] 这里将 datetime.datetime 视为不带时区的值，调用方应统一传入 UTC 时间。
.. [#re] :class:`~bson.regex.Regex` 和 ``re.compile()`` 的结果均可编码为 BSON 正则表达式，解码结果为 :class:`~bson.regex.Regex`。
.. [#bytes] bytes 编码为子类型 0 的 BSON 二进制值，解码时恢复为 bytes。
"""

import datetime
import itertools
import os
import re
import struct
import sys
import uuid
from codecs import utf_8_decode as _utf_8_decode
from codecs import utf_8_encode as _utf_8_encode
from collections import abc as _abc
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    BinaryIO,
    Callable,
    Dict,
    Generator,
    Iterator,
    List,
    Mapping,
    MutableMapping,
    NoReturn,
    Optional,
    Sequence,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
)

from .binary import (
    ALL_UUID_SUBTYPES,
    CSHARP_LEGACY,
    JAVA_LEGACY,
    OLD_UUID_SUBTYPE,
    STANDARD,
    UUID_SUBTYPE,
    Binary,
    UuidRepresentation,
)
from .code import Code
from .codec_options import (
    DEFAULT_CODEC_OPTIONS,
    CodecOptions,
    DatetimeConversion,
    _DocumentType,
    _raw_document_class,
)
from .datetime_ms import (
    EPOCH_AWARE,
    EPOCH_NAIVE,
    DatetimeMS,
    _datetime_to_millis,
    _millis_to_datetime,
    utc,
)
from .dbref import DBRef
from .decimal128 import Decimal128
from .errors import InvalidBSON, InvalidDocument, InvalidStringData
from .int64 import Int64
from .max_key import MaxKey
from .min_key import MinKey
from .objectid import ObjectId
from .regex import Regex
from .son import RE_TYPE, SON
from .timestamp import Timestamp

# 导入一些模块用于类型检查仅此。
if TYPE_CHECKING:
    from array import array
    from mmap import mmap

try:
    from . import _cbson  # type: ignore[attr-defined]

    _USE_C = True
except ImportError:
    _USE_C = False

__all__ = [
    "ALL_UUID_SUBTYPES",
    "CSHARP_LEGACY",
    "JAVA_LEGACY",
    "OLD_UUID_SUBTYPE",
    "STANDARD",
    "UUID_SUBTYPE",
    "Binary",
    "UuidRepresentation",
    "Code",
    "DEFAULT_CODEC_OPTIONS",
    "CodecOptions",
    "DBRef",
    "Decimal128",
    "InvalidBSON",
    "InvalidDocument",
    "InvalidStringData",
    "Int64",
    "MaxKey",
    "MinKey",
    "ObjectId",
    "Regex",
    "RE_TYPE",
    "SON",
    "Timestamp",
    "utc",
    "EPOCH_AWARE",
    "EPOCH_NAIVE",
    "BSONNUM",
    "BSONSTR",
    "BSONOBJ",
    "BSONARR",
    "BSONBIN",
    "BSONUND",
    "BSONOID",
    "BSONBOO",
    "BSONDAT",
    "BSONNUL",
    "BSONRGX",
    "BSONREF",
    "BSONCOD",
    "BSONSYM",
    "BSONCWS",
    "BSONINT",
    "BSONTIM",
    "BSONLON",
    "BSONDEC",
    "BSONMIN",
    "BSONMAX",
    "get_data_and_view",
    "gen_list_name",
    "encode",
    "decode",
    "decode_all",
    "decode_iter",
    "decode_file_iter",
    "is_valid",
    "BSON",
    "has_c",
    "DatetimeConversion",
    "DatetimeMS",
]

BSONNUM = b"\x01"  # 浮点数
BSONSTR = b"\x02"  # UTF-8 字符串
BSONOBJ = b"\x03"  # 嵌入式文档
BSONARR = b"\x04"  # 数组
BSONBIN = b"\x05"  # 二进制
BSONUND = b"\x06"  # 未定义
BSONOID = b"\x07"  # 对象标识符 ObjectId
BSONBOO = b"\x08"  # 布尔逻辑
BSONDAT = b"\x09"  # UTC 日期时间
BSONNUL = b"\x0A"  # 空值
BSONRGX = b"\x0B"  # 正则表达式
BSONREF = b"\x0C"  # 数据库引用 DBRef
BSONCOD = b"\x0D"  # JavaScript代码
BSONSYM = b"\x0E"  # 符号
BSONCWS = b"\x0F"  # JavaScript 代码作用域
BSONINT = b"\x10"  # 32位整数
BSONTIM = b"\x11"  # 时间戳
BSONLON = b"\x12"  # 64位整数
BSONDEC = b"\x13"  # 128 位十进制数 Decimal128
BSONMIN = b"\xFF"  # 最小键位
BSONMAX = b"\x7F"  # 马克斯键


_UNPACK_FLOAT_FROM = struct.Struct("<d").unpack_from
_UNPACK_INT = struct.Struct("<i").unpack
_UNPACK_INT_FROM = struct.Struct("<i").unpack_from
_UNPACK_LENGTH_SUBTYPE_FROM = struct.Struct("<iB").unpack_from
_UNPACK_LONG_FROM = struct.Struct("<q").unpack_from
_UNPACK_TIMESTAMP_FROM = struct.Struct("<II").unpack_from


def get_data_and_view(data: Any) -> Tuple[Any, memoryview]:
    if isinstance(data, (bytes, bytearray)):
        return data, memoryview(data)
    view = memoryview(data)
    return view.tobytes(), view


def _raise_unknown_type(element_type: int, element_name: str) -> NoReturn:
    """未知的类型辅助工具。"""
    raise InvalidBSON(
        "Detected unknown BSON type %r for fieldname '%s'. Are "
        "you using the latest driver version?" % (chr(element_type).encode(), element_name)
    )


def _get_int(
    data: Any, view: Any, position: int, dummy0: Any, dummy1: Any, dummy2: Any
) -> Tuple[int, int]:
    """解码一个 BSON int32 为 Python 整数。"""
    return _UNPACK_INT_FROM(data, position)[0], position + 4


def _get_c_string(data: Any, view: Any, position: int, opts: CodecOptions) -> Tuple[str, int]:
    """解码 BSON 'C' 字符串为 Python 字符串。"""
    end = data.index(b"\x00", position)
    return _utf_8_decode(view[position:end], opts.unicode_decode_error_handler, True)[0], end + 1


def _get_float(
    data: Any, view: Any, position: int, dummy0: Any, dummy1: Any, dummy2: Any
) -> Tuple[float, int]:
    """解码一个 BSON double 为 Python 浮点数。"""
    return _UNPACK_FLOAT_FROM(data, position)[0], position + 8


def _get_string(
    data: Any, view: Any, position: int, obj_end: int, opts: CodecOptions, dummy: Any
) -> Tuple[str, int]:
    """解码 BSON 字符串为 Python 字符串。"""
    length = _UNPACK_INT_FROM(data, position)[0]
    position += 4
    if length < 1 or obj_end - position < length:
        raise InvalidBSON("invalid string length")
    end = position + length - 1
    if data[end] != 0:
        raise InvalidBSON("invalid end of string")
    return _utf_8_decode(view[position:end], opts.unicode_decode_error_handler, True)[0], end + 1


def _get_object_size(data: Any, position: int, obj_end: int) -> Tuple[int, int]:
    """验证并返回 BSON 文档的大小。"""
    try:
        obj_size = _UNPACK_INT_FROM(data, position)[0]
    except struct.error as exc:
        raise InvalidBSON(str(exc))
    end = position + obj_size - 1
    if data[end] != 0:
        raise InvalidBSON("bad eoo")
    if end >= obj_end:
        raise InvalidBSON("invalid object length")
    # 如果是顶级文档，也需验证总大小。
    if position == 0 and obj_size != obj_end:
        raise InvalidBSON("invalid object length")
    return obj_size, end


def _get_object(
    data: Any, view: Any, position: int, obj_end: int, opts: CodecOptions, dummy: Any
) -> Tuple[Any, int]:
    """解码一个 BSON 子文档到 opts.document_class 或 bson.dbref.DBRef。"""
    obj_size, end = _get_object_size(data, position, obj_end)
    if _raw_document_class(opts.document_class):
        return (opts.document_class(data[position : end + 1], opts), position + obj_size)

    obj = _elements_to_dict(data, view, position + 4, end, opts)

    position += obj_size
    # 若 DBRef 验证失败，返回正常文档。
    if (
        isinstance(obj.get("$ref"), str)
        and "$id" in obj
        and isinstance(obj.get("$db"), (str, type(None)))
    ):
        return (DBRef(obj.pop("$ref"), obj.pop("$id", None), obj.pop("$db", None), obj), position)
    return obj, position


def _get_array(
    data: Any, view: Any, position: int, obj_end: int, opts: CodecOptions, element_name: str
) -> Tuple[Any, int]:
    """解码 BSON 数组为 Python 列表。"""
    size = _UNPACK_INT_FROM(data, position)[0]
    end = position + size - 1
    if data[end] != 0:
        raise InvalidBSON("bad eoo")

    position += 4
    end -= 1
    result: List[Any] = []

    # 避免在循环中进行全局和属性查找。
    append = result.append
    index = data.index
    getter = _ELEMENT_GETTER
    decoder_map = opts.type_registry._decoder_map

    while position < end:
        element_type = data[position]
        # 只需跳过键。
        position = index(b"\x00", position) + 1
        try:
            value, position = getter[element_type](
                data, view, position, obj_end, opts, element_name
            )
        except KeyError:
            _raise_unknown_type(element_type, element_name)

        if decoder_map:
            custom_decoder = decoder_map.get(type(value))
            if custom_decoder is not None:
                value = custom_decoder(value)

        append(value)

    if position != end + 1:
        raise InvalidBSON("bad array length")
    return result, position + 1


def _get_binary(
    data: Any, view: Any, position: int, obj_end: int, opts: CodecOptions, dummy1: Any
) -> Tuple[Union[Binary, uuid.UUID], int]:
    """解码 BSON 二进制数据为 bson.binary.Binary 或 Python 的 UUID。"""
    length, subtype = _UNPACK_LENGTH_SUBTYPE_FROM(data, position)
    position += 5
    if subtype == 2:
        length2 = _UNPACK_INT_FROM(data, position)[0]
        position += 4
        if length2 != length - 4:
            raise InvalidBSON("invalid binary (st 2) - lengths don't match!")
        length = length2
    end = position + length
    if length < 0 or end > obj_end:
        raise InvalidBSON("bad binary object length")

    # 将 UUID 子类型转换为原生 UUIDs。
    if subtype in ALL_UUID_SUBTYPES:
        uuid_rep = opts.uuid_representation
        binary_value = Binary(data[position:end], subtype)
        if (
            (uuid_rep == UuidRepresentation.UNSPECIFIED)
            or (subtype == UUID_SUBTYPE and uuid_rep != STANDARD)
            or (subtype == OLD_UUID_SUBTYPE and uuid_rep == STANDARD)
        ):
            return binary_value, end
        return binary_value.as_uuid(uuid_rep), end

    # 解码子类型 0 为 'bytes'。
    if subtype == 0:
        value = data[position:end]
    else:
        value = Binary(data[position:end], subtype)

    return value, end


def _get_oid(
    data: Any, view: Any, position: int, dummy0: Any, dummy1: Any, dummy2: Any
) -> Tuple[ObjectId, int]:
    """解码一个 BSON ObjectId 为 bson.objectid.ObjectId。"""
    end = position + 12
    return ObjectId(data[position:end]), end


def _get_boolean(
    data: Any, view: Any, position: int, dummy0: Any, dummy1: Any, dummy2: Any
) -> Tuple[bool, int]:
    """解码 BSON 的 true/false 为 Python 的 True/False。"""
    end = position + 1
    boolean_byte = data[position:end]
    if boolean_byte == b"\x00":
        return False, end
    elif boolean_byte == b"\x01":
        return True, end
    raise InvalidBSON("invalid boolean value: %r" % boolean_byte)


def _get_date(
    data: Any, view: Any, position: int, dummy0: int, opts: CodecOptions, dummy1: Any
) -> Tuple[Union[datetime.datetime, DatetimeMS], int]:
    """解码一个 BSON 日期时间到 Python 的 datetime.datetime。"""
    return _millis_to_datetime(_UNPACK_LONG_FROM(data, position)[0], opts), position + 8


def _get_code(
    data: Any, view: Any, position: int, obj_end: int, opts: CodecOptions, element_name: str
) -> Tuple[Code, int]:
    """解码 BSON 为 bson.code.Code。"""
    code, position = _get_string(data, view, position, obj_end, opts, element_name)
    return Code(code), position


def _get_code_w_scope(
    data: Any, view: Any, position: int, obj_end: int, opts: CodecOptions, element_name: str
) -> Tuple[Code, int]:
    """解码 BSON code_w_scope 为 bson.code.Code。"""
    code_end = position + _UNPACK_INT_FROM(data, position)[0]
    code, position = _get_string(data, view, position + 4, code_end, opts, element_name)
    scope, position = _get_object(data, view, position, code_end, opts, element_name)
    if position != code_end:
        raise InvalidBSON("scope outside of javascript code boundaries")
    return Code(code, scope), position


def _get_regex(
    data: Any, view: Any, position: int, dummy0: Any, opts: CodecOptions, dummy1: Any
) -> Tuple[Regex, int]:
    """将 BSON 正则解码为 bson.regex.Regex 或 Python 模式对象。"""
    pattern, position = _get_c_string(data, view, position, opts)
    bson_flags, position = _get_c_string(data, view, position, opts)
    bson_re = Regex(pattern, bson_flags)
    return bson_re, position


def _get_ref(
    data: Any, view: Any, position: int, obj_end: int, opts: CodecOptions, element_name: str
) -> Tuple[DBRef, int]:
    """解码（已弃用）BSON DBPointer 为 bson.dbref.DBRef。"""
    collection, position = _get_string(data, view, position, obj_end, opts, element_name)
    oid, position = _get_oid(data, view, position, obj_end, opts, element_name)
    return DBRef(collection, oid), position


def _get_timestamp(
    data: Any, view: Any, position: int, dummy0: Any, dummy1: Any, dummy2: Any
) -> Tuple[Timestamp, int]:
    """将 BSON 类型的 BSON 时间戳解码为 bson.timestamp.Timestamp 类型。"""
    inc, timestamp = _UNPACK_TIMESTAMP_FROM(data, position)
    return Timestamp(timestamp, inc), position + 8


def _get_int64(
    data: Any, view: Any, position: int, dummy0: Any, dummy1: Any, dummy2: Any
) -> Tuple[Int64, int]:
    """解码一个 BSON 的 int64 为 bson.int64.Int64。"""
    return Int64(_UNPACK_LONG_FROM(data, position)[0]), position + 8


def _get_decimal128(
    data: Any, view: Any, position: int, dummy0: Any, dummy1: Any, dummy2: Any
) -> Tuple[Decimal128, int]:
    """解码一个 BSON decimal128 为 bson.decimal128.Decimal128。"""
    end = position + 16
    return Decimal128.from_bid(data[position:end]), end


# 每个解码器函数的签名是：
#   - 数据：字节数
#   - view: 内存视图，引用 `data`
#   - position: int, 开始位置，用于在 'data' 中解码对象
#   - obj_end: int, 解码 'data' 中对象结束位置，若类型为可变长度类型。
#   - opts: 一个 CodecOptions
_ELEMENT_GETTER: Dict[int, Callable[..., Tuple[Any, int]]] = {
    ord(BSONNUM): _get_float,
    ord(BSONSTR): _get_string,
    ord(BSONOBJ): _get_object,
    ord(BSONARR): _get_array,
    ord(BSONBIN): _get_binary,
    ord(BSONUND): lambda u, v, w, x, y, z: (None, w),  # 废弃 undefined
    ord(BSONOID): _get_oid,
    ord(BSONBOO): _get_boolean,
    ord(BSONDAT): _get_date,
    ord(BSONNUL): lambda u, v, w, x, y, z: (None, w),
    ord(BSONRGX): _get_regex,
    ord(BSONREF): _get_ref,  # 已不再推荐使用 DBPointer 这个语法。
    ord(BSONCOD): _get_code,
    ord(BSONSYM): _get_string,  # 已不再使用的符号
    ord(BSONCWS): _get_code_w_scope,
    ord(BSONINT): _get_int,
    ord(BSONTIM): _get_timestamp,
    ord(BSONLON): _get_int64,
    ord(BSONDEC): _get_decimal128,
    ord(BSONMIN): lambda u, v, w, x, y, z: (MinKey(), w),
    ord(BSONMAX): lambda u, v, w, x, y, z: (MaxKey(), w),
}


if _USE_C:

    def _element_to_dict(
        data: Any,
        view: Any,
        position: int,
        obj_end: int,
        opts: CodecOptions,
        raw_array: bool = False,
    ) -> Any:
        return _cbson._element_to_dict(data, position, obj_end, opts, raw_array)

else:

    def _element_to_dict(
        data: Any,
        view: Any,
        position: int,
        obj_end: int,
        opts: CodecOptions,
        raw_array: bool = False,
    ) -> Any:
        """解码一个键值对。"""
        element_type = data[position]
        position += 1
        element_name, position = _get_c_string(data, view, position, opts)
        if raw_array and element_type == ord(BSONARR):
            _, end = _get_object_size(data, position, len(data))
            return element_name, view[position : end + 1], end + 1
        try:
            value, position = _ELEMENT_GETTER[element_type](
                data, view, position, obj_end, opts, element_name
            )
        except KeyError:
            _raise_unknown_type(element_type, element_name)

        if opts.type_registry._decoder_map:
            custom_decoder = opts.type_registry._decoder_map.get(type(value))
            if custom_decoder is not None:
                value = custom_decoder(value)

        return element_name, value, position


_T = TypeVar("_T", bound=MutableMapping[Any, Any])


def _raw_to_dict(
    data: Any, position: int, obj_end: int, opts: CodecOptions, result: _T, raw_array: bool = False
) -> _T:
    data, view = get_data_and_view(data)
    return _elements_to_dict(data, view, position, obj_end, opts, result, raw_array=raw_array)


def _elements_to_dict(
    data: Any,
    view: Any,
    position: int,
    obj_end: int,
    opts: CodecOptions,
    result: Any = None,
    raw_array: bool = False,
) -> Any:
    """将 BSON 文档解码为 result。"""
    if result is None:
        result = opts.document_class()
    end = obj_end - 1
    while position < end:
        key, value, position = _element_to_dict(
            data, view, position, obj_end, opts, raw_array=raw_array
        )
        result[key] = value
    if position != obj_end:
        raise InvalidBSON("bad object or element length")
    return result


def _bson_to_dict(data: Any, opts: CodecOptions) -> Any:
    """将 BSON 字符串解码为 document_class。"""
    data, view = get_data_and_view(data)
    try:
        if _raw_document_class(opts.document_class):
            return opts.document_class(data, opts)
        _, end = _get_object_size(data, 0, len(data))
        return _elements_to_dict(data, view, 4, end, opts)
    except InvalidBSON:
        raise
    except Exception:
        # 更改异常类型为 InvalidBSON 但保留调用栈跟踪。
        _, exc_value, exc_tb = sys.exc_info()
        raise InvalidBSON(str(exc_value)).with_traceback(exc_tb)


if _USE_C:
    _bson_to_dict = _cbson._bson_to_dict  # noqa: F811


_PACK_FLOAT = struct.Struct("<d").pack
_PACK_INT = struct.Struct("<i").pack
_PACK_LENGTH_SUBTYPE = struct.Struct("<iB").pack
_PACK_LONG = struct.Struct("<q").pack
_PACK_TIMESTAMP = struct.Struct("<II").pack
_LIST_NAMES = tuple((str(i) + "\x00").encode("utf8") for i in range(1000))


def gen_list_name() -> Generator[bytes, None, None]:
    """生成 "keys" 用于序列 b"0\x00", b"1\x00", b"2\x00", ...

    前 1000 个键来自预构建的缓存。其余键则实时生成。
    """
    for name in _LIST_NAMES:
        yield name

    counter = itertools.count(1000)
    while True:
        yield (str(next(counter)) + "\x00").encode("utf8")


def _make_c_string_check(string: Union[str, bytes]) -> bytes:
    """生成一个 'C' 字符串，检查嵌入的 NUL 字符。"""
    if isinstance(string, bytes):
        if b"\x00" in string:
            raise InvalidDocument("BSON keys / regex patterns must not contain a NUL character")
        try:
            _utf_8_decode(string, None, True)
            return string + b"\x00"
        except UnicodeError:
            raise InvalidStringData("strings in documents must be valid UTF-8: %r" % string)
    else:
        if "\x00" in string:
            raise InvalidDocument("BSON keys / regex patterns must not contain a NUL character")
        return _utf_8_encode(string)[0] + b"\x00"


def _make_c_string(string: Union[str, bytes]) -> bytes:
    """生成一个 'C' 字符串。"""
    if isinstance(string, bytes):
        try:
            _utf_8_decode(string, None, True)
            return string + b"\x00"
        except UnicodeError:
            raise InvalidStringData("strings in documents must be valid UTF-8: %r" % string)
    else:
        return _utf_8_encode(string)[0] + b"\x00"


def _make_name(string: str) -> bytes:
    """将 'C' 字符串转换为适合 BSON 键的格式。"""
    # 键只能是文本 3。
    if "\x00" in string:
        raise InvalidDocument("BSON keys / regex patterns must not contain a NUL character")
    return _utf_8_encode(string)[0] + b"\x00"


def _encode_float(name: bytes, value: float, dummy0: Any, dummy1: Any) -> bytes:
    """编码一个浮点数。"""
    return b"\x01" + name + _PACK_FLOAT(value)


def _encode_bytes(name: bytes, value: bytes, dummy0: Any, dummy1: Any) -> bytes:
    """对 Python 的 bytes 值进行 BSON 编码。"""
    # Python3 特殊情况。将 'bytes' 存储为 BSON 二进制子类型 0。
    return b"\x05" + name + _PACK_INT(len(value)) + b"\x00" + value


def _encode_mapping(name: bytes, value: Any, check_keys: bool, opts: CodecOptions) -> bytes:
    """编码一个映射类型。"""
    if _raw_document_class(value):
        return b"\x03" + name + value.raw
    data = b"".join([_element_to_bson(key, val, check_keys, opts) for key, val in value.items()])
    return b"\x03" + name + _PACK_INT(len(data) + 5) + data + b"\x00"


def _encode_dbref(name: bytes, value: DBRef, check_keys: bool, opts: CodecOptions) -> bytes:
    """编码 bson.dbref.DBRef。"""
    buf = bytearray(b"\x03" + name + b"\x00\x00\x00\x00")
    begin = len(buf) - 4

    buf += _name_value_to_bson(b"$ref\x00", value.collection, check_keys, opts)
    buf += _name_value_to_bson(b"$id\x00", value.id, check_keys, opts)
    if value.database is not None:
        buf += _name_value_to_bson(b"$db\x00", value.database, check_keys, opts)
    for key, val in value._DBRef__kwargs.items():
        buf += _element_to_bson(key, val, check_keys, opts)

    buf += b"\x00"
    buf[begin : begin + 4] = _PACK_INT(len(buf) - begin)
    return bytes(buf)


def _encode_list(name: bytes, value: Sequence[Any], check_keys: bool, opts: CodecOptions) -> bytes:
    """对 list/tuple. 进行编码"""
    lname = gen_list_name()
    data = b"".join([_name_value_to_bson(next(lname), item, check_keys, opts) for item in value])
    return b"\x04" + name + _PACK_INT(len(data) + 5) + data + b"\x00"


def _encode_text(name: bytes, value: str, dummy0: Any, dummy1: Any) -> bytes:
    """将 Python 字符串进行编码。"""
    bvalue = _utf_8_encode(value)[0]
    return b"\x02" + name + _PACK_INT(len(bvalue) + 1) + bvalue + b"\x00"


def _encode_binary(name: bytes, value: Binary, dummy0: Any, dummy1: Any) -> bytes:
    """编码 bson.binary.Binary。"""
    subtype = value.subtype
    if subtype == 2:
        value = _PACK_INT(len(value)) + value  # type: ignore
    return b"\x05" + name + _PACK_LENGTH_SUBTYPE(len(value), subtype) + value


def _encode_uuid(name: bytes, value: uuid.UUID, dummy: Any, opts: CodecOptions) -> bytes:
    """编码 uuid.UUID。"""
    uuid_representation = opts.uuid_representation
    binval = Binary.from_uuid(value, uuid_representation=uuid_representation)
    return _encode_binary(name, binval, dummy, opts)


def _encode_objectid(name: bytes, value: ObjectId, dummy: Any, dummy1: Any) -> bytes:
    """编码 bson.objectid.ObjectId。"""
    return b"\x07" + name + value.binary


def _encode_bool(name: bytes, value: bool, dummy0: Any, dummy1: Any) -> bytes:
    """对Python布尔值进行编码（True/False）。"""
    return b"\x08" + name + (value and b"\x01" or b"\x00")


def _encode_datetime(name: bytes, value: datetime.datetime, dummy0: Any, dummy1: Any) -> bytes:
    """编码 datetime.datetime。"""
    millis = _datetime_to_millis(value)
    return b"\x09" + name + _PACK_LONG(millis)


def _encode_datetime_ms(name: bytes, value: DatetimeMS, dummy0: Any, dummy1: Any) -> bytes:
    """编码 datetime.datetime。"""
    millis = int(value)
    return b"\x09" + name + _PACK_LONG(millis)


def _encode_none(name: bytes, dummy0: Any, dummy1: Any, dummy2: Any) -> bytes:
    """编码 Python None。"""
    return b"\x0A" + name


def _encode_regex(name: bytes, value: Regex, dummy0: Any, dummy1: Any) -> bytes:
    """将 Python 正则表达式或 bson.regex.Regex 进行编码。"""
    flags = value.flags
    # Python 3 常见情况
    if flags == re.UNICODE:
        return b"\x0B" + name + _make_c_string_check(value.pattern) + b"u\x00"
    elif flags == 0:
        return b"\x0B" + name + _make_c_string_check(value.pattern) + b"\x00"
    else:
        sflags = b""
        if flags & re.IGNORECASE:
            sflags += b"i"
        if flags & re.LOCALE:
            sflags += b"l"
        if flags & re.MULTILINE:
            sflags += b"m"
        if flags & re.DOTALL:
            sflags += b"s"
        if flags & re.UNICODE:
            sflags += b"u"
        if flags & re.VERBOSE:
            sflags += b"x"
        sflags += b"\x00"
        return b"\x0B" + name + _make_c_string_check(value.pattern) + sflags


def _encode_code(name: bytes, value: Code, dummy: Any, opts: CodecOptions) -> bytes:
    """编码 bson.code.Code。"""
    cstring = _make_c_string(value)
    cstrlen = len(cstring)
    if value.scope is None:
        return b"\x0D" + name + _PACK_INT(cstrlen) + cstring
    scope = _dict_to_bson(value.scope, False, opts, False)
    full_length = _PACK_INT(8 + cstrlen + len(scope))
    return b"\x0F" + name + full_length + _PACK_INT(cstrlen) + cstring + scope


def _encode_int(name: bytes, value: int, dummy0: Any, dummy1: Any) -> bytes:
    """将 Python 整数编码为 BSON。"""
    if -2147483648 <= value <= 2147483647:
        return b"\x10" + name + _PACK_INT(value)
    else:
        try:
            return b"\x12" + name + _PACK_LONG(value)
        except struct.error:
            raise OverflowError("BSON can only handle up to 8-byte ints")


def _encode_timestamp(name: bytes, value: Any, dummy0: Any, dummy1: Any) -> bytes:
    """编码 bson.timestamp.Timestamp。"""
    return b"\x11" + name + _PACK_TIMESTAMP(value.inc, value.time)


def _encode_long(name: bytes, value: Any, dummy0: Any, dummy1: Any) -> bytes:
    """将 Python 的 long 类型编码（Python 2.x）"""
    try:
        return b"\x12" + name + _PACK_LONG(value)
    except struct.error:
        raise OverflowError("BSON can only handle up to 8-byte ints")


def _encode_decimal128(name: bytes, value: Decimal128, dummy0: Any, dummy1: Any) -> bytes:
    """编码 bson.decimal128.Decimal128。"""
    return b"\x13" + name + value.bid


def _encode_minkey(name: bytes, dummy0: Any, dummy1: Any, dummy2: Any) -> bytes:
    """编码 bson.min_key.MinKey。"""
    return b"\xFF" + name


def _encode_maxkey(name: bytes, dummy0: Any, dummy1: Any, dummy2: Any) -> bytes:
    """编码 bson.max_key.MaxKey。"""
    return b"\x7F" + name


# 每个编码器函数的签名是：
#   - name: utf-8 字节
#   - value: 一个 Python 数据类型，e.g。一个 Python 整数用于 _encode_int。
#   - check_keys: bool, 是否检查无效名称
#   - opts: 一个 CodecOptions
_ENCODERS = {
    bool: _encode_bool,
    bytes: _encode_bytes,
    datetime.datetime: _encode_datetime,
    DatetimeMS: _encode_datetime_ms,
    dict: _encode_mapping,
    float: _encode_float,
    int: _encode_int,
    list: _encode_list,
    str: _encode_text,
    tuple: _encode_list,
    type(None): _encode_none,
    uuid.UUID: _encode_uuid,
    Binary: _encode_binary,
    Int64: _encode_long,
    Code: _encode_code,
    DBRef: _encode_dbref,
    MaxKey: _encode_maxkey,
    MinKey: _encode_minkey,
    ObjectId: _encode_objectid,
    Regex: _encode_regex,
    RE_TYPE: _encode_regex,
    SON: _encode_mapping,
    Timestamp: _encode_timestamp,
    Decimal128: _encode_decimal128,
    # 特殊情况。此条目将 never 被直接查找。
    _abc.Mapping: _encode_mapping,
}


_MARKERS = {
    5: _encode_binary,
    7: _encode_objectid,
    11: _encode_regex,
    13: _encode_code,
    17: _encode_timestamp,
    18: _encode_long,
    100: _encode_dbref,
    127: _encode_maxkey,
    255: _encode_minkey,
}


_BUILT_IN_TYPES = tuple(t for t in _ENCODERS)


def _name_value_to_bson(
    name: bytes,
    value: Any,
    check_keys: bool,
    opts: CodecOptions,
    in_custom_call: bool = False,
    in_fallback_call: bool = False,
) -> bytes:
    """对单个名称/值对进行编码。"""
    # 首先检查类型是否已缓存。KeyError只会发生在每个子类型一次。
    try:
        return _ENCODERS[type(value)](name, value, check_keys, opts)  # type: ignore
    except KeyError:
        pass

    # 其次，尝试 _type_marker。这必须在下面的循环之前完成，因为用户可能子类化了我们自定义的类型，
    # 而该类型又继承了 Python 内置类型（e.g. 二进制）。
    marker = getattr(value, "_type_marker", None)
    if isinstance(marker, int) and marker in _MARKERS:
        func = _MARKERS[marker]
        # 缓存此类型以加快后续查找速度。
        _ENCODERS[type(value)] = func
        return func(name, value, check_keys, opts)  # type: ignore

    # 第三，检查是否为该类型注册了类型编码器。
    # 注意，已注册自定义类型的子类型不会自动编码。
    if not in_custom_call and opts.type_registry._encoder_map:
        custom_encoder = opts.type_registry._encoder_map.get(type(value))
        if custom_encoder is not None:
            return _name_value_to_bson(
                name, custom_encoder(value), check_keys, opts, in_custom_call=True
            )

    # 第四，测试每个基础类型。这只会发生一次，对于一个支持基础类型的子类型。与C扩展不同，这是在尝试自定义类型编码器之后进行的，因为检查每个子类型会很耗时。
    for base in _BUILT_IN_TYPES:
        if isinstance(value, base):
            func = _ENCODERS[base]
            # 缓存此类型以加快后续查找速度。
            _ENCODERS[type(value)] = func
            return func(name, value, check_keys, opts)  # type: ignore

    # 作为最后的尝试，使用回退编码器，如果用户已提供的话。
    fallback_encoder = opts.type_registry._fallback_encoder
    if not in_fallback_call and fallback_encoder is not None:
        return _name_value_to_bson(
            name, fallback_encoder(value), check_keys, opts, in_fallback_call=True
        )

    raise InvalidDocument("cannot encode object: %r, of type: %r" % (value, type(value)))


def _element_to_bson(key: Any, value: Any, check_keys: bool, opts: CodecOptions) -> bytes:
    """编码一个单一的键值对。"""
    if not isinstance(key, str):
        raise InvalidDocument("documents must have only string keys, key was %r" % (key,))
    if check_keys:
        if key.startswith("$"):
            raise InvalidDocument("key %r must not start with '$'" % (key,))
        if "." in key:
            raise InvalidDocument("key %r must not contain '.'" % (key,))

    name = _make_name(key)
    return _name_value_to_bson(name, value, check_keys, opts)


def _dict_to_bson(doc: Any, check_keys: bool, opts: CodecOptions, top_level: bool = True) -> bytes:
    """将文档编码为 BSON。"""
    if _raw_document_class(doc):
        return cast(bytes, doc.raw)
    try:
        elements = []
        if top_level and "_id" in doc:
            elements.append(_name_value_to_bson(b"_id\x00", doc["_id"], check_keys, opts))
        for key, value in doc.items():
            if not top_level or key != "_id":
                elements.append(_element_to_bson(key, value, check_keys, opts))
    except AttributeError:
        raise TypeError("encoder expected a mapping type but got: %r" % (doc,))

    encoded = b"".join(elements)
    return _PACK_INT(len(encoded) + 5) + encoded + b"\x00"


if _USE_C:
    _dict_to_bson = _cbson._dict_to_bson  # noqa: F811


_CODEC_OPTIONS_TYPE_ERROR = TypeError("codec_options must be an instance of CodecOptions")


_DocumentIn = Mapping[str, Any]
_ReadableBuffer = Union[bytes, memoryview, "mmap", "array"]


def encode(
    document: _DocumentIn,
    check_keys: bool = False,
    codec_options: CodecOptions = DEFAULT_CODEC_OPTIONS,
) -> bytes:
    """将文档编码为 BSON。

    文档可以是任何映射类型（如 :class:`dict`）。

    `document` 须为映射，其键须为字符串（Python 3 中为 :class:`str`）；否则抛出 :class:`TypeError`。
    内容无法转换为 :class:`BSON` 时抛出 :class:`~bson.errors.InvalidDocument`。

    :Parameters:
      - `document`: 文档的映射类型
      - `check_keys` (optional): 检查键是否以 '$' 开头或
        包含 '.' 时，无论哪种情况都会引发 :class:`~bson.errors.InvalidDocument`。
      - `codec_options`（可选）：:class:`~bson.codec_options.CodecOptions`的一个实例。

    .. versionadded:: 3.9
    """
    if not isinstance(codec_options, CodecOptions):
        raise _CODEC_OPTIONS_TYPE_ERROR

    return _dict_to_bson(document, check_keys, codec_options)


def decode(
    data: _ReadableBuffer, codec_options: "Optional[CodecOptions[_DocumentType]]" = None
) -> _DocumentType:
    """解码 BSON 为文档。

    默认情况下，返回的是以“Python”格式表示的“BSON”文档，即“:class:`dict`”类型。
    如果需要使用其他“:class:`MutableMapping`”类型的编码器，
    可以配置“:class:`~bson.codec_options.CodecOptions`”类来实现。

        >>> import collections  # 来自 Python 标准库。
        >>> import bson
        >>> from .codec_options import CodecOptions
        >>> data = bson.encode({'a': 1})
        >>> decoded_doc = bson.decode(data)
        <type 'dict'>
        >>> options = CodecOptions(document_class=collections.OrderedDict)
        >>> decoded_doc = bson.decode(data, codec_options=options)
        >>> type(decoded_doc)
        <class 'collections.OrderedDict'>

    :Parameters:
      - `data`: 数据的 BSON 解码。任何实现 bytes-like 接口的对象均可。
        缓冲协议。
      - `codec_options`（可选）：:class:`~bson.codec_options.CodecOptions`的一个实例。

    .. versionadded:: 3.9
    """
    opts: CodecOptions = codec_options or DEFAULT_CODEC_OPTIONS
    if not isinstance(opts, CodecOptions):
        raise _CODEC_OPTIONS_TYPE_ERROR

    return _bson_to_dict(data, opts)


def _decode_all(data: _ReadableBuffer, opts: "CodecOptions[_DocumentType]") -> List[_DocumentType]:
    """解码 BSON 数据为多个文档。"""
    data, view = get_data_and_view(data)
    data_len = len(data)
    docs: List[_DocumentType] = []
    position = 0
    end = data_len - 1
    use_raw = _raw_document_class(opts.document_class)
    try:
        while position < end:
            obj_size = _UNPACK_INT_FROM(data, position)[0]
            if data_len - position < obj_size:
                raise InvalidBSON("invalid object size")
            obj_end = position + obj_size - 1
            if data[obj_end] != 0:
                raise InvalidBSON("bad eoo")
            if use_raw:
                docs.append(opts.document_class(data[position : obj_end + 1], opts))  # type: ignore
            else:
                docs.append(_elements_to_dict(data, view, position + 4, obj_end, opts))
            position += obj_size
        return docs
    except InvalidBSON:
        raise
    except Exception:
        # 更改异常类型为 InvalidBSON 但保留调用栈跟踪。
        _, exc_value, exc_tb = sys.exc_info()
        raise InvalidBSON(str(exc_value)).with_traceback(exc_tb)


if _USE_C:
    _decode_all = _cbson._decode_all  # noqa: F811


def decode_all(
    data: _ReadableBuffer, codec_options: "Optional[CodecOptions[_DocumentType]]" = None
) -> List[_DocumentType]:
    """解码 BSON 数据为多个文档。

    `data` 必须是实现缓冲协议的字节-like 对象，提供拼接有效的 BSON 编码文档。

    :Parameters:
      - `data`: BSON 数据
      - `codec_options`（可选）：:class:`~bson.codec_options.CodecOptions`的一个实例。

    .. versionchanged:: 3.9
       支持实现缓冲协议的字节-like 对象。

    .. versionchanged:: 3.0
       已移除`compile_re`选项：现在PyMongo总是作为:class:`~bson.regex.Regex`对象来表示BSON正则表达式。
       可以使用:meth:`~bson.regex.Regex.try_compile`将BSON正则表达式转换为Python正则表达式对象。

       用 `codec_options` 替代 `as_class`、`tz_aware` 和 `uuid_subtype` 选项。
    """
    opts = codec_options or DEFAULT_CODEC_OPTIONS
    if not isinstance(opts, CodecOptions):
        raise _CODEC_OPTIONS_TYPE_ERROR

    return _decode_all(data, opts)  # type: ignore[arg-type]


def _decode_selective(rawdoc: Any, fields: Any, codec_options: Any) -> Mapping[Any, Any]:
    if _raw_document_class(codec_options.document_class):
        # 若 document_class 为 RawBSONDocument，则使用普通字典解码命令响应。
        doc = {}
    else:
        # 否则使用指定的 document_class。
        doc = codec_options.document_class()
    for key, value in rawdoc.items():
        if key in fields:
            if fields[key] == 1:
                doc[key] = _bson_to_dict(rawdoc.raw, codec_options)[key]
            else:
                doc[key] = _decode_selective(value, fields[key], codec_options)
        else:
            doc[key] = value
    return doc


def _array_of_documents_to_buffer(view: memoryview) -> bytes:
    # 提取每个文档的原始字节数据。
    position = 0
    _, end = _get_object_size(view, position, len(view))
    position += 4
    buffers: List[memoryview] = []
    append = buffers.append
    while position < end - 1:
        # 只需跳过键。
        while view[position] != 0:
            position += 1
        position += 1
        obj_size, _ = _get_object_size(view, position, end)
        append(view[position : position + obj_size])
        position += obj_size
    if position != end:
        raise InvalidBSON("bad object or element length")
    return b"".join(buffers)


if _USE_C:
    _array_of_documents_to_buffer = _cbson._array_of_documents_to_buffer  # noqa: F811


def _convert_raw_document_lists_to_streams(document: Any) -> None:
    """将原始文档数组转换为 BSON 文档的流。"""
    cursor = document.get("cursor")
    if not cursor:
        return
    for key in ("firstBatch", "nextBatch"):
        batch = cursor.get(key)
        if not batch:
            continue
        data = _array_of_documents_to_buffer(batch)
        if data:
            cursor[key] = [data]
        else:
            cursor[key] = []


def _decode_all_selective(data: Any, codec_options: CodecOptions, fields: Any) -> List[Any]:
    """按调用方提供的类型解码器，将 BSON 数据解码为一份文档。

    参数：
      - `data`：一份完整、有效的 BSON 编码文档。
      - `codec_options`：带有自定义类型解码器的 :class:`~bson.codec_options.CodecOptions`。
      若没有解码器，效果与 ``decode_all`` 相同。
      - `fields`：指定需要自定义解码的字段路径。例如解码 'field1.subfield1' 中的对象列表时，
      传入 ``{'field1': {'subfield1': 1}}``。此参数为空映射或 None 时，效果与 ``decode_all`` 相同。

    返回仅含解码后文档的列表 ``document_list``。

    .. versionadded:: 3.8
    """
    if not codec_options.type_registry._decoder_map:
        return decode_all(data, codec_options)

    if not fields:
        return decode_all(data, codec_options.with_options(type_registry=None))

    # 解码文档用于内部使用。
    from .raw_bson import RawBSONDocument

    internal_codec_options = codec_options.with_options(
        document_class=RawBSONDocument, type_registry=None
    )
    _doc = _bson_to_dict(data, internal_codec_options)
    return [
        _decode_selective(
            _doc,
            fields,
            codec_options,
        )
    ]


def decode_iter(
    data: bytes, codec_options: "Optional[CodecOptions[_DocumentType]]" = None
) -> Iterator[_DocumentType]:
    """解码 BSON 数据为多个文档并作为生成器返回。

    与 decode_all 函数类似，但逐个返回文档。

    `data` 必须是拼接后的有效 BSON 编码文档字符串。

    :Parameters:
      - `data`: BSON 数据
      - `codec_options`（可选）：:class:`~bson.codec_options.CodecOptions`的一个实例。

    .. versionchanged:: 3.0
       用 `codec_options` 替代 `as_class`、`tz_aware` 和 `uuid_subtype` 选项。

    .. versionadded:: 2.8
    """
    opts = codec_options or DEFAULT_CODEC_OPTIONS
    if not isinstance(opts, CodecOptions):
        raise _CODEC_OPTIONS_TYPE_ERROR

    position = 0
    end = len(data) - 1
    while position < end:
        obj_size = _UNPACK_INT_FROM(data, position)[0]
        elements = data[position : position + obj_size]
        position += obj_size

        yield _bson_to_dict(elements, opts)


def decode_file_iter(
    file_obj: Union[BinaryIO, IO], codec_options: "Optional[CodecOptions[_DocumentType]]" = None
) -> Iterator[_DocumentType]:
    """解码文件中的 bson 数据为多个文档，并作为生成器返回。

    与 decode_all 函数功能类似，但从文件对象中分块读取并分块解析 BSON，逐个生成文档。

    :Parameters:
      - `file_obj`: 包含 BSON 数据的文件对象。
      - `codec_options`（可选）：:class:`~bson.codec_options.CodecOptions`的一个实例。

    .. versionchanged:: 3.0
       用 `codec_options` 替代 `as_class`、`tz_aware` 和 `uuid_subtype` 选项。

    .. versionadded:: 2.8
    """
    opts = codec_options or DEFAULT_CODEC_OPTIONS
    while True:
        # 读取下一个对象的大小。
        size_data = file_obj.read(4)
        if not size_data:
            break  # 文件处理已完成。
        elif len(size_data) != 4:
            raise InvalidBSON("cut off in middle of objsize")
        obj_size = _UNPACK_INT_FROM(size_data, 0)[0] - 4
        elements = size_data + file_obj.read(max(0, obj_size))
        yield _bson_to_dict(elements, opts)


def is_valid(bson: bytes) -> bool:
    """检查给定的字符串是否表示有效的 :class:`BSON` 数据。

    如果`bson`不是:class:`str`的实例（在Python中即为:class:`bytes`不等于3），
    则返回:class:`TypeError`。如果`bson`是有效的:class:`BSON`，则返回``True``；否则返回``False``。

    :Parameters:
      - `bson`: 需要验证的数据
    """
    if not isinstance(bson, bytes):
        raise TypeError("BSON data must be an instance of a subclass of bytes")

    try:
        _bson_to_dict(bson, DEFAULT_CODEC_OPTIONS)
        return True
    except Exception:
        return False


class BSON(bytes):
    """BSON (二进制 JSON) 数据。

    .. warning:: 使用此类进行 BSON 编码和解码会增加性能
       # 为提高性能，请使用模块级别的函数
       :func:`encode` and :func:`decode` instead.
    """

    @classmethod
    def encode(
        cls: Type["BSON"],
        document: _DocumentIn,
        check_keys: bool = False,
        codec_options: CodecOptions = DEFAULT_CODEC_OPTIONS,
    ) -> "BSON":
        """将文档编码为一个新的 :class:`BSON` 实例。

        文档可以是任何映射类型（如 :class:`dict`）。

        `document` 须为映射，其键须为字符串（Python 3 中为 :class:`str`）；否则抛出 :class:`TypeError`。
        内容无法转换为 :class:`BSON` 时抛出 :class:`~bson.errors.InvalidDocument`。

        :Parameters:
          - `document`: 文档的映射类型
          - `check_keys` (optional): 检查键是否以 '$' 开头或
            包含 '.' 时，无论哪种情况都会引发 :class:`~bson.errors.InvalidDocument`。
          - `codec_options`（可选）：:class:`~bson.codec_options.CodecOptions`的一个实例。

        .. versionchanged:: 3.0
           用 `codec_options` 替代 `uuid_subtype` 选项。
        """
        return cls(encode(document, check_keys, codec_options))

    def decode(self, codec_options: "CodecOptions[_DocumentType]" = DEFAULT_CODEC_OPTIONS) -> _DocumentType:  # type: ignore[override,assignment]
        """解码此 BSON 数据。

        默认情况下，返回的是以“Python”格式表示的“BSON”文档，即“:class:`dict`”类型。
        如果需要使用其他“:class:`MutableMapping`”类型的编码器，
        可以配置“:class:`~bson.codec_options.CodecOptions`”类来实现。

            >>> import collections  # 来自 Python 标准库。
            >>> import bson
            >>> from .codec_options import CodecOptions
            >>> data = bson.BSON.encode({'a': 1})
            >>> decoded_doc = bson.BSON(data).decode()
            <type 'dict'>
            >>> options = CodecOptions(document_class=collections.OrderedDict)
            >>> decoded_doc = bson.BSON(data).decode(codec_options=options)
            >>> type(decoded_doc)
            <class 'collections.OrderedDict'>

        :Parameters:
          - `codec_options`（可选）：:class:`~bson.codec_options.CodecOptions`的一个实例。

        .. versionchanged:: 3.0
           已移除`compile_re`选项：现在PyMongo总是作为:class:`~bson.regex.Regex`对象来表示BSON正则表达式。
           可以使用:meth:`~bson.regex.Regex.try_compile`将BSON正则表达式转换为Python正则表达式对象。

           用 `codec_options` 替代 `as_class`、`tz_aware` 和 `uuid_subtype` 选项。
        """
        return decode(self, codec_options)


def has_c() -> bool:
    """C扩展已安装吗？"""
    return _USE_C


def _after_fork():
    """释放 ObjectID 锁定子点。"""
    if ObjectId._inc_lock.locked():
        ObjectId._inc_lock.release()


if hasattr(os, "register_at_fork"):
    # 此操作将在调用 fork 时所在的线程中运行。
    # 如果在同一线程的临界区域进行 fork，应该会失败。
    # 这是可以接受的，因为我们从不会直接在关键区域调用 fork。
    os.register_at_fork(after_in_child=_after_fork)
