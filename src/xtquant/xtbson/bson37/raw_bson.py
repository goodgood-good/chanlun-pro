# 版权所有 © 2015 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""工具用于表示原始 BSON 文档。

插入和检索 RawBSONDocuments
=========================================

示例：在不同数据库/集合间移动文档。

.. 测试工具::

  >>> import bson
  >>> from pymongo import MongoClient
  >>> from .raw_bson import RawBSONDocument
  >>> client = MongoClient(document_class=RawBSONDocument)
  >>> client.drop_database('db')
  >>> client.drop_database('replica_db')
  >>> db = client.db
  >>> result = db.test.insert_many([{'_id': 1, 'a': 1},
  ...                               {'_id': 2, 'b': 1},
  ...                               {'_id': 3, 'c': 1},
  ...                               {'_id': 4, 'd': 1}])
  >>> replica_db = client.replica_db
  >>> for doc in db.test.find():
  ...    print(f"raw document: {doc.raw}")
  ...    print(f"decoded document: {bson.decode(doc.raw)}")
  ...    result = replica_db.test.insert_one(doc)
  raw document: b'...'
  decoded document: {'_id': 1, 'a': 1}
  raw document: b'...'
  decoded document: {'_id': 2, 'b': 1}
  raw document: b'...'
  decoded document: {'_id': 3, 'c': 1}
  raw document: b'...'
  decoded document: {'_id': 4, 'd': 1}

跨数据库移动文档或将二进制数据写入磁盘时，可直接使用原始 BSON 文档，省去解码和重新编码的开销。
"""

from typing import Any, ItemsView, Iterator, Mapping, Optional

from . import _get_object_size, _raw_to_dict
from .codec_options import _RAW_BSON_DOCUMENT_MARKER
from .codec_options import DEFAULT_CODEC_OPTIONS as DEFAULT
from .codec_options import CodecOptions
from .son import SON


def _inflate_bson(
    bson_bytes: bytes, codec_options: CodecOptions, raw_array: bool = False
) -> Mapping[Any, Any]:
    """解码 BSON 文档的顶层字段。

    :Parameters:
      - `bson_bytes`: 该文档所由的 BSON 字节
      - `codec_options`: 一个 codec_options 实例。
        :class:`~bson.codec_options.CodecOptions`，其``document_class``必须等于:class:`RawBSONDocument`。
    """
    # 使用 SON 保持元素顺序。
    return _raw_to_dict(
        bson_bytes, 4, len(bson_bytes) - 1, codec_options, SON(), raw_array=raw_array
    )


class RawBSONDocument(Mapping[str, Any]):
    """MongoDB 文档的表示形式，提供对其组成原始 BSON 字节的访问。

    只有在文档中访问或修改字段时，RawBSONDocument才会解码其字节。
    """

    __slots__ = ("__raw", "__inflated_doc", "__codec_options")
    _type_marker = _RAW_BSON_DOCUMENT_MARKER

    def __init__(self, bson_bytes: bytes, codec_options: Optional[CodecOptions] = None) -> None:
        """创建 :class:`RawBSONDocument`，并保留可直接读取的原始 BSON 字节。仅在访问或修改字段时解码。

        本类型实现标准库的 ``Mapping`` 抽象基类，可按只读 ``dict`` 使用：

            >>> from . import encode
            >>> raw_doc = RawBSONDocument(encode({'_id': 'my_doc'}))
            >>> raw_doc.raw
            b'...'
            >>> raw_doc['_id']
            'my_doc'

        参数：
          - `bson_bytes`：组成该文档的 BSON 字节。
          - `codec_options`：可选的 :class:`~bson.codec_options.CodecOptions`，
          其 ``document_class`` 须为 :class:`RawBSONDocument`。
          默认使用 :attr:`DEFAULT_RAW_BSON_OPTIONS`。

        .. versionchanged:: 3.8
           核验传入的 ``bson_bytes`` 恰好表示一份 BSON 文档。

        .. versionchanged:: 3.5
           显式传入编解码选项时，其 ``document_class`` 须为 :class:`RawBSONDocument`。
        """
        self.__raw = bson_bytes
        self.__inflated_doc: Optional[Mapping[str, Any]] = None
        # 无法在签名中将 codec_options 默认设置为 DEFAULT_RAW_BSON_OPTIONS，
        # 因为它引用了此类 RawBSONDocument。
        if codec_options is None:
            codec_options = DEFAULT_RAW_BSON_OPTIONS
        elif not issubclass(codec_options.document_class, RawBSONDocument):
            raise TypeError(
                "RawBSONDocument cannot use CodecOptions with document "
                "class %s" % (codec_options.document_class,)
            )
        self.__codec_options = codec_options
        # 验证 bson 对象大小。
        _get_object_size(bson_bytes, 0, len(bson_bytes))

    @property
    def raw(self) -> bytes:
        """此文档的原始 BSON 字节。"""
        return self.__raw

    def items(self) -> ItemsView[str, Any]:
        """悠闲地解码并迭代文档中的各个元素。"""
        return self.__inflated.items()

    @property
    def __inflated(self) -> Mapping[str, Any]:
        if self.__inflated_doc is None:
            # 我们已在文档创建时验证过对象的大小，因此无需再次验证。
            # 使用 SON 保持元素顺序。
            self.__inflated_doc = self._inflate_bson(self.__raw, self.__codec_options)
        return self.__inflated_doc

    @staticmethod
    def _inflate_bson(bson_bytes: bytes, codec_options: CodecOptions) -> Mapping[Any, Any]:
        return _inflate_bson(bson_bytes, codec_options)

    def __getitem__(self, item: str) -> Any:
        return self.__inflated[item]

    def __iter__(self) -> Iterator[str]:
        return iter(self.__inflated)

    def __len__(self) -> int:
        return len(self.__inflated)

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, RawBSONDocument):
            return self.__raw == other.raw
        return NotImplemented

    def __repr__(self):
        return "%s(%r, codec_options=%r)" % (
            self.__class__.__name__,
            self.raw,
            self.__codec_options,
        )


class _RawArrayBSONDocument(RawBSONDocument):
    """一个仅在访问时展开子文档和数组的 RawBSONDocument。"""

    @staticmethod
    def _inflate_bson(bson_bytes: bytes, codec_options: CodecOptions) -> Mapping[Any, Any]:
        return _inflate_bson(bson_bytes, codec_options, raw_array=True)


DEFAULT_RAW_BSON_OPTIONS: CodecOptions = DEFAULT.with_options(document_class=RawBSONDocument)
_RAW_ARRAY_BSON_OPTIONS: CodecOptions = DEFAULT.with_options(document_class=_RawArrayBSONDocument)
"""默认 :class:`~bson.codec_options.CodecOptions` 为
:class:`RawBSONDocument`.
"""
