# 版权所有 © 2009 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""用于在 BSON 中表示 JavaScript 代码的工具。"""

from collections.abc import Mapping as _Mapping
from typing import Any, Mapping, Optional, Type, Union


class Code(str):
    """BSON'的JavaScript代码类型。

    `code` 须为 :class:`basestring`（Python 3 中为 :class:`str`）；
    `scope` 须为 ``None`` 或 :class:`dict`。类型不符时抛出 :class:`TypeError`。

    作用域变量可以通过将字典作为`scope`参数传递或通过关键字参数设置。如果变量通过关键字参数设置，则会覆盖`scope`字典中该变量的设置。

    :Parameters:
      - `code`: 包含 JavaScript 代码的字符串，用于评估或另一个
        代码实例。在后者情况下，`code`的范围变为该Code的:attr:`scope`。
      - `scope` (optional): 字典表示作用域。
        `code` 应该被评估 - 一个将标识符（作为字符串）映射到值的映射。默认值为 ``None``。
        这会在上述任何与 `code` 关联的范围之后应用。
      - `**kwargs` (可选): 可以将作用域变量作为参数传递。
        关键字参数。这些参数在 `scope` 和 `code` 之后应用。

    .. versionchanged:: 3.4
      :attr:`scope` 的默认值为 ``None`` 而不是 ``{}``。
    """

    _type_marker = 13
    __scope: Union[Mapping[str, Any], None]

    def __new__(
        cls: Type["Code"],
        code: Union[str, "Code"],
        scope: Optional[Mapping[str, Any]] = None,
        **kwargs: Any
    ) -> "Code":
        if not isinstance(code, str):
            raise TypeError("code must be an instance of str")

        self = str.__new__(cls, code)

        try:
            self.__scope = code.scope  # type: ignore
        except AttributeError:
            self.__scope = None

        if scope is not None:
            if not isinstance(scope, _Mapping):
                raise TypeError("scope must be an instance of dict")
            if self.__scope is not None:
                self.__scope.update(scope)  # type: ignore
            else:
                self.__scope = scope

        if kwargs:
            if self.__scope is not None:
                self.__scope.update(kwargs)  # type: ignore
            else:
                self.__scope = kwargs

        return self

    @property
    def scope(self) -> Optional[Mapping[str, Any]]:
        """作用域字典用于此实例或``None``。"""
        return self.__scope

    def __repr__(self):
        return "Code(%s, %r)" % (str.__repr__(self), self.__scope)

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, Code):
            return (self.__scope, str(self)) == (other.__scope, str(other))
        return False

    __hash__: Any = None

    def __ne__(self, other: Any) -> bool:
        return not self == other
