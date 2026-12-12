"""对未接通的笔链单独计算线段，供图表展示局部观察。"""

from copy import copy
from dataclasses import dataclass
from datetime import timezone

from chanlun.core.types.structure import stable_structure_id
from chanlun.core.types import BI, XD
from chanlun.core.xd_calculator import XdCalculator


@dataclass(frozen=True)
class ConditionalStrokeObservation:
    """只含待定线段和范围元数据；没有正式买卖点接口。"""

    scope_id: str
    component_index: int
    source_strokes: tuple[BI, ...]
    segments: tuple[XD, ...]


class StrokeComponentObservations:
    """复用未变化的范围；前情解决或盘中回滚时撤销旧范围的投影。"""

    def __init__(self):
        self._scopes = {}
        self.observations: tuple[ConditionalStrokeObservation, ...] = ()

    def calculate(self, components):
        scopes, observations = {}, []
        for component_index, source in enumerate(components):
            if component_index == 0 or not source:
                continue
            first = source[0]

            def canonical_time(value):
                return (
                    value.astimezone(timezone.utc)
                    if value is not None and value.utcoffset() is not None
                    else value
                )

            key = (
                canonical_time(first.start.k.date),
                first.start.val,
                first.type,
                canonical_time(first.selected_at),
            )
            previous = self._scopes.get(key)
            if (
                previous is not None
                and previous[0].component_index == component_index
                and len(source) == len(previous[0].source_strokes)
                and all(a is b for a, b in zip(source, previous[0].source_strokes))
            ):
                scopes[key] = previous
                observations.append(previous[0])
                continue
            # 只在私有投影内使用本范围的后继证据。归一化序号是必要的：
            # XdCalculator 的序号指向当前输入列表，不能沿用全图偏移。
            projected = []
            for index, bi in enumerate(source):
                local = copy(bi)
                local.index = index
                local.locked_at = bi.continuation_at
                local.forming = local.locked_at is None
                local.selection_pending = False
                projected.append(local)
            calculator = XdCalculator()
            local_segments = tuple(calculator.calculate(projected))
            scope_id = stable_structure_id("conditional-stroke-scope-v1", *key)
            visible = []
            for segment in local_segments:
                item = copy(segment)
                # 对外只给条件几何；局部确认时间不会冒充全图 locked_at。
                item.scope_confirmed_at = segment.locked_at
                item.locked_at = None
                item.done = False
                item.selection_pending = True
                item.component_index = component_index
                item.observation_scope_id = scope_id
                item.start_line = source[segment.start_line.index]
                item.end_line = source[segment.end_line.index]
                visible.append(item)
            observation = ConditionalStrokeObservation(
                scope_id, component_index, tuple(source), tuple(visible)
            )
            scopes[key] = (observation, tuple(projected), local_segments)
            observations.append(observation)
        self._scopes = scopes
        self.observations = tuple(observations)
        return self.observations
