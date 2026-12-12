# 版权所有 © 2013 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""MongoDB 正则表达式工具。"""

import re
from typing import Any, Generic, Pattern, Type, TypeVar, Union

from ._helpers import _getstate_slots, _setstate_slots
from .son import RE_TYPE


def str_flags_to_int(str_flags: str) -> int:
    flags = 0
    if "i" in str_flags:
        flags |= re.IGNORECASE
    if "l" in str_flags:
        flags |= re.LOCALE
    if "m" in str_flags:
        flags |= re.MULTILINE
    if "s" in str_flags:
        flags |= re.DOTALL
    if "u" in str_flags:
        flags |= re.UNICODE
    if "x" in str_flags:
        flags |= re.VERBOSE

    return flags


_T = TypeVar("_T", str, bytes)


class Regex(Generic[_T]):
    """BSON 正则表达式数据。"""

    __slots__ = ("pattern", "flags")

    __getstate__ = _getstate_slots
    __setstate__ = _setstate_slots

    _type_marker = 11

    @classmethod
    def from_native(cls: Type["Regex"], regex: "Pattern[_T]") -> "Regex[_T]":
        """将一个Python正则表达式转换为一个``Regex``实例。

        请注意，在Python和3中，从:class:`str`编译出的正则表达式会设置``re.UNICODE``标志。
        如果不需要将这一标志存储于BSON正则表达式中，请先将其取消设置。::

          >>> pattern = re.compile('.*')
          >>> regex = Regex.from_native(pattern)
          >>> regex.flags ^= re.UNICODE
          >>> db.collection.insert_one({'pattern': regex})

        :Parameters:
          - `regex`: 由 ``re.compile()`` 生成的正则表达式对象。

        .. warning::
           MongoDB 使用 `PCRE`_，其正则语法和标志与 Python 不同。从服务器读取的表达式可能无法在 Python 中编译，
           或产生与 MongoDB 查询不同的匹配结果。

        .. _PCRE: http://www.pcre.org/
        """
        if not isinstance(regex, RE_TYPE):
            raise TypeError("regex must be a compiled regular expression, not %s" % type(regex))

        return Regex(regex.pattern, regex.flags)

    def __init__(self, pattern: _T, flags: Union[str, int] = 0) -> None:
        """BSON 正则表达式数据。

        此类可用于存储和检索与 Python 正则表达式方言不兼容的正则表达式。

        :Parameters:
          - `pattern`: string
          - `flags`: (可选) 整数位掩码，或标志位字符串
            字符如 "im" 用于 IGNORECASE 和 MULTILINE。
        """
        if not isinstance(pattern, (str, bytes)):
            raise TypeError("pattern must be a string, not %s" % type(pattern))
        self.pattern: _T = pattern

        if isinstance(flags, str):
            self.flags = str_flags_to_int(flags)
        elif isinstance(flags, int):
            self.flags = flags
        else:
            raise TypeError("flags must be a string or int, not %s" % type(flags))

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, Regex):
            return self.pattern == other.pattern and self.flags == other.flags
        else:
            return NotImplemented

    __hash__ = None  # type: ignore

    def __ne__(self, other: Any) -> bool:
        return not self == other

    def __repr__(self):
        return "Regex(%r, %r)" % (self.pattern, self.flags)

    def try_compile(self) -> "Pattern[_T]":
        """将 :class:`Regex` 编译为 Python 正则表达式。

        .. warning::
           MongoDB 使用 `PCRE`_，其正则语法和标志与 Python 不同。从服务器读取的表达式可能无法在 Python 中编译，
           或产生不同的匹配结果。:meth:`try_compile()` 可能抛出 :exc:`re.error`。

        .. _PCRE: http://www.pcre.org/
        """
        return re.compile(self.pattern, self.flags)
