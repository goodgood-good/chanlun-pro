# 版权所有 © 2009-2015 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""用于操作 DBRefs（指向 MongoDB 文档的引用）的工具。"""

from copy import deepcopy
from typing import Any, Mapping, Optional

from ._helpers import _getstate_slots, _setstate_slots
from .son import SON


class DBRef(object):
    """在 MongoDB 中存储的文档的引用。"""

    __slots__ = "__collection", "__id", "__database", "__kwargs"
    __getstate__ = _getstate_slots
    __setstate__ = _setstate_slots
    # DBRef 并不是真正的 BSON "type"，因此这个数字是任意选择的。
    _type_marker = 100

    def __init__(
        self,
        collection: str,
        id: Any,
        database: Optional[str] = None,
        _extra: Optional[Mapping[str, Any]] = None,
        **kwargs: Any
    ) -> None:
        """初始化一个新的 :class:`DBRef`。

        引发 :class:`TypeError` 如果 `collection` 或 `database` 不是 :class:`basestring` 的实例（在 Python 中为 :class:`str` 在 3）。
        `database` 是可选的，允许跨数据库引用文档。任何额外的关键词参数都会在结果嵌入文档中创建额外的字段。

        :Parameters:
          - `collection`: 文档存储的集合名称
          - `id`: 文档的 ``"_id"`` 字段值
          - `database` (optional): 要引用的数据库名称
          - `**kwargs` (可选): 其他关键字参数将
            创建额外的自定义字段

        .. seealso:: 关于`dbrefs <https://dochub.mongodb.org/core/dbrefs>`的MongoDB文档。
        """
        if not isinstance(collection, str):
            raise TypeError("collection must be an instance of str")
        if database is not None and not isinstance(database, str):
            raise TypeError("database must be an instance of str")

        self.__collection = collection
        self.__id = id
        self.__database = database
        kwargs.update(_extra or {})
        self.__kwargs = kwargs

    @property
    def collection(self) -> str:
        """获取此 DBRef 所属集合的名称。"""
        return self.__collection

    @property
    def id(self) -> Any:
        """获取这个 DBRef 的 _id。"""
        return self.__id

    @property
    def database(self) -> Optional[str]:
        """获取此 DBRef 所属数据库的名称。

        返回 None 如果此 DBRef 没有指定数据库。
        """
        return self.__database

    def __getattr__(self, key: Any) -> Any:
        try:
            return self.__kwargs[key]
        except KeyError:
            raise AttributeError(key)

    def as_doc(self) -> SON[str, Any]:
        """获取此 DBRef 的 SON 文档表示。

        一般情况下应用开发者无需使用
        """
        doc = SON([("$ref", self.collection), ("$id", self.id)])
        if self.database is not None:
            doc["$db"] = self.database
        doc.update(self.__kwargs)
        return doc

    def __repr__(self):
        extra = "".join([", %s=%r" % (k, v) for k, v in self.__kwargs.items()])
        if self.database is None:
            return "DBRef(%r, %r%s)" % (self.collection, self.id, extra)
        return "DBRef(%r, %r, %r%s)" % (self.collection, self.id, self.database, extra)

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, DBRef):
            us = (self.__database, self.__collection, self.__id, self.__kwargs)
            them = (other.__database, other.__collection, other.__id, other.__kwargs)
            return us == them
        return NotImplemented

    def __ne__(self, other: Any) -> bool:
        return not self == other

    def __hash__(self) -> int:
        """获取此 :class:`DBRef` 的哈希值。"""
        return hash(
            (self.__collection, self.__id, self.__database, tuple(sorted(self.__kwargs.items())))
        )

    def __deepcopy__(self, memo: Any) -> "DBRef":
        """支持函数用于 `copy.deepcopy()`。"""
        return DBRef(
            deepcopy(self.__collection, memo),
            deepcopy(self.__id, memo),
            deepcopy(self.__database, memo),
            deepcopy(self.__kwargs, memo),
        )
