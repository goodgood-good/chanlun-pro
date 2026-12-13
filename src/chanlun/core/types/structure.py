"""线段成员、中枢与背驰模型，共用结构标识和价格口径。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import datetime
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from operator import attrgetter
from typing import Any, Literal


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    return value


def _stable_structure_id_uncached(namespace: str, parts: tuple[Any, ...]) -> str:
    payload = json.dumps(
        [namespace, *(_json_value(part) for part in parts)],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@lru_cache(maxsize=32_768)
def _stable_structure_id_cached(namespace: str, parts: tuple[Any, ...]) -> str:
    return _stable_structure_id_uncached(namespace, parts)


def stable_structure_id(namespace: str, *parts: Any) -> str:
    """返回与进程无关的结构事实 SHA-256 身份。

    中枢计算会多次构造完全相同的单元、事件和中枢身份。对可哈希参数使用有界
    LRU，只消除重复 JSON 编码与 SHA-256，不改变规范载荷；包含列表或映射的罕见
    调用自动走原路径。
    """

    if not namespace:
        raise ValueError("namespace is required")
    normalized_parts = tuple(parts)
    try:
        hash(normalized_parts)
    except TypeError:
        return _stable_structure_id_uncached(namespace, normalized_parts)
    return _stable_structure_id_cached(namespace, normalized_parts)


def build_center_id(
    *,
    price_basis_revision: str,
    structural_level: int,
    source_kind: str,
    entry_unit_id: str | None,
    initial_unit_ids: tuple[str, ...],
    establishment_leave_unit_id: str | None,
    zd_tick: int,
    zg_tick: int,
    formation_rule: str | None = None,
) -> str:
    """返回正式中枢种子的不可变身份。"""

    normalized_source_kind = getattr(source_kind, "value", source_kind)
    if normalized_source_kind not in {"segment", "stroke_observation"} or formation_rule not in {None, "five_role", "three_core"}:
        raise ValueError("unknown center formation rule")
    if formation_rule == "three_core":
        if entry_unit_id is not None or establishment_leave_unit_id is not None:
            raise ValueError("three-core identity cannot borrow entry/leave roles")
    elif not entry_unit_id or not establishment_leave_unit_id:
        raise ValueError("five-role physical identity requires entry and establishment leave")
    if len(initial_unit_ids) != 3 or any(
        not isinstance(unit_id, str) or not unit_id
        for unit_id in initial_unit_ids
    ):
        raise ValueError("center identity requires exactly three core unit ids")

    return stable_structure_id(
        "chanlun-center",
        price_basis_revision,
        structural_level,
        normalized_source_kind,
        entry_unit_id,
        tuple(initial_unit_ids),
        establishment_leave_unit_id,
        zd_tick,
        zg_tick,
    )


def preview_key(kind, center_id, basis, unit, related_ids, parent):
    return stable_structure_id('native-point-lifecycle-v1', basis, kind, center_id,
        int(unit.market_start.timestamp()), tuple(key for key in related_ids if key != unit.unit_id), parent)


SEGMENT_CORE_PRICE_BASIS = 'segment-endpoints-v1'


def member_core_interval(unit, *, source_kind=None) -> tuple[int, int]:
    """线段以两个端点取核心区间，笔观察以完整价格范围取值。"""
    value = unit.__getitem__ if isinstance(unit, Mapping) else lambda k: getattr(unit, k)
    if (source_kind if source_kind is not None else value('source_kind')) == 'segment':
        return min(value('start_tick'), value('end_tick')), max(value('start_tick'), value('end_tick'))
    return value('low_tick'), value('high_tick')

def center_core_interval(units, *, source_kind=None) -> tuple[int, int]:
    """计算三个核心成员价格区间的交集，返回下沿与上沿。"""
    values = tuple(units)
    if len(values) != 3:
        raise ValueError("center core must contain exactly three units")
    def actual(u, name):
        return u[name] if isinstance(u, Mapping) else getattr(u, name)
    if any(actual(u, 'low_tick') > actual(u, 'high_tick') for u in values):
        raise ValueError('member price interval is inverted')
    ranges = tuple(member_core_interval(u, source_kind=source_kind) for u in values)
    return max(low for low, _ in ranges), min(high for _, high in ranges)


def return_outside_core(
    *, direction: str, low_tick: int, high_tick: int, zd_tick: int, zg_tick: int,
) -> bool:
    """回试的完整价格区间必须严格位于中枢外，触及边界仍属于中枢震荡。"""
    if direction == "up":
        return low_tick > zg_tick
    if direction == "down":
        return high_tick < zd_tick
    raise ValueError("unknown departure direction")


Direction = Literal["up", "down"]


@lru_cache(maxsize=64)
def _state_reader(model_type):
    # 只缓存字段访问顺序，每次序列化仍读取当前字段值。
    names = tuple(field.name for field in fields(model_type))
    if len(names) < 2:
        return lambda value: tuple(getattr(value, name) for name in names)
    return attrgetter(*names)

def frozen_dataclass_state(value):
    return list(_state_reader(type(value))(value))


def is_return_from_geometry(
    *, direction: Direction, departure_direction: Direction
) -> bool:
    if departure_direction not in ("up", "down"):
        raise ValueError("departure direction must be up or down")
    return direction != departure_direction


class SourceKind(str, Enum):
    SEGMENT = "segment"
    STROKE_OBSERVATION = "stroke_observation"


class CenterState(str, Enum):
    ONGOING = "ongoing"
    COMPLETED = "completed"
    SUPERSEDED = "superseded"
    DIVERGENCE_CLOSED = "divergence_closed"


@dataclass(frozen=True, slots=True)
class ConstituentUnit:
    __getstate__ = frozen_dataclass_state
    unit_id: str
    structural_level: int
    source_kind: SourceKind
    price_basis_revision: str
    direction: Direction
    start_tick: int
    end_tick: int
    low_tick: int
    high_tick: int
    market_start: datetime
    market_end: datetime
    confirmed_at: datetime | None
    available_at: datetime
    locked: bool
    child_ids: tuple[str, ...]
    forming: bool = False
    formed_at: datetime | None = None
    low_market_time: datetime | None = None
    high_market_time: datetime | None = None

    def __post_init__(self) -> None:
        if not self.unit_id:
            raise ValueError("unit_id is required")
        if type(self.structural_level) is not int or self.structural_level < 0:
            raise ValueError("structural_level must be >= 0")
        object.__setattr__(self, "source_kind", SourceKind(self.source_kind))
        if not self.price_basis_revision or not self.price_basis_revision.strip():
            raise ValueError("price_basis_revision is required")
        if self.direction not in ("up", "down"):
            raise ValueError("direction must be up or down")
        ticks = (self.start_tick, self.end_tick, self.low_tick, self.high_tick)
        if any((type(tick) is not int for tick in ticks)):
            raise TypeError("ticks must be integers")
        if self.direction == "up" and self.end_tick < self.start_tick:
            raise ValueError("up unit must not end below start")
        if self.direction == "down" and self.end_tick > self.start_tick:
            raise ValueError("down unit must not end above start")
        if self.low_tick > self.high_tick:
            raise ValueError("low_tick must be <= high_tick")
        if not self.low_tick <= self.start_tick <= self.high_tick:
            raise ValueError("start_tick must be inside the unit range")
        if not self.low_tick <= self.end_tick <= self.high_tick:
            raise ValueError("end_tick must be inside the unit range")
        if self.market_end < self.market_start:
            raise ValueError("market_end must not precede market_start")
        for field in ("low_market_time", "high_market_time"):
            moment = getattr(self, field)
            if moment is not None and (
                not self.market_start <= moment <= self.market_end
            ):
                raise ValueError("unit extreme time must belong to its market interval")
        if type(self.locked) is not bool:
            raise TypeError("locked must be a bool")
        if type(self.forming) is not bool:
            raise TypeError("forming must be a bool")
        if self.locked and self.forming:
            raise ValueError("a locked unit cannot still be forming")
        if self.locked != (self.confirmed_at is not None):
            raise ValueError("locked and confirmed_at must agree")
        if self.confirmed_at is not None and self.confirmed_at < self.market_end:
            raise ValueError("confirmed_at must not precede market_end")
        if self.available_at < self.market_end:
            raise ValueError("available_at must not precede market_end")
        if self.confirmed_at is not None and self.available_at < self.confirmed_at:
            raise ValueError("available_at must not precede confirmed_at")
        formed_at = self.formed_at
        if self.forming:
            if formed_at is not None:
                raise ValueError("a forming unit cannot carry formed_at")
        elif formed_at is not None:
            if formed_at < self.market_end:
                raise ValueError("formed_at must not precede market_end")
            if self.available_at < formed_at:
                raise ValueError("available_at must not precede formed_at")
            if self.confirmed_at is not None and self.confirmed_at < formed_at:
                raise ValueError("confirmed_at must not precede formed_at")
        child_ids = tuple(self.child_ids)
        if any(
            (not isinstance(child_id, str) or not child_id for child_id in child_ids)
        ):
            raise ValueError("child_ids must contain non-empty strings")
        object.__setattr__(self, "child_ids", child_ids)

    def extreme_market_time(self, side: str) -> datetime | None:
        if side not in ("low", "high"):
            raise ValueError("extreme side must be low or high")
        moment = getattr(self, side + "_market_time")
        tick = getattr(self, side + "_tick")
        return (
            moment
            if moment is not None
            else self.market_end
            if tick == self.end_tick
            else self.market_start
            if tick == self.start_tick
            else None
        )

    def price_anchor_time(self, side: str) -> datetime:
        """买卖点必须使用其价格极值的发生时间，不能借用结构结束时间。"""
        if side not in ("buy", "sell"):
            raise ValueError("point side must be buy or sell")
        moment = self.extreme_market_time("low" if side == "buy" else "high")
        if moment is None:
            raise ValueError("point price extreme requires source time evidence")
        return moment

    def is_return_from(self, departure_direction: Direction) -> bool:
        return is_return_from_geometry(
            direction=self.direction, departure_direction=departure_direction
        )


def center_envelope_units(initial_units, body_units, failed_departure_units=(), excursion_units=(), *, formation_rule=None) -> tuple[ConstituentUnit, ...]:
    """按中枢来源选择计算震荡范围的成员。五段中枢使用全部相关成员，历史三段规则按形成方向取值。"""
    # 失败离开和返回的极值计入震荡范围，核心区间 ZD、ZG 保持不变。
    values = (*tuple(body_units), *tuple(failed_departure_units), *tuple(excursion_units))
    if formation_rule == "three_core":
        direction = tuple(initial_units)[0].direction
        return tuple(item for item in values if item.direction == direction)
    return values


def center_overlap_interpretation(
    zd_tick: int | None,
    zg_tick: int | None,
) -> tuple[str, tuple[str, ...]]:
    """暴露运行时重叠选择和未解决的单价源问题。"""
    differences = ("C46-01",) if zd_tick is not None and zd_tick == zg_tick else ()
    return "physical_closed_interval_contact", differences


@dataclass(frozen=True, slots=True)
class TrendCenter:
    __getstate__ = frozen_dataclass_state
    center_id: str
    structural_level: int
    source_kind: SourceKind
    price_basis_revision: str
    state: CenterState
    entry_unit: ConstituentUnit | None
    establishment_leave_unit: ConstituentUnit | None
    initial_units: tuple[ConstituentUnit, ...]
    body_units: tuple[ConstituentUnit, ...]
    extension_units: tuple[ConstituentUnit, ...]
    zd_tick: int
    zg_tick: int
    dd_tick: int
    gg_tick: int
    body_start_market_time: datetime
    established_market_time: datetime
    established_at: datetime
    last_touch_market_time: datetime
    pending_leave_unit: ConstituentUnit | None
    completion_leave_unit: ConstituentUnit | None
    completion_return_unit: ConstituentUnit | None
    completed_at: datetime | None
    available_at: datetime
    body_revision: int
    failed_departure_units: tuple[ConstituentUnit, ...] = ()
    boundary_divergence_id: str | None = None
    boundary_anchor_unit_id: str | None = None
    superseded_by_center_id: str | None = None
    superseded_at: datetime | None = None
    supersession_bridge_units: tuple[ConstituentUnit, ...] = ()
    formation_rule: Literal["five_role", "three_core"] | None = None
    boundary_contact: Literal["oscillation", "third_class"] = "oscillation"
    # 一个“线段”可以触及内部的核心，但最终却停留在外部。下一个“线段”则可能仍然停留在外部，而无法成为一个独立的“三类”元素。
    excursion_units: tuple[ConstituentUnit, ...] = ()
    view_id: str | None = None
    view_available_at: datetime | None = None

    def _validate_body_members(self):
        if not self.center_id:
            raise ValueError("center_id is required")
        if type(self.structural_level) is not int or self.structural_level < 0:
            raise ValueError("structural_level must be >= 0")
        if not self.price_basis_revision or not self.price_basis_revision.strip():
            raise ValueError("price_basis_revision is required")
        if len(self.initial_units) != 3:
            raise ValueError(
                "initial_units must contain the source-specific center body"
            )
        if self.body_units != self.initial_units + self.extension_units:
            raise ValueError("body units must equal initial plus extension units")
        if any(
            (
                item.structural_level != self.structural_level
                or item.source_kind is not self.source_kind
                for item in self.body_units
            )
        ):
            raise ValueError("center body level/source mismatch")
        if any(
            (
                item.price_basis_revision != self.price_basis_revision
                for item in self.body_units
            )
        ):
            raise ValueError("center body price basis mismatch")
        if any((not item.locked for item in self.body_units)):
            raise ValueError("formal center body units must be locked")
        if self.entry_unit is not None:
            if (
                self.entry_unit.structural_level != self.structural_level
                or self.entry_unit.source_kind is not self.source_kind
            ):
                raise ValueError("center entry level/source mismatch")
            if self.entry_unit.price_basis_revision != self.price_basis_revision:
                raise ValueError("center entry price basis mismatch")
            if not self.entry_unit.locked:
                raise ValueError("formal center entry unit must be locked")
            if self.entry_unit in self.body_units:
                raise ValueError("external entry must not enter center body")

    def _ordered_transitions(self, transition_units):
        transition_ids = tuple((item.unit_id for item in transition_units))
        if len(transition_ids) != len(set(transition_ids)):
            raise ValueError("center transition ownership must be unique")
        if self.entry_unit is not None and self.entry_unit.unit_id in set(
            transition_ids
        ):
            raise ValueError("center entry must stay outside transition ownership")
        ordered_transitions = tuple(
            sorted(
                transition_units,
                key=lambda item: (item.market_start, item.market_end, item.unit_id),
            )
        )
        if not ordered_transitions or ordered_transitions[0] != self.body_units[0]:
            raise ValueError(
                "center transition history must start at its first body unit"
            )
        body_ids = {item.unit_id for item in self.body_units}
        failed_ids = {item.unit_id for item in self.failed_departure_units}
        bridge_ids = {item.unit_id for item in self.supersession_bridge_units}
        if (
            tuple((item for item in ordered_transitions if item.unit_id in body_ids))
            != self.body_units
        ):
            raise ValueError("center body order conflicts with physical transitions")
        if (
            tuple((item for item in ordered_transitions if item.unit_id in failed_ids))
            != self.failed_departure_units
        ):
            raise ValueError(
                "failed departure order conflicts with physical transitions"
            )
        if (
            tuple((item for item in ordered_transitions if item.unit_id in bridge_ids))
            != self.supersession_bridge_units
        ):
            raise ValueError(
                "supersession bridge order conflicts with physical transitions"
            )
        physical_chain = (
            *((self.entry_unit,) if self.entry_unit is not None else ()),
            *ordered_transitions,
        )
        for previous, current in zip(physical_chain, physical_chain[1:]):
            pair_label = (
                "center body"
                if previous.unit_id in body_ids and current.unit_id in body_ids
                else "center transition"
            )
            if previous.direction == current.direction:
                raise ValueError(f"{pair_label} directions must alternate")
            if previous.end_tick != current.start_tick:
                raise ValueError(f"{pair_label} prices must connect")
            if current.market_start < previous.market_end:
                raise ValueError(f"{pair_label} intervals must not overlap")
            if current.market_start > previous.market_end:
                raise ValueError(f"{pair_label} market endpoints must connect")
        transition_offset = {
            item.unit_id: offset for (offset, item) in enumerate(ordered_transitions)
        }
        return ordered_transitions, transition_offset

    def _validate_seed_identity(self):
        expected_center_id = build_center_id(
            price_basis_revision=self.price_basis_revision,
            structural_level=self.structural_level,
            source_kind=self.source_kind.value,
            entry_unit_id=None if self.entry_unit is None else self.entry_unit.unit_id,
            initial_unit_ids=tuple((item.unit_id for item in self.initial_units)),
            establishment_leave_unit_id=None
            if self.establishment_leave_unit is None
            else self.establishment_leave_unit.unit_id,
            zd_tick=self.zd_tick,
            zg_tick=self.zg_tick,
            formation_rule=self.formation_rule,
        )
        if self.center_id != expected_center_id:
            raise ValueError("center_id must match the immutable center seed")

    def _validate_three_core(self) -> None:
        object.__setattr__(self, 'source_kind', SourceKind(self.source_kind))
        object.__setattr__(self, 'state', CenterState(self.state))
        object.__setattr__(self, 'initial_units', tuple(self.initial_units))
        object.__setattr__(self, 'body_units', tuple(self.body_units))
        object.__setattr__(self, 'extension_units', tuple(self.extension_units))
        object.__setattr__(self, 'failed_departure_units', tuple(self.failed_departure_units))
        object.__setattr__(self, 'excursion_units', tuple(self.excursion_units))
        object.__setattr__(self, 'supersession_bridge_units', tuple(self.supersession_bridge_units))
        self._validate_body_members()
        if self.entry_unit is not None or self.establishment_leave_unit is not None:
            raise ValueError('three-core center cannot carry establishment entry or leave')
        expected_zd, expected_zg = center_core_interval(self.core_units)
        if (self.zd_tick, self.zg_tick) != (expected_zd, expected_zg):
            raise ValueError('center core must equal its three core-unit intersection')
        envelope_units = center_envelope_units(self.initial_units, self.body_units, self.failed_departure_units, self.excursion_units, formation_rule=self.formation_rule)
        expected_dd = min((item.low_tick for item in envelope_units))
        expected_gg = max((item.high_tick for item in envelope_units))
        if (self.dd_tick, self.gg_tick) != (expected_dd, expected_gg):
            raise ValueError('three-core center envelope must equal same-direction Z envelope')
        if self.zd_tick > self.zg_tick:
            raise ValueError('three-core center requires zd_tick <= zg_tick')
        if self.dd_tick > self.zd_tick or self.gg_tick < self.zg_tick:
            raise ValueError('envelope must contain the core')
        if any((not self._touches_core(item) for item in self.body_units)):
            raise ValueError('each center body unit must overlap the frozen center core')
        if len({item.unit_id for item in self.body_units}) != len(self.body_units):
            raise ValueError('center body unit ids must be unique')
        if any((current.market_start < previous.market_end for (previous, current) in zip(self.body_units, self.body_units[1:]))):
            raise ValueError('center body intervals must be time ordered')
        if self.body_start_market_time != self.body_units[0].market_start:
            raise ValueError('body start time must equal first body unit')
        maturity_unit = self.initial_units[-1]
        if self.established_market_time != maturity_unit.market_end:
            raise ValueError('established market time must equal final initial body unit end')
        if self.established_at != maturity_unit.confirmed_at:
            raise ValueError('established_at must equal final initial body unit confirmation')
        if self.established_at is None:
            raise ValueError('established center requires a confirmed maturity unit')
        if self.last_touch_market_time != self.body_units[-1].market_end:
            raise ValueError('last touch time must equal final body unit end')
        if self.available_at < self.established_at:
            raise ValueError('available_at must not precede established_at')
        center_evidence = (*self.body_units, *self.failed_departure_units, *self.excursion_units)
        if self.available_at < max((item.available_at for item in center_evidence)):
            raise ValueError('center availability must cover body evidence')
        if self.body_revision != len(self.extension_units):
            raise ValueError('body_revision must equal extension unit count')
        for terminal in (*self.failed_departure_units, *self.excursion_units, self.pending_leave_unit, self.completion_leave_unit, self.completion_return_unit):
            if terminal is not None and (terminal.structural_level != self.structural_level or terminal.source_kind is not self.source_kind):
                raise ValueError('center lifecycle unit level/source mismatch')
            if terminal is not None and terminal.price_basis_revision != self.price_basis_revision:
                raise ValueError('center lifecycle unit price basis mismatch')
        if any((not item.locked for item in self.failed_departure_units)):
            raise ValueError('failed departure history must be locked')
        if any((not self._touches_core(item) or not self._outside_in_direction(item) for item in self.failed_departure_units)):
            raise ValueError('failed departure history has invalid leave geometry')
        if set((item.unit_id for item in self.failed_departure_units)) & set((item.unit_id for item in self.body_units)):
            raise ValueError('failed departures must stay outside center body')
        if any(not item.locked or self._touches_core(item) for item in self.excursion_units):
            raise ValueError('outside excursion must be locked and disjoint from core')

        def validate_pending_leave() -> None:
            pending = self.pending_leave_unit
            if pending is None:
                return
            if self.available_at < pending.available_at:
                raise ValueError('center availability must cover pending leave evidence')
            if pending in self.body_units:
                raise ValueError('pending leave must stay outside center body')
            if not pending.locked:
                raise ValueError('pending leave must be locked')
            if not self._touches_core(pending):
                raise ValueError('pending leave must touch center core')
            if not self._outside_in_direction(pending):
                raise ValueError('pending leave endpoint must be outside center core')
            self._validate_external_leave(pending)

        def validate_completion() -> None:
            leave = self.completion_leave_unit
            ret = self.completion_return_unit
            if leave is None or ret is None or self.completed_at is None:
                raise ValueError('completed center requires leave, return and completed_at')
            if leave in self.body_units:
                raise ValueError('completion leave must stay outside center body')
            if ret in self.body_units:
                raise ValueError('completion return must not enter center body')
            if not leave.locked or not ret.locked:
                raise ValueError('completion evidence must be locked')
            if not self._touches_core(leave) or not self._outside_in_direction(leave):
                raise ValueError('completion leave geometry is invalid')
            self._validate_external_leave(leave)
            if leave.direction == ret.direction:
                raise ValueError('completion return must alternate with leave')
            if leave.end_tick != ret.start_tick:
                raise ValueError('completion return must connect to leave')
            if ret.market_start < leave.market_end:
                raise ValueError('completion return cannot overlap leave')
            if ret.market_start > leave.market_end:
                raise ValueError('completion return must share leave market endpoint')
            if leave.direction == 'up':
                valid_return = ret.direction == 'down' and ret.low_tick >= self.zg_tick
            else:
                valid_return = ret.direction == 'up' and ret.high_tick <= self.zd_tick
            if not valid_return:
                raise ValueError('completion return must stay outside center core')
            if self.completed_at != ret.confirmed_at:
                raise ValueError('completed_at must equal completion return confirmation')
            if self.available_at < max(self.completed_at, leave.available_at, ret.available_at):
                raise ValueError('center availability must cover completion evidence')
        has_supersession = self.superseded_by_center_id is not None or self.superseded_at is not None or bool(self.supersession_bridge_units)
        if self.state is not CenterState.SUPERSEDED and has_supersession:
            raise ValueError('only a superseded center may carry successor evidence')
        if self.state is CenterState.ONGOING:
            if self.completion_leave_unit is not None or self.completion_return_unit is not None or self.completed_at is not None:
                raise ValueError('ongoing center cannot retain completion evidence')
            validate_pending_leave()
            if self.boundary_divergence_id is not None or self.boundary_anchor_unit_id is not None:
                raise ValueError('ongoing center cannot carry boundary evidence')
        elif self.state is CenterState.COMPLETED:
            if self.pending_leave_unit is not None:
                raise ValueError('completed center cannot retain pending leave')
            if self.boundary_divergence_id is not None or self.boundary_anchor_unit_id is not None:
                raise ValueError('completed center cannot carry boundary evidence')
            validate_completion()
        elif self.state is CenterState.SUPERSEDED:
            if self.pending_leave_unit is not None or self.completion_leave_unit is not None or self.completion_return_unit is not None or (self.completed_at is not None):
                raise ValueError('superseded center cannot fabricate third-class completion')
            if self.boundary_divergence_id is not None or self.boundary_anchor_unit_id is not None:
                raise ValueError('superseded center cannot carry boundary evidence')
            if not self.superseded_by_center_id or self.superseded_by_center_id == self.center_id or self.superseded_at is None:
                raise ValueError('superseded center requires a distinct successor and close time')
            if self.superseded_at < self.established_at:
                raise ValueError('superseded_at cannot precede center establishment')
            if self.available_at < self.superseded_at:
                raise ValueError('superseded center availability must cover successor evidence')
            bridge = self.supersession_bridge_units
            if any((item.structural_level != self.structural_level or item.source_kind is not self.source_kind or item.price_basis_revision != self.price_basis_revision or (not item.locked) for item in bridge)):
                raise ValueError('supersession bridge context is incompatible')
            if {item.unit_id for item in bridge} & {item.unit_id for item in (*self.body_units, *self.failed_departure_units)}:
                raise ValueError('supersession bridge must stay outside body and failed history')
            if bridge and self.available_at < max((item.available_at for item in bridge)):
                raise ValueError('superseded center availability must cover bridge evidence')
        else:
            if not self.boundary_divergence_id or not self.boundary_anchor_unit_id:
                raise ValueError('divergence-closed center requires divergence and anchor ids')
            has_pending = self.pending_leave_unit is not None
            has_completion = self.completion_leave_unit is not None
            if has_pending == has_completion:
                raise ValueError('divergence closure requires either pending or completed leave proof')
            if has_pending:
                if self.completion_return_unit is not None or self.completed_at is not None:
                    raise ValueError('pending divergence closure cannot retain completion evidence')
                validate_pending_leave()
            else:
                validate_completion()
        transition_units = (*self.body_units, *self.failed_departure_units, *self.excursion_units, *self.supersession_bridge_units, *(() if self.pending_leave_unit is None else (self.pending_leave_unit,)), *(() if self.completion_leave_unit is None else (self.completion_leave_unit,)), *(() if self.completion_return_unit is None else (self.completion_return_unit,)))
        ordered_transitions, transition_offset = self._ordered_transitions(transition_units)
        for excursion in self.excursion_units:
            offset = transition_offset[excursion.unit_id]
            if offset == 0 or not self._touches_core(ordered_transitions[offset - 1]):
                raise ValueError('outside excursion requires a preceding core touch')
            if offset + 1 < len(ordered_transitions):
                following = ordered_transitions[offset + 1]
                if not self._touches_core(following) and following not in self.supersession_bridge_units:
                    raise ValueError('outside excursion requires a subsequent core touch or supersession')
        for failed in self.failed_departure_units:
            offset = transition_offset[failed.unit_id]
            if offset + 1 >= len(ordered_transitions):
                raise ValueError('failed departure requires its disproving return')
            ret = ordered_transitions[offset + 1]
            if not self._touches_core(ret):
                raise ValueError('failed departure return must re-enter center core')
        self._validate_seed_identity()

    def __post_init__(self) -> None:
        if (self.view_id is None) != (self.view_available_at is None):
            raise ValueError('center view identity and selection clock must occur together')
        if self.view_id is not None:
            if not isinstance(self.view_id, str) or not self.view_id.strip():
                raise ValueError('center view identity must be nonempty')
            if self.available_at < self.view_available_at:
                raise ValueError('center availability must cover its view selection')
        if self.formation_rule == "three_core":
            return self._validate_three_core()
        if self.excursion_units:
            raise ValueError('outside excursions require the native three-core policy')
        object.__setattr__(self, "source_kind", SourceKind(self.source_kind))
        object.__setattr__(self, "state", CenterState(self.state))
        rule = self.formation_rule
        if rule is None:
            rule = "five_role"
        if rule != "five_role":
            raise ValueError("unknown center formation rule")
        object.__setattr__(self, "formation_rule", rule)
        if self.boundary_contact not in ("oscillation", "third_class"):
            raise ValueError("unknown boundary contact interpretation")
        object.__setattr__(self, "initial_units", tuple(self.initial_units))
        object.__setattr__(self, "body_units", tuple(self.body_units))
        object.__setattr__(self, "extension_units", tuple(self.extension_units))
        object.__setattr__(
            self, "failed_departure_units", tuple(self.failed_departure_units)
        )
        object.__setattr__(
            self, "supersession_bridge_units", tuple(self.supersession_bridge_units)
        )
        self._validate_body_members()
        establishment_leave = self.establishment_leave_unit
        if self.entry_unit is None:
            raise ValueError("physical center requires an external entry unit")
        if establishment_leave is None:
            raise ValueError("physical center requires an external leave unit")
        if (
            establishment_leave.structural_level != self.structural_level
            or establishment_leave.source_kind is not self.source_kind
        ):
            raise ValueError("establishment leave level/source mismatch")
        if establishment_leave.price_basis_revision != self.price_basis_revision:
            raise ValueError("establishment leave price basis mismatch")
        if not establishment_leave.locked:
            raise ValueError("formal establishment leave must be locked")
        if establishment_leave in self.body_units:
            raise ValueError("establishment leave must stay outside center body")
        roles = (self.entry_unit, *self.initial_units, establishment_leave)
        if max(item.low_tick for item in roles) > min(item.high_tick for item in roles):
            raise ValueError("five physical establishment roles must share a price interval")
        expected_zd, expected_zg = center_core_interval(self.core_units)
        if (self.zd_tick, self.zg_tick) != (expected_zd, expected_zg):
            raise ValueError("center core must equal its three core-unit intersection")
        envelope_units = center_envelope_units(self.initial_units, self.body_units, self.failed_departure_units)
        expected_dd = min((item.low_tick for item in envelope_units))
        expected_gg = max((item.high_tick for item in envelope_units))
        if (self.dd_tick, self.gg_tick) != (expected_dd, expected_gg):
            raise ValueError("center envelope must equal body envelope")
        if self.zd_tick > self.zg_tick:
            raise ValueError("line center requires zd_tick <= zg_tick")
        if self.dd_tick > self.zd_tick or self.gg_tick < self.zg_tick:
            raise ValueError("envelope must contain the core")
        if any((not self._touches_core(item) for item in self.body_units)):
            raise ValueError(
                "each center body unit must overlap the frozen center core"
            )
        if self.entry_unit is None:
            raise ValueError("physical center entry is missing")
        if not self._touches_core(self.entry_unit):
            raise ValueError("entry unit must overlap center core")
        if establishment_leave is None:
            raise ValueError("physical center leave is missing")
        if not self._touches_core(establishment_leave):
            raise ValueError("establishment leave must overlap center core")
        if not self._outside_in_direction(establishment_leave):
            raise ValueError("establishment leave endpoint must be outside center core")
        establishment_ids = tuple(
            (
                item.unit_id
                for item in (self.entry_unit, *self.initial_units, establishment_leave)
            )
        )
        if len(establishment_ids) != 5 or len(set(establishment_ids)) != 5:
            raise ValueError("physical center requires five unique establishment roles")
        if self.entry_unit.direction != establishment_leave.direction:
            raise ValueError("physical establishment entry and leave must share direction")
        # 所谓的“不可改变的建立窗口”实际上指的是连续五个角色周期。虽然后续的“离开”生命周期可能会指向另一个方向，但即便整个历史记录能够相互关联，
        # 也无法替代第五个角色的角色任务。
        for previous, current in zip(roles, roles[1:]):
            if previous.direction == current.direction:
                raise ValueError("physical establishment roles must alternate direction")
            if previous.end_tick != current.start_tick:
                raise ValueError("physical establishment role prices must connect")
            if previous.market_end != current.market_start:
                raise ValueError("physical establishment role market endpoints must connect")
        if len({item.unit_id for item in self.body_units}) != len(self.body_units):
            raise ValueError("center body unit ids must be unique")
        if any(
            (
                current.market_start < previous.market_end
                for (previous, current) in zip(self.body_units, self.body_units[1:])
            )
        ):
            raise ValueError("center body intervals must be time ordered")
        first = self.body_units[0]
        if self.entry_unit is not None:
            if self.entry_unit.end_tick != first.start_tick:
                raise ValueError("center entry must connect to first core unit")
            if first.market_start < self.entry_unit.market_end:
                raise ValueError("center body cannot overlap external entry")
            if first.market_start > self.entry_unit.market_end:
                raise ValueError("center entry and body market endpoints must connect")
        if self.body_start_market_time != self.body_units[0].market_start:
            raise ValueError("body start time must equal first body unit")
        maturity_unit = self.establishment_leave_unit
        if maturity_unit is None:
            raise ValueError("physical center maturity evidence is missing")
        if self.established_market_time != maturity_unit.market_end:
            raise ValueError(
                "established market time must equal final initial body unit end"
            )
        if self.established_at != maturity_unit.confirmed_at:
            raise ValueError(
                "established_at must equal final initial body unit confirmation"
            )
        if self.established_at is None:
            raise ValueError("established center requires a confirmed maturity unit")
        if self.last_touch_market_time != self.body_units[-1].market_end:
            raise ValueError("last touch time must equal final body unit end")
        if self.available_at < self.established_at:
            raise ValueError("available_at must not precede established_at")
        center_evidence = (
            (() if self.entry_unit is None else (self.entry_unit,))
            + self.body_units
            + self.failed_departure_units
            + (
                ()
                if self.establishment_leave_unit is None
                else (self.establishment_leave_unit,)
            )
        )
        if self.available_at < max((item.available_at for item in center_evidence)):
            raise ValueError("center availability must cover body evidence")
        if self.body_revision != len(self.extension_units):
            raise ValueError("body_revision must equal extension unit count")
        for terminal in (
            self.establishment_leave_unit,
            *self.failed_departure_units,
            self.pending_leave_unit,
            self.completion_leave_unit,
            self.completion_return_unit,
        ):
            if terminal is not None and (
                terminal.structural_level != self.structural_level
                or terminal.source_kind is not self.source_kind
            ):
                raise ValueError("center lifecycle unit level/source mismatch")
            if (
                terminal is not None
                and terminal.price_basis_revision != self.price_basis_revision
            ):
                raise ValueError("center lifecycle unit price basis mismatch")
        if any((not item.locked for item in self.failed_departure_units)):
            raise ValueError("failed departure history must be locked")
        if any(
            (
                not self._touches_core(item) or not self._outside_in_direction(item)
                for item in self.failed_departure_units
            )
        ):
            raise ValueError("failed departure history has invalid leave geometry")
        if set((item.unit_id for item in self.failed_departure_units)) & set(
            (item.unit_id for item in self.body_units)
        ):
            raise ValueError("failed departures must stay outside center body")
        if self.entry_unit is not None and self.entry_unit.unit_id in {
            item.unit_id for item in self.failed_departure_units
        }:
            raise ValueError("center entry cannot be failed departure history")

        def validate_pending_leave() -> None:
            pending = self.pending_leave_unit
            if pending is None:
                return
            if self.available_at < pending.available_at:
                raise ValueError(
                    "center availability must cover pending leave evidence"
                )
            if pending in self.body_units and (not self._is_seed_exit(pending)):
                raise ValueError("pending leave must stay outside center body")
            if not pending.locked:
                raise ValueError("pending leave must be locked")
            if not self._touches_core(pending):
                raise ValueError("pending leave must touch center core")
            if not self._outside_in_direction(pending):
                raise ValueError("pending leave endpoint must be outside center core")
            self._validate_external_leave(pending)

        def validate_completion() -> None:
            leave = self.completion_leave_unit
            ret = self.completion_return_unit
            if leave is None or ret is None or self.completed_at is None:
                raise ValueError(
                    "completed center requires leave, return and completed_at"
                )
            if leave in self.body_units and (not self._is_seed_exit(leave)):
                raise ValueError("completion leave must stay outside center body")
            if ret in self.body_units:
                raise ValueError("completion return must not enter center body")
            if not leave.locked or not ret.locked:
                raise ValueError("completion evidence must be locked")
            if not self._touches_core(leave) or not self._outside_in_direction(leave):
                raise ValueError("completion leave geometry is invalid")
            self._validate_external_leave(leave)
            if leave.direction == ret.direction:
                raise ValueError("completion return must alternate with leave")
            if leave.end_tick != ret.start_tick:
                raise ValueError("completion return must connect to leave")
            if ret.market_start < leave.market_end:
                raise ValueError("completion return cannot overlap leave")
            if ret.market_start > leave.market_end:
                raise ValueError("completion return must share leave market endpoint")
            departure_direction = self.departure_direction(leave)
            valid_return = ret.is_return_from(
                departure_direction
            ) and return_outside_core(
                direction=departure_direction,
                low_tick=ret.low_tick,
                high_tick=ret.high_tick,
                zd_tick=self.zd_tick,
                zg_tick=self.zg_tick,
            )
            if not valid_return:
                raise ValueError("completion return must stay outside center core")
            if self.completed_at != ret.confirmed_at:
                raise ValueError(
                    "completed_at must equal completion return confirmation"
                )
            if self.available_at < max(
                self.completed_at, leave.available_at, ret.available_at
            ):
                raise ValueError("center availability must cover completion evidence")

        has_supersession = (
            self.superseded_by_center_id is not None
            or self.superseded_at is not None
            or bool(self.supersession_bridge_units)
        )
        if self.state not in (CenterState.SUPERSEDED,) and has_supersession:
            raise ValueError("only a superseded center may carry successor evidence")
        if self.state is CenterState.ONGOING:
            if (
                self.completion_leave_unit is not None
                or self.completion_return_unit is not None
                or self.completed_at is not None
            ):
                raise ValueError("ongoing center cannot retain completion evidence")
            validate_pending_leave()
        elif self.state is CenterState.COMPLETED:
            if self.pending_leave_unit is not None:
                raise ValueError("completed center cannot retain pending leave")
            validate_completion()
        elif self.state in (CenterState.SUPERSEDED,):
            if (
                self.pending_leave_unit is not None
                or self.completion_leave_unit is not None
                or self.completion_return_unit is not None
                or (self.completed_at is not None)
            ):
                raise ValueError(
                    "superseded center cannot fabricate third-class completion"
                )
            if (
                not self.superseded_by_center_id
                or self.superseded_by_center_id == self.center_id
                or self.superseded_at is None
            ):
                raise ValueError(
                    "superseded center requires a distinct successor and close time"
                )
            if self.superseded_at < self.established_at:
                raise ValueError("superseded_at cannot precede center establishment")
            if self.available_at < self.superseded_at:
                raise ValueError(
                    "superseded center availability must cover successor evidence"
                )
            bridge = self.supersession_bridge_units
            if any(
                (
                    item.structural_level != self.structural_level
                    or item.source_kind is not self.source_kind
                    or item.price_basis_revision != self.price_basis_revision
                    or (not item.locked)
                    for item in bridge
                )
            ):
                raise ValueError("supersession bridge context is incompatible")
            if {item.unit_id for item in bridge} & {
                item.unit_id
                for item in (*self.body_units, *self.failed_departure_units)
            }:
                raise ValueError(
                    "supersession bridge must stay outside body and failed history"
                )
            if bridge and self.available_at < max(
                (item.available_at for item in bridge)
            ):
                raise ValueError(
                    "superseded center availability must cover bridge evidence"
                )
        else:
            if not self.boundary_divergence_id or not self.boundary_anchor_unit_id:
                raise ValueError(
                    "divergence-closed center requires divergence and anchor ids"
                )
            has_pending = self.pending_leave_unit is not None
            has_completion = self.completion_leave_unit is not None
            if has_pending == has_completion:
                raise ValueError(
                    "divergence closure requires either pending or completed leave proof"
                )
            if has_pending:
                if (
                    self.completion_return_unit is not None
                    or self.completed_at is not None
                ):
                    raise ValueError(
                        "pending divergence closure cannot retain completion evidence"
                    )
                validate_pending_leave()
            else:
                validate_completion()

        if establishment_leave is not None:
            lifecycle_owners = (
                *self.failed_departure_units,
                *self.supersession_bridge_units,
                *(
                    ()
                    if self.pending_leave_unit is None
                    else (self.pending_leave_unit,)
                ),
                *(
                    ()
                    if self.completion_leave_unit is None
                    else (self.completion_leave_unit,)
                ),
            )
            establishment_owners = tuple(
                (
                    item
                    for item in lifecycle_owners
                    if item.unit_id == establishment_leave.unit_id
                )
            )
            if establishment_owners != (establishment_leave,):
                raise ValueError(
                    "physical establishment leave must belong to exactly one lifecycle role"
                )
        transition_units = (
            *self.body_units,
            *self.failed_departure_units,
            *self.supersession_bridge_units,
            *(
                ()
                if self.pending_leave_unit is None
                or self._is_seed_exit(self.pending_leave_unit)
                else (self.pending_leave_unit,)
            ),
            *(
                ()
                if self.completion_leave_unit is None
                or self._is_seed_exit(self.completion_leave_unit)
                else (self.completion_leave_unit,)
            ),
            *(
                ()
                if self.completion_return_unit is None
                else (self.completion_return_unit,)
            ),
        )
        ordered_transitions, transition_offset = self._ordered_transitions(transition_units)
        for failed in self.failed_departure_units:
            offset = transition_offset[failed.unit_id]
            if offset + 1 >= len(ordered_transitions):
                raise ValueError("failed departure requires its disproving return")
            ret = ordered_transitions[offset + 1]
            if not self._touches_core(ret):
                raise ValueError("failed departure return must re-enter center core")
        self._validate_seed_identity()

    def _touches_core(self, item: ConstituentUnit) -> bool:
        return max(item.low_tick, self.zd_tick) <= min(item.high_tick, self.zg_tick)

    def _outside_in_direction(self, item: ConstituentUnit) -> bool:
        return (
            item.end_tick > self.zg_tick
            if item.direction == "up"
            else item.end_tick < self.zd_tick
        )

    def departure_direction(self, item: ConstituentUnit) -> Direction:
        return item.direction

    def _validate_external_leave(self, leave: ConstituentUnit) -> None:
        if self._is_seed_exit(leave):
            return
        previous = max(
            (*self.body_units, *self.failed_departure_units, *self.excursion_units),
            key=lambda item: (item.market_start, item.market_end, item.unit_id),
        )
        if (
            leave.end_tick == previous.end_tick
            and leave.market_end == previous.market_end
        ):
            raise ValueError("external leave must be distinct from center body")
        if previous.end_tick != leave.start_tick:
            raise ValueError("external leave must connect to center body")
        if leave.market_start < previous.market_end:
            raise ValueError("external leave cannot overlap center body in time")
        if leave.market_start > previous.market_end:
            raise ValueError("external leave must share body market endpoint")

    def _is_seed_exit(self, unit: ConstituentUnit) -> bool:
        """判断离开段是否与中枢形成时的末段共用同一单元。"""
        return False

    def has_independent_third_class_leave(self, leave: ConstituentUnit | None) -> bool:
        """核对三类点的离开段是否独立于构成中枢的成员。"""
        return (
            leave is not None
            and leave.unit_id not in {unit.unit_id for unit in self.body_units}
            and (leave.market_start >= self.initial_units[-1].market_end)
        )

    @property
    def third_class_confirmed(self) -> bool:
        return self.physically_completed and self.has_independent_third_class_leave(
            self.completion_leave_unit
        )

    @property
    def core_units(self) -> tuple[ConstituentUnit, ConstituentUnit, ConstituentUnit]:
        return self.initial_units[:3]

    @property
    def core_body_start_market_time(self) -> datetime:
        return self.core_units[0].market_start

    @property
    def core_body_end_market_time(self) -> datetime:
        if self.completion_leave_unit is not None:
            if self._is_seed_exit(self.completion_leave_unit):
                return self.initial_units[-1].market_end
            return self.completion_leave_unit.market_start
        if self.pending_leave_unit is not None:
            if self._is_seed_exit(self.pending_leave_unit):
                return self.initial_units[-1].market_end
            return self.pending_leave_unit.market_start
        return self.body_units[-1].market_end

    @property
    def display_range_start_market_time(self) -> datetime:
        """返回可见中枢矩形的起点，仅包含中间三段核心。"""
        return self.core_body_start_market_time

    @property
    def display_range_end_market_time(self) -> datetime:
        """返回可见中枢本体的终点，不包含外部离开段。"""
        return self.core_body_end_market_time

    @property
    def establishment_units(self) -> tuple[ConstituentUnit, ...]:
        """返回用于建立该中枢的精确来源窗口。"""

        if self.formation_rule == "three_core":
            return self.initial_units
        if self.entry_unit is None or self.establishment_leave_unit is None:
            return ()
        return (self.entry_unit, *self.initial_units, self.establishment_leave_unit)

    @property
    def comparison_entry_unit(self) -> ConstituentUnit | None:
        """条目比较上下文；共享的种子摆动不会增加任何所有权。"""
        entry = self.entry_unit
        return entry

    @property
    def lifecycle_leave_unit(self) -> ConstituentUnit | None:
        """返回当前归属于该中枢的外部离开段。"""
        return self.completion_leave_unit or self.pending_leave_unit

    @property
    def structurally_closed(self) -> bool:
        """是否锁定后结构阻止进一步中枢延伸。

        几何上的离开/返回和一个不相交的后继中枢均在结构上关闭旧的中枢。三类信号还需通过``third_class_confirmed``检查独立的离场角色。
        """
        return self.state in (CenterState.COMPLETED, CenterState.SUPERSEDED)

    @property
    def structural_closed_at(self) -> datetime | None:
        if self.state is CenterState.COMPLETED:
            return self.completed_at
        if self.state in (CenterState.SUPERSEDED,):
            return self.superseded_at
        return None

    @property
    def lifecycle_role_count(self) -> int:
        """统计本体、已证伪离开历史和当前外部离开单元。

        完成回返用于确认三类点，故意不计入中枢本体。已证伪离开保留为外部
        历史；真正回到核心的回返单元才进入 ``extension_units``。
        """
        roles = (
            *((self.entry_unit,) if self.entry_unit is not None else ()),
            *self.body_units,
            *self.failed_departure_units,
            *self.excursion_units,
            *(
                ()
                if self.establishment_leave_unit is None
                else (self.establishment_leave_unit,)
            ),
            *(
                ()
                if self.lifecycle_leave_unit is None
                else (self.lifecycle_leave_unit,)
            ),
        )
        return len({item.unit_id for item in roles})

    @property
    def has_minimum_physical_roles(self) -> bool:
        """检查所选源特定的中枢形成种子。"""

        if self.formation_rule == "three_core":
            return True
        establishment_ids = tuple(item.unit_id for item in self.establishment_units)
        return len(establishment_ids) == 5 and len(set(establishment_ids)) == 5

    @property
    def completion_direction(self) -> Direction | None:
        if self.completion_leave_unit is None:
            return None
        return self.departure_direction(self.completion_leave_unit)

    @property
    def physically_completed(self) -> bool:
        """返回离开段及外部首次回返是否均已确认。"""
        return (
            self.completion_leave_unit is not None
            and self.completion_return_unit is not None
            and (self.completed_at is not None)
        )

    @property
    def completion_available_at(self) -> datetime | None:
        """返回确认离开和返回几何结构的第一个可用性。"""
        leave = self.completion_leave_unit
        ret = self.completion_return_unit
        if leave is None or ret is None or self.completed_at is None:
            return None
        evidence = (
            *(() if self.entry_unit is None else (self.entry_unit,)),
            *self.establishment_units,
            *self.body_units,
            *self.failed_departure_units,
            *self.excursion_units,
            leave,
            ret,
        )
        return max(self.completed_at, *(item.available_at for item in evidence),
                   *((self.view_available_at,) if self.view_available_at is not None else ()))

    @property
    def tradable(self) -> bool:
        return self.source_kind is not SourceKind.STROKE_OBSERVATION


class CenterRelation(str, Enum):
    """几何关系仅作参考；UPGRADE并非完整的父-中心证明。"""

    UP_TREND = "up_trend"
    DOWN_TREND = "down_trend"
    UPGRADE = "upgrade"
    RECOMPOSITION_PENDING = "recomposition_pending"


def classify_center_relation(
    previous: TrendCenter,
    current: TrendCenter,
) -> CenterRelation:
    """先比较同级中枢的核心区间，再用完整震荡范围区分分离、接触和重叠。"""
    if (
        previous.structural_level != current.structural_level
        or previous.source_kind is not current.source_kind
    ):
        raise ValueError("centers must have the same level and source")
    if previous.price_basis_revision != current.price_basis_revision:
        raise ValueError("centers must have the same price basis")
    if previous.center_id == current.center_id:
        raise ValueError("centers must have distinct identities")
    shares_completion_boundary = (
        previous.completion_return_unit is not None
        and current.entry_unit is not None
        and current.entry_unit.unit_id
        == previous.completion_return_unit.unit_id
    )
    if (
        current.body_start_market_time <= previous.body_start_market_time
        or (
            current.body_start_market_time < previous.last_touch_market_time
            and not shares_completion_boundary
        )
    ):
        raise ValueError("centers must be strictly time ordered")
    if not (
        current.zd_tick > previous.zg_tick
        or current.zg_tick < previous.zd_tick
    ):
        return CenterRelation.RECOMPOSITION_PENDING
    if current.dd_tick > previous.gg_tick:
        return CenterRelation.UP_TREND
    if current.gg_tick < previous.dd_tick:
        return CenterRelation.DOWN_TREND
    return CenterRelation.UPGRADE


@dataclass(frozen=True, slots=True)
class DivergenceEvidence:
    divergence_id: str
    structural_level: int
    source_kind: SourceKind
    price_basis_revision: str
    kind: Literal["trend", "consolidation"]
    direction: Direction
    compare_unit_id: str
    signal_unit_id: str
    anchor_at: datetime
    anchor_tick: int
    confirmed_at: datetime
    available_at: datetime
    price_extreme_confirmed: bool
    histogram_area_decayed: bool
    histogram_peak_decayed: bool
    dif_extreme_decayed: bool
    strength_source: Literal["macd", "macd_htf"]
    compare_leg_unit_ids: tuple[str, ...] = ()
    signal_leg_unit_ids: tuple[str, ...] = ()
    price_anchor_unit_id: str | None = None
    # 提供进入/离开比较的中枢。直接的本地两笔观察没有中枢，因此此字段未设置。
    comparison_center_id: str | None = None
    comparison_center_established_at: datetime | None = None
    comparison_center_known_at: datetime | None = None
    compare_histogram_area: float | None = None
    signal_histogram_area: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_kind", SourceKind(self.source_kind))
        compare_leg_ids = tuple(self.compare_leg_unit_ids) or (self.compare_unit_id,)
        signal_leg_ids = tuple(self.signal_leg_unit_ids) or (self.signal_unit_id,)
        object.__setattr__(self, "compare_leg_unit_ids", compare_leg_ids)
        object.__setattr__(self, "signal_leg_unit_ids", signal_leg_ids)
        object.__setattr__(self, "price_anchor_unit_id", self.price_anchor_unit_id or self.signal_unit_id)
        if self.price_anchor_unit_id not in signal_leg_ids:
            raise ValueError("divergence price anchor must belong to its signal leg")
        if not self.divergence_id:
            raise ValueError("divergence_id is required")
        if self.comparison_center_id is not None and not self.comparison_center_id.strip():
            raise ValueError("comparison center id must be nonempty when supplied")
        center_clocks = (
            self.comparison_center_established_at,
            self.comparison_center_known_at,
        )
        if (self.comparison_center_id is None) != (center_clocks == (None, None)):
            raise ValueError("comparison center identity and clocks must be supplied together")
        if self.comparison_center_id is not None:
            if any(
                not isinstance(value, datetime)
                or value.tzinfo is None
                or value.utcoffset() is None
                for value in center_clocks
            ):
                raise ValueError("comparison center clocks must be timezone-aware")
            if not (
                self.comparison_center_established_at
                <= self.comparison_center_known_at
                <= self.available_at
            ):
                raise ValueError("comparison center must be known before divergence")
        if type(self.structural_level) is not int or self.structural_level < 0:
            raise ValueError("structural_level must be non-negative")
        if not self.price_basis_revision or not self.price_basis_revision.strip():
            raise ValueError("price_basis_revision is required")
        if self.kind not in ("trend", "consolidation"):
            raise ValueError("divergence kind must be trend or consolidation")
        if self.direction not in ("up", "down"):
            raise ValueError("divergence direction must be up or down")
        if not self.compare_unit_id or not self.signal_unit_id:
            raise ValueError("divergence unit ids are required")
        if self.compare_unit_id == self.signal_unit_id:
            raise ValueError("divergence units must be distinct")
        if (
            len(compare_leg_ids) % 2 == 0 or len(signal_leg_ids) % 2 == 0
            or (self.kind == "consolidation" and
                (len(compare_leg_ids) not in (1, 3) or len(compare_leg_ids) != len(signal_leg_ids)))
            or (self.kind == "trend" and len(signal_leg_ids) == 1 and len(compare_leg_ids) != 1)
            or compare_leg_ids[-1] != self.compare_unit_id
            or signal_leg_ids[-1] != self.signal_unit_id
            or len(set(compare_leg_ids)) != len(compare_leg_ids)
            or len(set(signal_leg_ids)) != len(signal_leg_ids)
        ):
            raise ValueError(
                "divergence requires complete legs; only trend allows one-unit entry and three-unit departure"
            )
        if type(self.anchor_tick) is not int:
            raise TypeError("divergence anchor_tick must be an integer")
        for value in (self.anchor_at, self.confirmed_at, self.available_at):
            if (
                not isinstance(value, datetime)
                or value.tzinfo is None
                or value.utcoffset() is None
            ):
                raise ValueError("divergence timestamps must be timezone-aware")
        if not self.anchor_at <= self.confirmed_at <= self.available_at:
            raise ValueError(
                "divergence timestamps must satisfy anchor <= confirmed <= available"
            )
        flags = (
            self.price_extreme_confirmed,
            self.histogram_area_decayed,
            self.histogram_peak_decayed,
            self.dif_extreme_decayed,
        )
        if any(type(flag) is not bool for flag in flags):
            raise TypeError("divergence conditions must be booleans")
        if self.strength_source not in {"macd", "macd_htf"}:
            raise ValueError("unsupported divergence strength source")
        expected_id = stable_structure_id(
            "chanlun-strict-divergence",
            self.price_basis_revision,
            self.structural_level,
            self.source_kind.value,
            self.kind,
            self.direction,
            compare_leg_ids,
            signal_leg_ids,
        )
        if self.divergence_id != expected_id:
            raise ValueError("divergence_id does not match formal evidence")

    @property
    def is_divergent(self) -> bool:
        # 面积、方向柱峰值和 DIF 极值是相互独立的力度证据，任意一项衰减即可
        # 确认力度转弱；同时成立的指标数量只影响置信度，不改变正式布尔结论。
        return self.price_extreme_confirmed and self.strength_decay_count > 0

    @property
    def comparison_width(self) -> int:
        """先前比较腿中的源单元数量（b）。"""
        return len(self.compare_leg_unit_ids)

    @property
    def signal_width(self) -> int:
        """后续信号腿中的源单元数量（c）。"""
        return len(self.signal_leg_unit_ids)

    @property
    def strength_decay_count(self) -> int:
        return sum(
            (
                self.histogram_area_decayed,
                self.histogram_peak_decayed,
                self.dif_extreme_decayed,
            )
        )
