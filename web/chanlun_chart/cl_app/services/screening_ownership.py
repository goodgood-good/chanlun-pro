"""发布已保存的结果前，拒绝归属不明确的操作。

这是在进行源证明验证之后的一致性检查。该过程从不选择中心点，也不改变冻结点。几何形状和因果关系中的最近中心点应由源证书验证器来确定。
"""
from collections import defaultdict


REASON = 'SOURCE_CENTER_OWNERSHIP_CONFLICT'
REASON_LABELS = {
    REASON: '同一买卖动作对应多个中枢来源，归属未唯一核验，该动作暂不发布',
}


class SourceOwnershipConflict(ValueError):
    reason = REASON

    def __init__(self, conflicts):
        self.conflicts = conflicts
        super().__init__(REASON)


def require_unique_actions(points, source_valid):
    """所有有效的正式目录点必须对每个动作同意一个来源。

    检查完整的冻结目录，而不仅仅是已保存的选定子集：
    选择两个相互矛盾的来源中的任何一个，并不能解决这个冲突。
    不同点类保持独立（例如一个重合的2/3买入点）。
    """
    groups = defaultdict(list)
    for point in points.values():
        if (source_valid.get(point.get('point_id')) is not True
                or point.get('status') != 'confirmed'
                or point.get('evidence_scope') != 'native_center_signal'):
            continue
        fields = ('point_type', 'structural_level', 'source_kind', 'price_basis_revision',
                  'anchor_unit_id', 'anchor_at', 'anchor_tick')
        key = tuple(point.get(field) for field in fields)
        if any(value is None for value in key):
            # 现有源码证明验证缺失/格式错误的字段。
            continue
        groups[key].append(point)
    conflicts = []
    for key, values in groups.items():
        if len(values) < 2:
            continue
        conflicts.append({
            'action': dict(zip(fields, key)),
            'sources': [{field: point.get(field) for field in (
                'point_id', 'center_id', 'invalidation_tick', 'confirmed_at', 'available_at',
            )} for point in values],
        })
    if conflicts:
        raise SourceOwnershipConflict(conflicts)
