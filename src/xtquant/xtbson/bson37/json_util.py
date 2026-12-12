# 版权所有 © 2009 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""用于将 Python 的 :mod:`json` 模块与 BSON 文档结合使用的工具。

此模块提供两个辅助方法 `dumps` 和 `loads`，封装了
使用本地:mod:`json`方法，并提供明确的BSON类型转换功能，以便在不同类型之间进行转换。
JSON. :class:`~bson.json_util.JSONOptions` 提供一种方式来控制 JSON 的发出和解析方式，
默认使用 Relaxed Extended JSON 格式。
:mod:`~bson.json_util`还可以生成规范格式或传统的`Extended JSON`格式的数据。
当 :const:`CANONICAL_JSON_OPTIONS` 或 :const:`LEGACY_JSON_OPTIONS` 被提供时，分别使用。

.. _Extended JSON: https://github.com/mongodb/specifications/blob/master/source/extended-json.rst

示例用法（反序列化）：

.. 测试工具::

   >>> from .json_util import loads
   >>> loads('[{"foo": [1, 2]}, {"bar": {"hello": "world"}}, {"code": {"$scope": {}, "$code": "function x() { return 1; }"}}, {"bin": {"$type": "80", "$binary": "AQIDBA=="}}]')
   [{'foo': [1, 2]}, {'bar': {'hello': 'world'}}, {'code': Code('function x() { return 1; }', {})}, {'bin': Binary(b'...', 128)}]

示例用法与:const:`RELAXED_JSON_OPTIONS`（默认值）一起使用：

.. 测试工具::

   >>> from . import Binary, Code
   >>> from .json_util import dumps
   >>> dumps([{'foo': [1, 2]},
   ...        {'bar': {'hello': 'world'}},
   ...        {'code': Code("function x() { return 1; }")},
   ...        {'bin': Binary(b"\x01\x02\x03\x04")}])
   '[{"foo": [1, 2]}, {"bar": {"hello": "world"}}, {"code": {"$code": "function x() { return 1; }"}}, {"bin": {"$binary": {"base64": "AQIDBA==", "subType": "00"}}}]'

示例用法（与 :const:`CANONICAL_JSON_OPTIONS` 一起使用）：

.. 测试工具::

   >>> from . import Binary, Code
   >>> from .json_util import dumps, CANONICAL_JSON_OPTIONS
   >>> dumps([{'foo': [1, 2]},
   ...        {'bar': {'hello': 'world'}},
   ...        {'code': Code("function x() { return 1; }")},
   ...        {'bin': Binary(b"\x01\x02\x03\x04")}],
   ...       json_options=CANONICAL_JSON_OPTIONS)
   '[{"foo": [{"$numberInt": "1"}, {"$numberInt": "2"}]}, {"bar": {"hello": "world"}}, {"code": {"$code": "function x() { return 1; }"}}, {"bin": {"$binary": {"base64": "AQIDBA==", "subType": "00"}}}]'

示例用法（与 :const:`LEGACY_JSON_OPTIONS` 一起使用）：

.. 测试工具::

   >>> from . import Binary, Code
   >>> from .json_util import dumps, LEGACY_JSON_OPTIONS
   >>> dumps([{'foo': [1, 2]},
   ...        {'bar': {'hello': 'world'}},
   ...        {'code': Code("function x() { return 1; }", {})},
   ...        {'bin': Binary(b"\x01\x02\x03\x04")}],
   ...       json_options=LEGACY_JSON_OPTIONS)
   '[{"foo": [1, 2]}, {"bar": {"hello": "world"}}, {"code": {"$code": "function x() { return 1; }", "$scope": {}}}, {"bin": {"$binary": "AQIDBA==", "$type": "00"}}]'

或者，您可以手动将`default`传递给:func:`json.dumps`。
它不会处理 :class:`~bson.binary.Binary` 和 :class:`~bson.code.Code`
instances (作为扩展字符串实例，您无法提供自定义默认值)，但这样会更快，因为递归更少。

.. note::
   如果您的应用程序不需要:class:`JSONOptions`所提供的灵活性，并且大部分时间都用于处理`json_util`模块中的任务，那么可以考虑使用`python-bsonjs <https://pypi.python.org/pypi/python-bsonjs>`来提升性能。`python-bsonjs`是一个快速的BSON到MongoDB扩展JSON的转换器，适用于Python场景，基于`libbson <https://github.com/mongodb/libbson>`构建。使用:class:`~bson.raw_bson.RawBSONDocument`时，`python-bsonjs`与PyMongo的结合效果最佳。
"""

import base64
import datetime
import json
import math
import re
import uuid
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Type, Union, cast

from .binary import ALL_UUID_SUBTYPES, UUID_SUBTYPE, Binary, UuidRepresentation
from .code import Code
from .codec_options import CodecOptions, DatetimeConversion
from .datetime_ms import (
    EPOCH_AWARE,
    DatetimeMS,
    _datetime_to_millis,
    _max_datetime_ms,
    _millis_to_datetime,
)
from .dbref import DBRef
from .decimal128 import Decimal128
from .int64 import Int64
from .max_key import MaxKey
from .min_key import MinKey
from .objectid import ObjectId
from .regex import Regex
from .son import RE_TYPE, SON
from .timestamp import Timestamp
from .tz_util import utc

_RE_OPT_TABLE = {
    "i": re.I,
    "l": re.L,
    "m": re.M,
    "s": re.S,
    "u": re.U,
    "x": re.X,
}


class DatetimeRepresentation:
    LEGACY = 0
    """legacy MongoDB 扩展 JSON 日期时间表示。

    :class:`datetime.datetime` instances will be encoded to JSON in the
    格式 `{"$date": <dateAsMilliseconds>}`，其中 `dateAsMilliseconds` 是一个 64 位有符号整数，
    表示自 Unix 时间戳起的毫秒数 UTC。此为在 PyMongo 版本 3.4 之前的默认编码。

    .. versionadded:: 3.4
    """

    NUMBERLONG = 1
    """NumberLong 时间数字表示。

    :class:`datetime.datetime` instances will be encoded to JSON in the
    格式 `{"$date": {"$numberLong": "<dateAsMilliseconds>"}}`，
    其中 `dateAsMilliseconds` 是一个 64 位有符号整数的字符串表示，用于表示自 Unix 时间戳起的毫秒数 UTC。

    .. versionadded:: 3.4
    """

    ISO8601 = 2
    """以 ISO-8601 表示日期时间。

    不早于 Unix 纪元 UTC 的 :class:`datetime.datetime` 编码为 `{"$date": "<ISO-8601>"}`。
    更早的日期按 :const:`~DatetimeRepresentation.NUMBERLONG` 编码。

    .. versionadded:: 3.4
    """


class JSONMode:
    LEGACY = 0
    """旧的扩展 JSON 表示。

    在此模式下，:func:`~bson.json_util.dumps`生成PyMongo的遗留非标准JSON输出。考虑使用
    :const:`~bson.json_util.JSONMode.RELAXED` or
    :const:`~bson.json_util.JSONMode.CANONICAL` instead.

    .. versionadded:: 3.5
    """

    RELAXED = 1
    """relaxed extended JSON 表示法。

    在此模式下，:func:`~bson.json_util.dumps` 生成 Relaxed Extended JSON，一种接近 JSON 的格式。
    考虑用于如网页 API 等场景，其中发送的文档（或文档的投影）仅使用普通 JSON 类型原语。特别是，``int``，
    :class:`~bson.int64.Int64`, and ``float`` numeric types are represented in
    原生的JSON数字格式。此输出也是最易于人类阅读的，适用于调试和文档编写。

    .. seealso:: Relaxed `Extended JSON`_ 的规范。

    .. versionadded:: 3.5
    """

    CANONICAL = 2
    """标准的 JSON 表示形式。

    在此模式下，:func:`~bson.json_util.dumps` 生成规范扩展的 JSON，一种类型保持的格式。考虑在测试等场景中使用，
    其中需要精确指定 JSON 中的预期类型。特别是，
    ``int``、:class:`~bson.int64.Int64` 和 ``float`` 数值类型会使用类型包装器进行编码。

    .. seealso:: Canonical `Extended JSON`_ 规范。

    .. versionadded:: 3.5
    """


class JSONOptions(CodecOptions):
    """封装 JSON 选项用于 :func:`dumps` 和 :func:`loads`。

    :Parameters:
      - `strict_number_long`: 如果 ``True`` 为真，
      则使用 :class:`~bson.int64.Int64` 类型的对象。
        编码为 MongoDB 扩展的 JSON 严格模式类型 `NumberLong`，
        即 ``'{"$numberLong": "<number>" }'``。否则将编码为 `int`。默认值为 ``False``。
      - `datetime_representation`: 编码时使用的日期时间表示方式
        :class:`datetime.datetime`的实例。默认值为:const:`~DatetimeRepresentation.LEGACY`。
      - `strict_uuid`: 如果 ``True`` 为真，则 :class:`uuid.UUID` 对象会被编码。
        MongoDB 延伸 JSON 的 *Strict mode* 类型 `Binary`。
        否则将编码为 ``'{"$uuid": "<hex>" }'``。默认值为 ``False``。
      - `json_mode`: 用于将 BSON 类型编码为 JSON 的 :class:`JSONMode` 模式。
        扩展 JSON。默认值为 :const:`~JSONMode.LEGACY`。
      - `document_class`: BSON 返回的 :func:`loads` 文档将被
        被解码为这个类的某个实例。必须是:class:`collections.MutableMapping`的子类。默认情况下，
        使用的是:class:`dict`子类。
      - `uuid_representation`: 该字段用于指定 UUID 的编码方式。
      - :class:`~bson.binary.UuidRepresentation`: :class:`~bson.binary.UuidRepresentation`
        用于编码和解码 :class:`uuid.UUID` 实例时使用。
        默认值为 :const:`~bson.binary.UuidRepresentation.UNSPECIFIED`。
      - `tz_aware`: 如果 ``True`` 为真，则启用 MongoDB 扩展 JSON 的 *Strict mode* 类型。
        `Date`将被解码为考虑时区的:class:`datetime.datetime`实例。否则，它们将保持原始状态。默认值为``False``。
      - `tzinfo`: 一个 :class:`datetime.tzinfo` 子类，用于指定时区信息。
        timezone from which :class:`~datetime.datetime` objects should be decoded. 默认为 :const:`~bson.tz_util.utc`.
      - `datetime_conversion`: 指定 UTC 日期时间应如何解码
        指定 BSON 中日期时间的解码方式。'datetime_ms' 返回 DatetimeMS；
        默认值 'datetime' 返回 datetime.datetime，日期越界时抛出 ValueError；
        'datetime_auto' 仅对越界日期返回 DatetimeMS；'datetime_clamp' 将越界值限制在可表示的最小或最大日期。
        详见 :ref:`handling-out-of-range-datetimes`。
      - `args`: :class:`~bson.codec_options.CodecOptions` 的参数
      - `kwargs`: 传递给 :class:`~bson.codec_options.CodecOptions` 的参数

    .. seealso:: Relaxed 和 Canonical 的规范 `Extended JSON`_。

    .. versionchanged:: 4.0
       `json_mode` 的默认值从 :const:`JSONMode.LEGACY` 变更。
       至 :const:`JSONMode.RELAXED`。
       变量`uuid_representation`的默认值已从:const:`~bson.binary.UuidRepresentation.PYTHON_LEGACY`更改为:const:`~bson.binary.UuidRepresentation.UNSPECIFIED`。

    .. versionchanged:: 3.5
       接受可选参数 `json_mode`=`json_mode`。

    .. versionchanged:: 4.0
       将 `tz_aware` 的默认值更改为 False。
    """

    json_mode: int
    strict_number_long: bool
    datetime_representation: int
    strict_uuid: bool

    def __new__(
        cls: Type["JSONOptions"],
        strict_number_long: Optional[bool] = None,
        datetime_representation: Optional[int] = None,
        strict_uuid: Optional[bool] = None,
        json_mode: int = JSONMode.RELAXED,
        *args: Any,
        **kwargs: Any
    ) -> "JSONOptions":
        kwargs["tz_aware"] = kwargs.get("tz_aware", False)
        if kwargs["tz_aware"]:
            kwargs["tzinfo"] = kwargs.get("tzinfo", utc)
        if datetime_representation not in (
            DatetimeRepresentation.LEGACY,
            DatetimeRepresentation.NUMBERLONG,
            DatetimeRepresentation.ISO8601,
            None,
        ):
            raise ValueError(
                "JSONOptions.datetime_representation must be one of LEGACY, "
                "NUMBERLONG, or ISO8601 from DatetimeRepresentation."
            )
        self = cast(JSONOptions, super(JSONOptions, cls).__new__(cls, *args, **kwargs))
        if json_mode not in (JSONMode.LEGACY, JSONMode.RELAXED, JSONMode.CANONICAL):
            raise ValueError(
                "JSONOptions.json_mode must be one of LEGACY, RELAXED, "
                "or CANONICAL from JSONMode."
            )
        self.json_mode = json_mode
        if self.json_mode == JSONMode.RELAXED:
            if strict_number_long:
                raise ValueError("Cannot specify strict_number_long=True with JSONMode.RELAXED")
            if datetime_representation not in (None, DatetimeRepresentation.ISO8601):
                raise ValueError(
                    "datetime_representation must be DatetimeRepresentation."
                    "ISO8601 or omitted with JSONMode.RELAXED"
                )
            if strict_uuid not in (None, True):
                raise ValueError("Cannot specify strict_uuid=False with JSONMode.RELAXED")
            self.strict_number_long = False
            self.datetime_representation = DatetimeRepresentation.ISO8601
            self.strict_uuid = True
        elif self.json_mode == JSONMode.CANONICAL:
            if strict_number_long not in (None, True):
                raise ValueError("Cannot specify strict_number_long=False with JSONMode.RELAXED")
            if datetime_representation not in (None, DatetimeRepresentation.NUMBERLONG):
                raise ValueError(
                    "datetime_representation must be DatetimeRepresentation."
                    "NUMBERLONG or omitted with JSONMode.RELAXED"
                )
            if strict_uuid not in (None, True):
                raise ValueError("Cannot specify strict_uuid=False with JSONMode.RELAXED")
            self.strict_number_long = True
            self.datetime_representation = DatetimeRepresentation.NUMBERLONG
            self.strict_uuid = True
        else:  # 使用旧版 JSONMode.LEGACY 模式。
            self.strict_number_long = False
            self.datetime_representation = DatetimeRepresentation.LEGACY
            self.strict_uuid = False
            if strict_number_long is not None:
                self.strict_number_long = strict_number_long
            if datetime_representation is not None:
                self.datetime_representation = datetime_representation
            if strict_uuid is not None:
                self.strict_uuid = strict_uuid
        return self

    def _arguments_repr(self) -> str:
        return (
            "strict_number_long=%r, "
            "datetime_representation=%r, "
            "strict_uuid=%r, json_mode=%r, %s"
            % (
                self.strict_number_long,
                self.datetime_representation,
                self.strict_uuid,
                self.json_mode,
                super(JSONOptions, self)._arguments_repr(),
            )
        )

    def _options_dict(self) -> Dict[Any, Any]:
        # TODO: PYTHON-2442 使用 _asdict() 代替
        options_dict = super(JSONOptions, self)._options_dict()
        options_dict.update(
            {
                "strict_number_long": self.strict_number_long,
                "datetime_representation": self.datetime_representation,
                "strict_uuid": self.strict_uuid,
                "json_mode": self.json_mode,
            }
        )
        return options_dict

    def with_options(self, **kwargs: Any) -> "JSONOptions":
        """
        复制这个 JSONOptions，覆盖一些选项::

            >>> from .json_util import CANONICAL_JSON_OPTIONS
            >>> CANONICAL_JSON_OPTIONS.tz_aware
            True
            >>> json_options = CANONICAL_JSON_OPTIONS.with_options(tz_aware=False, tzinfo=None)
            >>> json_options.tz_aware
            False

        .. versionadded:: 3.12
        """
        opts = self._options_dict()
        for opt in ("strict_number_long", "datetime_representation", "strict_uuid", "json_mode"):
            opts[opt] = kwargs.get(opt, getattr(self, opt))
        opts.update(kwargs)
        return JSONOptions(**opts)


LEGACY_JSON_OPTIONS: JSONOptions = JSONOptions(json_mode=JSONMode.LEGACY)
""":class:`JSONOptions` for encoding to PyMongo's legacy JSON format.

.. seealso:: :const:`bson.json_util.JSONMode.LEGACY`: 用于解码 BSON 的 JSON 模式，遵循传统方式。

.. versionadded:: 3.5
"""

CANONICAL_JSON_OPTIONS: JSONOptions = JSONOptions(json_mode=JSONMode.CANONICAL)
""":class:`JSONOptions` for Canonical Extended JSON.

.. seealso:: :const:`bson.json_util.JSONMode.CANONICAL`: 用于 BSON 编解码和 Python 接口的 JSON 模式，支持标准 JSON 格式。

.. versionadded:: 3.5
"""

RELAXED_JSON_OPTIONS: JSONOptions = JSONOptions(json_mode=JSONMode.RELAXED)
""":class:`JSONOptions` for Relaxed Extended JSON.

.. seealso:: :const:`bson.json_util.JSONMode.RELAXED`: BSON 解码模式，允许非标准 JSON 结构。

.. versionadded:: 3.5
"""

DEFAULT_JSON_OPTIONS: JSONOptions = RELAXED_JSON_OPTIONS
"""JSON 编解码使用的默认 :class:`JSONOptions`，等同于 :const:`RELAXED_JSON_OPTIONS`。

.. versionchanged:: 4.0
   默认配置由 :const:`LEGACY_JSON_OPTIONS` 改为 :const:`RELAXED_JSON_OPTIONS`。

.. versionadded:: 3.4
"""


def dumps(obj: Any, *args: Any, **kwargs: Any) -> str:
    """辅助函数，封装 :func:`json.dumps`。

    这是一个递归函数，可以处理所有类型的BSON，包括:class:`~bson.binary.Binary`和:class:`~bson.code.Code`。

    :Parameters:
      - `json_options`: 用于修改的 :class:`JSONOptions` 实例。
        对MongoDB类型进行扩展处理，即转换为JSON类型。默认值为:const:`DEFAULT_JSON_OPTIONS`。

    .. versionchanged:: 4.0
       现在默认使用:const:`DEFAULT_JSON_OPTIONS`来输出MongoDB的放松版扩展格式JSON。

    .. versionchanged:: 3.4
       接受可选参数 `json_options`。见 :class:`JSONOptions`。
    """
    json_options = kwargs.pop("json_options", DEFAULT_JSON_OPTIONS)
    return json.dumps(_json_convert(obj, json_options), *args, **kwargs)


def loads(s: str, *args: Any, **kwargs: Any) -> Any:
    """辅助函数，封装 :func:`json.loads`。

    自动传递 object_hook 用于 BSON 类型转换。

    在无效的 MongoDB 扩展 JSON 情况下，
    会触发 ``TypeError``、``ValueError``、``KeyError`` 或 :exc:`~bson.errors.InvalidId` 的触发。

    :Parameters:
      - `json_options`: 用于修改的 :class:`JSONOptions` 实例。
        MongoDB扩展JSON类型的解码。默认值为:const:`DEFAULT_JSON_OPTIONS`。

    .. versionchanged:: 4.0
       现在默认将 :class:`datetime.datetime` 实例加载为 naive 类型。要加载带时区意识的实例，
       请使用 `json_options` 参数。
       见 :ref:`tz_aware_default_change` 以获取示例。

    .. versionchanged:: 3.5
       解析松散和标准扩展JSON以及PyMongo的旧格式。现在在解析JSON类型包装器时，若值类型错误或包含额外键，
       会引发``TypeError``或``ValueError``。

    .. versionchanged:: 3.4
       接受可选参数 `json_options`。见 :class:`JSONOptions`。
    """
    json_options = kwargs.pop("json_options", DEFAULT_JSON_OPTIONS)
    kwargs["object_pairs_hook"] = lambda pairs: object_pairs_hook(pairs, json_options)
    return json.loads(s, *args, **kwargs)


def _json_convert(obj: Any, json_options: JSONOptions = DEFAULT_JSON_OPTIONS) -> Any:
    """递归辅助方法，将 BSON 类型转换为 json 所需格式。"""
    if hasattr(obj, "items"):
        return SON(((k, _json_convert(v, json_options)) for k, v in obj.items()))
    elif hasattr(obj, "__iter__") and not isinstance(obj, (str, bytes)):
        return list((_json_convert(v, json_options) for v in obj))
    try:
        return default(obj, json_options)
    except TypeError:
        return obj


def object_pairs_hook(
    pairs: Sequence[Tuple[str, Any]], json_options: JSONOptions = DEFAULT_JSON_OPTIONS
) -> Any:
    return object_hook(json_options.document_class(pairs), json_options)


def object_hook(dct: Mapping[str, Any], json_options: JSONOptions = DEFAULT_JSON_OPTIONS) -> Any:
    if "$oid" in dct:
        return _parse_canonical_oid(dct)
    if (
        isinstance(dct.get("$ref"), str)
        and "$id" in dct
        and isinstance(dct.get("$db"), (str, type(None)))
    ):
        return _parse_canonical_dbref(dct)
    if "$date" in dct:
        return _parse_canonical_datetime(dct, json_options)
    if "$regex" in dct:
        return _parse_legacy_regex(dct)
    if "$minKey" in dct:
        return _parse_canonical_minkey(dct)
    if "$maxKey" in dct:
        return _parse_canonical_maxkey(dct)
    if "$binary" in dct:
        if "$type" in dct:
            return _parse_legacy_binary(dct, json_options)
        else:
            return _parse_canonical_binary(dct, json_options)
    if "$code" in dct:
        return _parse_canonical_code(dct)
    if "$uuid" in dct:
        return _parse_legacy_uuid(dct, json_options)
    if "$undefined" in dct:
        return None
    if "$numberLong" in dct:
        return _parse_canonical_int64(dct)
    if "$timestamp" in dct:
        tsp = dct["$timestamp"]
        return Timestamp(tsp["t"], tsp["i"])
    if "$numberDecimal" in dct:
        return _parse_canonical_decimal128(dct)
    if "$dbPointer" in dct:
        return _parse_canonical_dbpointer(dct)
    if "$regularExpression" in dct:
        return _parse_canonical_regex(dct)
    if "$symbol" in dct:
        return _parse_canonical_symbol(dct)
    if "$numberInt" in dct:
        return _parse_canonical_int32(dct)
    if "$numberDouble" in dct:
        return _parse_canonical_double(dct)
    return dct


def _parse_legacy_regex(doc: Any) -> Any:
    pattern = doc["$regex"]
    # 检查是否为 $regex 查询操作符。
    if not isinstance(pattern, (str, bytes)):
        return doc
    flags = 0
    # PyMongo 始终添加 $options 但其他工具可能不添加。
    for opt in doc.get("$options", ""):
        flags |= _RE_OPT_TABLE.get(opt, 0)
    return Regex(pattern, flags)


def _parse_legacy_uuid(doc: Any, json_options: JSONOptions) -> Union[Binary, uuid.UUID]:
    """解码一个 JSON 旧版 $uuid 为 Python UUID。"""
    if len(doc) != 1:
        raise TypeError("Bad $uuid, extra field(s): %s" % (doc,))
    if not isinstance(doc["$uuid"], str):
        raise TypeError("$uuid must be a string: %s" % (doc,))
    if json_options.uuid_representation == UuidRepresentation.UNSPECIFIED:
        return Binary.from_uuid(uuid.UUID(doc["$uuid"]))
    else:
        return uuid.UUID(doc["$uuid"])


def _binary_or_uuid(data: Any, subtype: int, json_options: JSONOptions) -> Union[Binary, uuid.UUID]:
    # 对UUID有特殊的处理方式
    if subtype in ALL_UUID_SUBTYPES:
        uuid_representation = json_options.uuid_representation
        binary_value = Binary(data, subtype)
        if uuid_representation == UuidRepresentation.UNSPECIFIED:
            return binary_value
        if subtype == UUID_SUBTYPE:
            # Legacy behavior: 使用 STANDARD 与二进制子类型 4。
            uuid_representation = UuidRepresentation.STANDARD
        elif uuid_representation == UuidRepresentation.STANDARD:
            # subtype == OLD_UUID_SUBTYPE 遗留行为：STANDARD 与 PYTHON_LEGACY 相同。
            uuid_representation = UuidRepresentation.PYTHON_LEGACY
        return binary_value.as_uuid(uuid_representation)

    if subtype == 0:
        return cast(uuid.UUID, data)
    return Binary(data, subtype)


def _parse_legacy_binary(doc: Any, json_options: JSONOptions) -> Union[Binary, uuid.UUID]:
    if isinstance(doc["$type"], int):
        doc["$type"] = "%02x" % doc["$type"]
    subtype = int(doc["$type"], 16)
    if subtype >= 0xFFFFFF80:  # 处理 mongoexport 值
        subtype = int(doc["$type"][6:], 16)
    data = base64.b64decode(doc["$binary"].encode())
    return _binary_or_uuid(data, subtype, json_options)


def _parse_canonical_binary(doc: Any, json_options: JSONOptions) -> Union[Binary, uuid.UUID]:
    binary = doc["$binary"]
    b64 = binary["base64"]
    subtype = binary["subType"]
    if not isinstance(b64, str):
        raise TypeError("$binary base64 must be a string: %s" % (doc,))
    if not isinstance(subtype, str) or len(subtype) > 2:
        raise TypeError("$binary subType must be a string at most 2 characters: %s" % (doc,))
    if len(binary) != 2:
        raise TypeError('$binary must include only "base64" and "subType" components: %s' % (doc,))

    data = base64.b64decode(b64.encode())
    return _binary_or_uuid(data, int(subtype, 16), json_options)


def _parse_canonical_datetime(
    doc: Any, json_options: JSONOptions
) -> Union[datetime.datetime, DatetimeMS]:
    """解码一个 JSON 日期时间到 Python 的 datetime.datetime。"""
    dtm = doc["$date"]
    if len(doc) != 1:
        raise TypeError("Bad $date, extra field(s): %s" % (doc,))
    # mongoexport 2.6及更高版本
    if isinstance(dtm, str):
        # 解析偏移量
        if dtm[-1] == "Z":
            dt = dtm[:-1]
            offset = "Z"
        elif dtm[-6] in ("+", "-") and dtm[-3] == ":":
            # 带冒号的时区偏移，例如 +08:00。
            dt = dtm[:-6]
            offset = dtm[-6:]
        elif dtm[-5] in ("+", "-"):
            # 时分连续书写的时区偏移，例如 +0800。
            dt = dtm[:-5]
            offset = dtm[-5:]
        elif dtm[-3] in ("+", "-"):
            # 仅含小时的时区偏移，例如 +08。
            dt = dtm[:-3]
            offset = dtm[-3:]
        else:
            dt = dtm
            offset = ""

        # 解析可选的分数秒部分。
        dot_index = dt.rfind(".")
        microsecond = 0
        if dot_index != -1:
            microsecond = int(float(dt[dot_index:]) * 1000000)
            dt = dt[:dot_index]

        aware = datetime.datetime.strptime(dt, "%Y-%m-%dT%H:%M:%S").replace(
            microsecond=microsecond, tzinfo=utc
        )

        if offset and offset != "Z":
            if len(offset) == 6:
                hours, minutes = offset[1:].split(":")
                secs = int(hours) * 3600 + int(minutes) * 60
            elif len(offset) == 5:
                secs = int(offset[1:3]) * 3600 + int(offset[3:]) * 60
            elif len(offset) == 3:
                secs = int(offset[1:3]) * 3600
            if offset[0] == "-":
                secs *= -1
            aware = aware - datetime.timedelta(seconds=secs)

        if json_options.tz_aware:
            if json_options.tzinfo:
                aware = aware.astimezone(json_options.tzinfo)
            if json_options.datetime_conversion == DatetimeConversion.DATETIME_MS:
                return DatetimeMS(aware)
            return aware
        else:
            aware_tzinfo_none = aware.replace(tzinfo=None)
            if json_options.datetime_conversion == DatetimeConversion.DATETIME_MS:
                return DatetimeMS(aware_tzinfo_none)
            return aware_tzinfo_none
    return _millis_to_datetime(int(dtm), json_options)


def _parse_canonical_oid(doc: Any) -> ObjectId:
    """解码一个 JSON ObjectId 为 bson.objectid.ObjectId。"""
    if len(doc) != 1:
        raise TypeError("Bad $oid, extra field(s): %s" % (doc,))
    return ObjectId(doc["$oid"])


def _parse_canonical_symbol(doc: Any) -> str:
    """解码一个 JSON 符号为 Python 字符串。"""
    symbol = doc["$symbol"]
    if len(doc) != 1:
        raise TypeError("Bad $symbol, extra field(s): %s" % (doc,))
    return str(symbol)


def _parse_canonical_code(doc: Any) -> Code:
    """解码一个 JSON 代码为 bson.code.Code。"""
    for key in doc:
        if key not in ("$code", "$scope"):
            raise TypeError("Bad $code, extra field(s): %s" % (doc,))
    return Code(doc["$code"], scope=doc.get("$scope"))


def _parse_canonical_regex(doc: Any) -> Regex:
    """解码一个 JSON 正则表达式为 bson.regex.Regex。"""
    regex = doc["$regularExpression"]
    if len(doc) != 1:
        raise TypeError("Bad $regularExpression, extra field(s): %s" % (doc,))
    if len(regex) != 2:
        raise TypeError(
            'Bad $regularExpression must include only "pattern"'
            'and "options" components: %s' % (doc,)
        )
    opts = regex["options"]
    if not isinstance(opts, str):
        raise TypeError(
            "Bad $regularExpression options, options must be string, was type %s" % (type(opts))
        )
    return Regex(regex["pattern"], opts)


def _parse_canonical_dbref(doc: Any) -> DBRef:
    """解码一个 JSON DBRef 为 bson.dbref.DBRef。"""
    return DBRef(doc.pop("$ref"), doc.pop("$id"), database=doc.pop("$db", None), **doc)


def _parse_canonical_dbpointer(doc: Any) -> Any:
    """解码一个 JSON（已停用）DBPointer 为 bson.dbref.DBRef。"""
    dbref = doc["$dbPointer"]
    if len(doc) != 1:
        raise TypeError("Bad $dbPointer, extra field(s): %s" % (doc,))
    if isinstance(dbref, DBRef):
        dbref_doc = dbref.as_doc()
        # DBPointer 不得包含 $db 在其值中。
        if dbref.database is not None:
            raise TypeError("Bad $dbPointer, extra field $db: %s" % (dbref_doc,))
        if not isinstance(dbref.id, ObjectId):
            raise TypeError("Bad $dbPointer, $id must be an ObjectId: %s" % (dbref_doc,))
        if len(dbref_doc) != 2:
            raise TypeError("Bad $dbPointer, extra field(s) in DBRef: %s" % (dbref_doc,))
        return dbref
    else:
        raise TypeError("Bad $dbPointer, expected a DBRef: %s" % (doc,))


def _parse_canonical_int32(doc: Any) -> int:
    """解码一个 JSON int32 为 Python 整数。"""
    i_str = doc["$numberInt"]
    if len(doc) != 1:
        raise TypeError("Bad $numberInt, extra field(s): %s" % (doc,))
    if not isinstance(i_str, str):
        raise TypeError("$numberInt must be string: %s" % (doc,))
    return int(i_str)


def _parse_canonical_int64(doc: Any) -> Int64:
    """解码一个 JSON int64 为 bson.int64.Int64。"""
    l_str = doc["$numberLong"]
    if len(doc) != 1:
        raise TypeError("Bad $numberLong, extra field(s): %s" % (doc,))
    return Int64(l_str)


def _parse_canonical_double(doc: Any) -> float:
    """解码 JSON 中的双精度浮点数为 Python 浮点数。"""
    d_str = doc["$numberDouble"]
    if len(doc) != 1:
        raise TypeError("Bad $numberDouble, extra field(s): %s" % (doc,))
    if not isinstance(d_str, str):
        raise TypeError("$numberDouble must be string: %s" % (doc,))
    return float(d_str)


def _parse_canonical_decimal128(doc: Any) -> Decimal128:
    """解码一个 JSON decimal128 为 bson.decimal128.Decimal128。"""
    d_str = doc["$numberDecimal"]
    if len(doc) != 1:
        raise TypeError("Bad $numberDecimal, extra field(s): %s" % (doc,))
    if not isinstance(d_str, str):
        raise TypeError("$numberDecimal must be string: %s" % (doc,))
    return Decimal128(d_str)


def _parse_canonical_minkey(doc: Any) -> MinKey:
    """解码一个 JSON MinKey 为 bson.min_key.MinKey。"""
    if type(doc["$minKey"]) is not int or doc["$minKey"] != 1:
        raise TypeError("$minKey value must be 1: %s" % (doc,))
    if len(doc) != 1:
        raise TypeError("Bad $minKey, extra field(s): %s" % (doc,))
    return MinKey()


def _parse_canonical_maxkey(doc: Any) -> MaxKey:
    """解码一个 JSON MaxKey 为 bson.max_key.MaxKey。"""
    if type(doc["$maxKey"]) is not int or doc["$maxKey"] != 1:
        raise TypeError("$maxKey value must be 1: %s", (doc,))
    if len(doc) != 1:
        raise TypeError("Bad $minKey, extra field(s): %s" % (doc,))
    return MaxKey()


def _encode_binary(data: bytes, subtype: int, json_options: JSONOptions) -> Any:
    if json_options.json_mode == JSONMode.LEGACY:
        return SON([("$binary", base64.b64encode(data).decode()), ("$type", "%02x" % subtype)])
    return {
        "$binary": SON([("base64", base64.b64encode(data).decode()), ("subType", "%02x" % subtype)])
    }


def default(obj: Any, json_options: JSONOptions = DEFAULT_JSON_OPTIONS) -> Any:
    # 我们渲染 SON、DBRef 等时保留键顺序，将其转换为 JSON，为此返回 SON 而不是字典。
    if isinstance(obj, ObjectId):
        return {"$oid": str(obj)}
    if isinstance(obj, DBRef):
        return _json_convert(obj.as_doc(), json_options=json_options)
    if isinstance(obj, datetime.datetime):
        if json_options.datetime_representation == DatetimeRepresentation.ISO8601:
            if not obj.tzinfo:
                obj = obj.replace(tzinfo=utc)
                assert obj.tzinfo is not None
            if obj >= EPOCH_AWARE:
                off = obj.tzinfo.utcoffset(obj)
                if (off.days, off.seconds, off.microseconds) == (0, 0, 0):  # type: ignore
                    tz_string = "Z"
                else:
                    tz_string = obj.strftime("%z")
                millis = int(obj.microsecond / 1000)
                fracsecs = ".%03d" % (millis,) if millis else ""
                return {
                    "$date": "%s%s%s" % (obj.strftime("%Y-%m-%dT%H:%M:%S"), fracsecs, tz_string)
                }

        millis = _datetime_to_millis(obj)
        if json_options.datetime_representation == DatetimeRepresentation.LEGACY:
            return {"$date": millis}
        return {"$date": {"$numberLong": str(millis)}}
    if isinstance(obj, DatetimeMS):
        if (
            json_options.datetime_representation == DatetimeRepresentation.ISO8601
            and 0 <= int(obj) <= _max_datetime_ms()
        ):
            return default(obj.as_datetime(), json_options)
        elif json_options.datetime_representation == DatetimeRepresentation.LEGACY:
            return {"$date": str(int(obj))}
        return {"$date": {"$numberLong": str(int(obj))}}
    if json_options.strict_number_long and isinstance(obj, Int64):
        return {"$numberLong": str(obj)}
    if isinstance(obj, (RE_TYPE, Regex)):
        flags = ""
        if obj.flags & re.IGNORECASE:
            flags += "i"
        if obj.flags & re.LOCALE:
            flags += "l"
        if obj.flags & re.MULTILINE:
            flags += "m"
        if obj.flags & re.DOTALL:
            flags += "s"
        if obj.flags & re.UNICODE:
            flags += "u"
        if obj.flags & re.VERBOSE:
            flags += "x"
        if isinstance(obj.pattern, str):
            pattern = obj.pattern
        else:
            pattern = obj.pattern.decode("utf-8")
        if json_options.json_mode == JSONMode.LEGACY:
            return SON([("$regex", pattern), ("$options", flags)])
        return {"$regularExpression": SON([("pattern", pattern), ("options", flags)])}
    if isinstance(obj, MinKey):
        return {"$minKey": 1}
    if isinstance(obj, MaxKey):
        return {"$maxKey": 1}
    if isinstance(obj, Timestamp):
        return {"$timestamp": SON([("t", obj.time), ("i", obj.inc)])}
    if isinstance(obj, Code):
        if obj.scope is None:
            return {"$code": str(obj)}
        return SON([("$code", str(obj)), ("$scope", _json_convert(obj.scope, json_options))])
    if isinstance(obj, Binary):
        return _encode_binary(obj, obj.subtype, json_options)
    if isinstance(obj, bytes):
        return _encode_binary(obj, 0, json_options)
    if isinstance(obj, uuid.UUID):
        if json_options.strict_uuid:
            binval = Binary.from_uuid(obj, uuid_representation=json_options.uuid_representation)
            return _encode_binary(binval, binval.subtype, json_options)
        else:
            return {"$uuid": obj.hex}
    if isinstance(obj, Decimal128):
        return {"$numberDecimal": str(obj)}
    if isinstance(obj, bool):
        return obj
    if json_options.json_mode == JSONMode.CANONICAL and isinstance(obj, int):
        if -(2**31) <= obj < 2**31:
            return {"$numberInt": str(obj)}
        return {"$numberLong": str(obj)}
    if json_options.json_mode != JSONMode.LEGACY and isinstance(obj, float):
        if math.isnan(obj):
            return {"$numberDouble": "NaN"}
        elif math.isinf(obj):
            representation = "Infinity" if obj > 0 else "-Infinity"
            return {"$numberDouble": representation}
        elif json_options.json_mode == JSONMode.CANONICAL:
            # repr() 将返回一个最短的字符串，确保在调用 float() 时能还原原始值。
            return {"$numberDouble": str(repr(obj))}
    raise TypeError("%r is not JSON serializable" % obj)
