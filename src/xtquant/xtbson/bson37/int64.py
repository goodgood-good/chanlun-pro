# 版权所有 © 2014-2015 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""A BSON 包装器用于长整型（Python3 中的 int）"""

from typing import Any


class Int64(int):
    """BSON int64 类型的表示。

    这是必要的，因为每个整数都是 :class:`int` 在 Python 3 中。小整数默认编码为 BSON int32，
    但 Int64 数字始终编码为 BSON int64。

    :Parameters:
      - `value`: 要表示的数值
    """

    __slots__ = ()

    _type_marker = 18

    def __getstate__(self) -> Any:
        return {}

    def __setstate__(self, state: Any) -> None:
        pass
