# 版权所有 © 2009 至今 MongoDB, Inc.
# 本文件按 Apache 许可证 2.0 版授权。使用和再分发须遵守该许可证。
# 除适用法律或书面约定另有要求，软件按现状提供，无明示或默示担保。
# 许可条件与限制见项目根目录的 LICENSE 和 THIRD_PARTY_NOTICES.txt。

"""异常由 BSON 包引发。"""


class BSONError(Exception):
    """BSON 异常的基类。"""


class InvalidBSON(BSONError):
    """当尝试从无效数据创建 BSON 对象时引发。"""


class InvalidStringData(BSONError):
    """在尝试编码包含非UTF8数据的字符串时引发。"""


class InvalidDocument(BSONError):
    """引发当尝试从无效文档创建 BSON 对象时。"""


class InvalidId(BSONError):
    """当尝试从无效数据创建 ObjectId 时引发。"""
