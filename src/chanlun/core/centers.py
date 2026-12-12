"""从已确认成员推进中枢，核验价格核心、离开及返回。"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from functools import wraps

from chanlun.core import STRUCTURE_ENGINE
from chanlun.core.types.structure import (
    CenterState, ConstituentUnit, SEGMENT_CORE_PRICE_BASIS, SourceKind, TrendCenter, build_center_id,
    center_core_interval, center_envelope_units, member_core_interval,
    return_outside_core, stable_structure_id,
)


_active_replay = ContextVar("strict_center_geometry_replay", default=None)
_MISSING = object()


class ReplayKey:
    """比较完整的不可变值，仅计算一次其哈希值。"""
    __slots__ = ("values", "value_hash")

    def __init__(self, values):
        self.values = values
        self.value_hash = hash(values)

    def __hash__(self):
        return self.value_hash

    def __eq__(self, other):
        if not isinstance(other, ReplayKey):
            return NotImplemented
        return self.values == other.values

    def __reduce__(self):
        # CL 前缀缓存可持久化。Python 每个进程对字符串/日期时间进行哈希处理，因此加载的键必须计算新的本地哈希。
        return type(self), (self.values,)


class GeometryReplayCache:
    def __init__(self, capacity=4096):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("geometry replay capacity must be positive")
        self.capacity = capacity
        self.entries = OrderedDict()
        self.hits = 0
        self.misses = 0

    def call(self, function, args, kwargs):
        # 缓存键覆盖几何形态、价格基准、归属和可知时刻。
        try:
            key = ReplayKey((function, args, tuple(sorted(kwargs.items()))))
            cached = self.entries.get(key, _MISSING)
        except TypeError:
            # 公共几何函数也接受列表/生成器。其正常验证仍负责那些未缓存的调用。
            return function(*args, **kwargs)
        if cached is not _MISSING:
            self.hits += 1
            self.entries.move_to_end(key)
            return cached
        self.misses += 1
        result = function(*args, **kwargs)
        self.entries[key] = result
        while len(self.entries) > self.capacity:
            self.entries.popitem(last=False)
        return result


@contextmanager
def geometry_replay_cache(capacity=4096):
    cache = GeometryReplayCache(capacity)
    token = _active_replay.set(cache)
    try:
        yield cache
    finally:
        _active_replay.reset(token)
        cache.entries.clear()


def replay_geometry(function):
    @wraps(function)
    def replayed(*args, **kwargs):
        cache = _active_replay.get()
        # 有状态的迭代器需要逐次消费。仅缓存元组和已冻结的中枢。
        if cache is None or not args or not isinstance(args[0], (tuple, TrendCenter)):
            return function(*args, **kwargs)
        return cache.call(function, args, kwargs)
    return replayed


def with_geometry_replay(function):
    @wraps(function)
    def scoped(*args, **kwargs):
        if _active_replay.get() is not None:
            return function(*args, **kwargs)
        with geometry_replay_cache():
            return function(*args, **kwargs)
    return scoped


CORE_CONTRACT = 'selected-five-role-segment-core-v2'
FORMAL_SEGMENT_POLICY = 'shared_segment_five_role_v3'


def _value(unit, name):
    return unit[name] if isinstance(unit, Mapping) else getattr(unit, name)


def five_role_lines_overlap(units):
    values = tuple(units)
    if len(values) != 5:
        return False
    ranges = tuple(member_core_interval(unit, source_kind='segment') for unit in values)
    return max(low for low, _ in ranges) <= min(high for _, high in ranges)


def _quantum(value):
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError('segment_core_quantum_invalid')
    return result


def _price_tick(value, quantum):
    if isinstance(value, bool):
        raise ValueError('segment_core_price_invalid')
    tick = Decimal(str(value)) / quantum
    if not tick.is_finite() or tick != tick.to_integral_value():
        raise ValueError('segment_core_price_off_grid')
    return int(tick)


def validate_segment_core_pivots(pivots, units, cuts, quantum):
    """验证每个选定的物理核心与其完成的源线。

    在几何形状进入处理流程之前，需要为每一个结构材料和“前缀”进行确认。如果某个分支处理出错，那么整个流程就会中断，而不是只是丢失了信号证书，
    同时仍然继续绘制错误的中枢结构。
    """
    values = tuple(units)
    quantum = _quantum(quantum)
    if len(cuts) != len(values) + 1 and not (not values and not cuts):
        raise ValueError('segment_core_coordinates_missing')
    seen = set()
    for pivot in pivots:
        start, end = pivot['start'], pivot['end']
        if (type(start) is not int or type(end) is not int
                or not 0 <= start < start + 3 <= end <= len(values)
                or pivot.get('core_end') != start + 3):
            raise ValueError('segment_core_span_invalid')
        entry, leave = pivot.get('entry_index'), pivot.get('establishment_leave_index')
        if (pivot.get('formation_rule') != 'five_role' or pivot.get('formation_policy') != FORMAL_SEGMENT_POLICY
                or type(entry) is not int
                or type(leave) is not int or entry != start - 1 or entry < 0
                or leave != start + 3 or leave >= len(values)
                or pivot.get('establishment_end') != leave + 1):
            raise ValueError('segment_center_requires_five_completed_roles')
        if pivot['id'] in seen:
            raise ValueError('segment_core_identity_repeated')
        seen.add(pivot['id'])
        members = values[start:start + 3]
        roles = values[entry:leave + 1]
        if not five_role_lines_overlap(roles):
            raise ValueError('segment_center_formation_lines_do_not_overlap')
        for index, unit in enumerate(roles, entry):
            if (_value(unit, 'source_kind') != 'segment' or not _value(unit, 'locked')
                    or _value(unit, 'forming') or cuts[index + 1].get('provisional') is True):
                raise ValueError('segment_core_requires_completed_lines')
            if ((_value(unit, 'start_tick'), _value(unit, 'end_tick')) != (
                    _price_tick(cuts[index]['value'], quantum),
                    _price_tick(cuts[index + 1]['value'], quantum))):
                raise ValueError('segment_core_line_coordinates_mismatch')
        if any(_value(a, 'direction') == _value(b, 'direction')
               or _value(a, 'end_tick') != _value(b, 'start_tick') for a, b in zip(roles, roles[1:])):
            raise ValueError('segment_center_formation_roles_do_not_connect')
        expected = center_core_interval(members)
        if expected[0] > expected[1] or expected != (
                _price_tick(pivot['zd'], quantum), _price_tick(pivot['zg'], quantum)):
            raise ValueError('segment_core_band_mismatch')
        last = roles[-1]
        if not (_value(last, 'end_tick') > expected[1] if _value(last, 'direction') == 'up'
                else _value(last, 'end_tick') < expected[0]):
            raise ValueError('segment_center_fifth_role_is_not_an_exit')
        if (pivot['startTime'] != cuts[start]['time'] or pivot['endTime'] != cuts[end]['time']):
            raise ValueError('segment_core_time_coordinates_mismatch')
    return len(seen)


def validate_segment_core_snapshot(snapshot, *, source_units=None):
    """检查原生波段、模型、证书和渲染框。

    这是有意进行的线性检查，针对序列化字段，不涉及笔/线段回放或输入/输出，因此缓存读取也可强制执行此检查。
    """
    if snapshot.get('source_engine') != STRUCTURE_ENGINE:
        return 0
    raw = snapshot['native_result']
    if raw['meta'].get('center_core_price_basis') != SEGMENT_CORE_PRICE_BASIS:
        raise ValueError('segment_core_price_policy_mismatch')
    if raw['meta'].get('center_core_contract') != CORE_CONTRACT:
        raise ValueError('segment_center_formation_policy_mismatch')
    cuts = raw['overlays']['segments']
    quantum = _quantum(snapshot['structure_price_quantum'])
    units = source_units if source_units is not None else snapshot.get('screening_segments')
    if units is None:
        # 图表快照携带原生切割中的确认线坐标；筛选 additionally 序列化完整的构成图。
        # 这个投影是本地验证数据，从未作为源证据。
        from zoneinfo import ZoneInfo
        from chanlun.core.structure_analysis import MarketClock
        clock = MarketClock(ZoneInfo(snapshot['source_timezone']))
        units = []
        for left, right in zip(cuts, cuts[1:]):
            a, b = _price_tick(left['value'], quantum), _price_tick(right['value'], quantum)
            units.append(dict(source_kind='segment', locked=True, forming=False,
                direction='up' if b > a else 'down',
                start_tick=a, end_tick=b, low_tick=min(a, b), high_tick=max(a, b),
                start_time=clock.epoch(left['time']), end_time=clock.epoch(right['time'])))
    native = next((level for level in raw['overlays']['levels'] if level['level'] == 1), None)
    rendered = next((level for level in snapshot['levels'] if level['native_level'] == 1), None)
    pivots = [] if native is None else native['pivots']
    centers = [] if rendered is None else rendered['centers']
    count = validate_segment_core_pivots(pivots, units, cuts, quantum)
    if len(centers) != count:
        raise ValueError('segment_core_render_members_missing')
    by_id = {pivot['id']: pivot for pivot in pivots}
    seen = set()
    for center in centers:
        pivot = by_id[center['native_id']]
        if center['native_id'] in seen or center['native'] != pivot:
            raise ValueError('segment_core_render_source_mismatch')
        seen.add(center['native_id'])
        low, high = _price_tick(pivot['zd'], quantum), _price_tick(pivot['zg'], quantum)
        for record in (center, center.get('signal_certificate')):
            if record is None or 'core' not in record:
                continue
            roles = record.get('establishment_segments', [])
            ids = record.get('establishment_segment_ids', [])
            if (record.get('formation_rule') != 'five_role' or record.get('establishment_component_count') != 5
                    or len(roles) != 5 or len(ids) != 5 or len(set(ids)) != 5
                    or [role['unit_id'] for role in roles] != ids
                    or ids[1:4] != record.get('core_unit_ids')
                    or ids[0] != record.get('entry_unit_id')
                    or ids[-1] != record.get('establishment_leave_unit_id')):
                raise ValueError('segment_center_five_role_certificate_missing')
            for index, role in enumerate(roles, pivot['entry_index']):
                if (role.get('locked') is not True or role.get('forming') is not False
                        or (role['start_tick'], role['end_tick']) != (
                            _price_tick(cuts[index]['value'], quantum),
                            _price_tick(cuts[index + 1]['value'], quantum))
                        or not role['confirmed_at'] <= record['established_at'] <= snapshot['source_closed_at']):
                    raise ValueError('segment_center_five_role_certificate_unconfirmed')
            core = record['core']
            if (core['zd_tick'], core['zg_tick']) != (low, high):
                raise ValueError('segment_core_certificate_band_mismatch')
            for name, expected in (('zd_price', low), ('zg_price', high)):
                if name in core and _price_tick(core[name], quantum) != expected:
                    raise ValueError('segment_core_certificate_price_mismatch')
        points = center['points']
        first, last = units[pivot['start']], units[pivot['end'] - 1]
        start_time = first['start_time'] if isinstance(first, Mapping) else int(first.market_start.timestamp())
        end_time = last['end_time'] if isinstance(last, Mapping) else int(last.market_end.timestamp())
        if (len(points) != 2 or (_price_tick(points[0]['price'], quantum),
                                _price_tick(points[1]['price'], quantum)) != (high, low)
                or points[0]['time'] != start_time or points[1]['time'] != end_time):
            raise ValueError('segment_core_render_box_mismatch')
    return count


def chart_core_contract_valid(data):
    snapshot = data.get('strict_structure')
    if not isinstance(snapshot, dict) or snapshot.get('source_engine') != STRUCTURE_ENGINE:
        return True
    try:
        validate_segment_core_snapshot(snapshot)
        return True
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, InvalidOperation):
        return False


_GEOMETRY_STOP_ERRORS = frozenset(
    {
        "ongoing center unit must re-enter the core",
        "return geometry is neither extension nor third-class completion",
    }
)


def _conflicting_pair(previous: ConstituentUnit, current: ConstituentUnit) -> bool:
    """相邻物理单位必须交替方向。"""
    return previous.direction == current.direction


def _alternates(values: tuple[ConstituentUnit, ...]) -> bool:
    return not any(
        (
            _conflicting_pair(previous, current)
            for (previous, current) in zip(values, values[1:])
        )
    )


def _touches_core(item: ConstituentUnit, zd_tick: int, zg_tick: int) -> bool:
    """返回单元闭区间是否与中枢核心闭区间相交。"""
    return max(item.low_tick, zd_tick) <= min(item.high_tick, zg_tick)


def _return_reenters_core(
    leave: ConstituentUnit, ret: ConstituentUnit, zd_tick: int, zg_tick: int
) -> bool:
    """检查回试是否触及离开侧的中枢边界。相等也视为重新进入。"""
    direction = leave.direction
    return not return_outside_core(
        direction=direction,
        low_tick=ret.low_tick,
        high_tick=ret.high_tick,
        zd_tick=zd_tick,
        zg_tick=zg_tick,
    )


def _outside_in_direction(item: ConstituentUnit, zd_tick: int, zg_tick: int) -> bool:
    return (
        item.end_tick > zg_tick if item.direction == "up" else item.end_tick < zd_tick
    )


def _five_role_overlap(values: tuple[ConstituentUnit, ...]) -> bool:
    """五种物理角色必须共享一个区间；核心保持三个。"""
    return max(item.low_tick for item in values) <= min(item.high_tick for item in values)


def _is_leave_candidate(center: TrendCenter, item: ConstituentUnit) -> bool:
    """返回一个重叠单元是否最终收在任一核心边界之外。"""
    return _touches_core(
        item, center.zd_tick, center.zg_tick
    ) and _outside_in_direction(item, center.zd_tick, center.zg_tick)


def _validate_seed_context(
    values: tuple[ConstituentUnit, ...], structural_level: int, source_kind: SourceKind
) -> str:
    if not values:
        raise ValueError("center candidate cannot be empty")
    source_kind = SourceKind(source_kind)
    if any(
        (
            item.structural_level != structural_level
            or item.source_kind is not source_kind
            for item in values
        )
    ):
        raise ValueError("seed level/source mismatch")
    bases = {item.price_basis_revision for item in values}
    if len(bases) != 1:
        raise ValueError("seed price basis mismatch")
    if len({item.unit_id for item in values}) != len(values):
        raise ValueError("seed unit ids must be unique")
    for previous, current in zip(values, values[1:]):
        if previous.end_tick != current.start_tick:
            raise ValueError("seed prices must connect")
        if current.market_start < previous.market_end:
            raise ValueError("seed intervals must not overlap")
        if current.market_start > previous.market_end:
            raise ValueError("seed market endpoints must connect")
    return next(iter(bases))


def _new_ongoing_center(
    entry_unit: ConstituentUnit | None,
    establishment_leave_unit: ConstituentUnit | None,
    initial_units: tuple[ConstituentUnit, ...],
    extension_units: tuple[ConstituentUnit, ...],
    pending_leave: ConstituentUnit | None,
    evidence_units: tuple[ConstituentUnit, ...],
    structural_level: int,
    source_kind: SourceKind,
    price_basis_revision: str,
    zd_tick: int,
    zg_tick: int,
    formation_rule: str | None = None,
) -> TrendCenter:
    center_id = build_center_id(
        price_basis_revision=price_basis_revision,
        structural_level=structural_level,
        source_kind=source_kind.value,
        entry_unit_id=None if entry_unit is None else entry_unit.unit_id,
        initial_unit_ids=tuple((item.unit_id for item in initial_units)),
        establishment_leave_unit_id=None
        if establishment_leave_unit is None
        else establishment_leave_unit.unit_id,
        zd_tick=zd_tick,
        zg_tick=zg_tick,
        formation_rule=formation_rule,
    )
    body_units = initial_units + extension_units
    envelope_units = center_envelope_units(initial_units, body_units, formation_rule=formation_rule)
    maturity = establishment_leave_unit or initial_units[-1]
    return TrendCenter(
        center_id=center_id,
        structural_level=structural_level,
        source_kind=source_kind,
        price_basis_revision=price_basis_revision,
        state=CenterState.ONGOING,
        entry_unit=entry_unit,
        establishment_leave_unit=establishment_leave_unit,
        initial_units=initial_units,
        body_units=body_units,
        extension_units=extension_units,
        zd_tick=zd_tick,
        zg_tick=zg_tick,
        dd_tick=min((item.low_tick for item in envelope_units)),
        gg_tick=max((item.high_tick for item in envelope_units)),
        body_start_market_time=initial_units[0].market_start,
        established_market_time=maturity.market_end,
        established_at=maturity.confirmed_at,
        last_touch_market_time=body_units[-1].market_end,
        pending_leave_unit=pending_leave,
        completion_leave_unit=None,
        completion_return_unit=None,
        completed_at=None,
        available_at=max((item.available_at for item in evidence_units)),
        body_revision=len(extension_units),
        formation_rule=formation_rule,
    )


def establish_center(initial_units, structural_level: int, source_kind: SourceKind, *, entry_unit: ConstituentUnit | None=None) -> TrendCenter | None:
    values = tuple(initial_units)
    source_kind = SourceKind(source_kind)
    if entry_unit is not None:
        values = (entry_unit,) + values
        entry_unit = None
    if len(values) != 5 or not _alternates(values):
        return None
    price_basis_revision = _validate_seed_context(values, structural_level, source_kind)
    if any((not item.locked for item in values)):
        return None
    if not _five_role_overlap(values):
        return None
    seed_entry = values[0]
    core_units = values[1:4]
    establishment_leave = values[4]
    evidence = values
    extension_units = ()
    (zd_tick, zg_tick) = center_core_interval(core_units)
    if zd_tick > zg_tick:
        return None
    if any(
        (not _touches_core(item, zd_tick, zg_tick) for item in core_units)
    ):
        return None
    if (
        not _touches_core(seed_entry, zd_tick, zg_tick)
        or not _touches_core(establishment_leave, zd_tick, zg_tick)
        or (not _outside_in_direction(establishment_leave, zd_tick, zg_tick))
    ):
        return None
    return _new_ongoing_center(
        seed_entry,
        establishment_leave,
        core_units,
        extension_units,
        establishment_leave,
        evidence,
        structural_level,
        source_kind,
        price_basis_revision,
        zd_tick,
        zg_tick,
    )


def _validate_transition_unit(center: TrendCenter, item: ConstituentUnit) -> None:
    if (
        item.structural_level != center.structural_level
        or item.source_kind is not center.source_kind
    ):
        raise ValueError("transition level/source mismatch")
    if item.price_basis_revision != center.price_basis_revision:
        raise ValueError("transition price basis mismatch")
    occupied = {
        value.unit_id for value in (*center.body_units, *center.failed_departure_units, *center.excursion_units)
    }
    if center.entry_unit is not None:
        occupied.add(center.entry_unit.unit_id)
    if center.pending_leave_unit is not None:
        occupied.add(center.pending_leave_unit.unit_id)
    if item.unit_id in occupied:
        raise ValueError("transition unit id already belongs to center")
    if (
        center.completion_return_unit is not None
        and item.unit_id == center.completion_return_unit.unit_id
    ):
        raise ValueError("transition unit id already belongs to center")
    previous = center.pending_leave_unit or max(
        (*center.body_units, *center.excursion_units), key=lambda value: value.market_end,
    )
    if item.start_tick != previous.end_tick:
        raise ValueError("center transition must connect")
    if _conflicting_pair(previous, item):
        raise ValueError("center transition must alternate")
    if item.market_start < previous.market_end:
        raise ValueError("center transition intervals must not overlap")
    if item.market_start > previous.market_end:
        raise ValueError("center transition market endpoints must connect")


def _append_body_unit(
    center: TrendCenter, item: ConstituentUnit
) -> TrendCenter:
    extension_units = center.extension_units + (item,)
    body_units = center.initial_units + extension_units
    envelope = center_envelope_units(center.initial_units, body_units, center.failed_departure_units, center.excursion_units, formation_rule=center.formation_rule)
    return replace(
        center,
        body_units=body_units,
        extension_units=extension_units,
        dd_tick=min((value.low_tick for value in envelope)),
        gg_tick=max((value.high_tick for value in envelope)),
        last_touch_market_time=item.market_end,
        pending_leave_unit=None,
        completion_leave_unit=None,
        completion_return_unit=None,
        completed_at=None,
        available_at=max(center.available_at, item.available_at),
        body_revision=len(extension_units),
    )


def _watch_external_leave(
    center: TrendCenter, item: ConstituentUnit
) -> TrendCenter:
    return replace(
        center,
        pending_leave_unit=item,
        available_at=max(center.available_at, item.available_at),
    )


def _record_core_excursion(center: TrendCenter, item: ConstituentUnit) -> TrendCenter:
    """记录接触核心后的外部连接段，保留其极值与独立于核心的成员身份。"""
    excursions = (*center.excursion_units, item)
    envelope = center_envelope_units(
        center.initial_units, center.body_units,
        center.failed_departure_units, excursions,
        formation_rule=center.formation_rule,
    )
    return replace(
        center, excursion_units=excursions,
        dd_tick=min(value.low_tick for value in envelope),
        gg_tick=max(value.high_tick for value in envelope),
        available_at=max(center.available_at, item.available_at),
    )


def _fold_failed_departure(
    center: TrendCenter, ret: ConstituentUnit
) -> TrendCenter:
    """记录已证伪离开；只有真正回到核心的单元进入中枢本体。"""
    leave = center.pending_leave_unit
    if leave is None:
        raise ValueError("failed departure fold requires a pending leave")
    crossed_opposite_boundary = _outside_in_direction(
        ret, center.zd_tick, center.zg_tick
    )
    failed_departures = center.failed_departure_units + (
        () if center._is_seed_exit(leave) else (leave,)
    )
    returned_to_body = () if crossed_opposite_boundary else (ret,)
    extension_units = center.extension_units + returned_to_body
    body_units = center.initial_units + extension_units
    envelope = center_envelope_units(center.initial_units, body_units, failed_departures, center.excursion_units, formation_rule=center.formation_rule)
    return replace(
        center,
        body_units=body_units,
        extension_units=extension_units,
        failed_departure_units=failed_departures,
        dd_tick=min((value.low_tick for value in envelope)),
        gg_tick=max((value.high_tick for value in envelope)),
        last_touch_market_time=body_units[-1].market_end,
        pending_leave_unit=ret if crossed_opposite_boundary else None,
        completion_leave_unit=None,
        completion_return_unit=None,
        completed_at=None,
        available_at=max(center.available_at, leave.available_at, ret.available_at),
        body_revision=len(extension_units),
    )


def _complete_center(
    center: TrendCenter, leave: ConstituentUnit, ret: ConstituentUnit
) -> TrendCenter:
    return replace(
        center,
        state=CenterState.COMPLETED,
        pending_leave_unit=None,
        completion_leave_unit=leave,
        completion_return_unit=ret,
        completed_at=ret.confirmed_at,
        available_at=max(center.available_at, leave.available_at, ret.available_at),
    )


def _supersede_center(
    center: TrendCenter,
    successor: TrendCenter,
    bridge_units: tuple[ConstituentUnit, ...],
) -> TrendCenter:
    """关闭一个中枢仅在建立了一个已锁定的不相交后继之后。"""
    if center.state is not CenterState.ONGOING:
        raise ValueError("only an ongoing center can be superseded")
    pending = center.pending_leave_unit
    if pending is not None and center._is_seed_exit(pending):
        center = replace(center, pending_leave_unit=None)
        pending = None
    if pending is not None and (not bridge_units or bridge_units[0] != pending):
        raise ValueError(
            "supersession must retain an unresolved departure as bridge context"
        )
    if not (successor.zd_tick > center.zg_tick or successor.zg_tick < center.zd_tick):
        raise ValueError("successor center core must be outside the old core")
    return replace(
        center,
        state=CenterState.SUPERSEDED,
        pending_leave_unit=None,
        superseded_by_center_id=successor.center_id,
        superseded_at=successor.established_at,
        supersession_bridge_units=bridge_units,
        available_at=max(
            center.available_at,
            successor.available_at,
            *(item.available_at for item in bridge_units),
        ),
    )


@replay_geometry
def advance_center(center: TrendCenter, item: ConstituentUnit) -> TrendCenter:
    if center.state is not CenterState.ONGOING:
        if center.state is CenterState.COMPLETED:
            raise ValueError("completed center cannot transition")
        raise ValueError("closed center cannot transition")
    if not item.locked:
        raise ValueError("formal center transition must be locked")
    _validate_transition_unit(center, item)
    pending = center.pending_leave_unit
    if pending is not None:
        departure_direction = center.departure_direction(pending)
        if (
            departure_direction == "up"
            and item.is_return_from("up")
            and return_outside_core(
                direction="up",
                low_tick=item.low_tick,
                high_tick=item.high_tick,
                zd_tick=center.zd_tick,
                zg_tick=center.zg_tick,
            )
        ):
            return _complete_center(center, pending, item)
        if (
            departure_direction == "down"
            and item.is_return_from("down")
            and return_outside_core(
                direction="down",
                low_tick=item.low_tick,
                high_tick=item.high_tick,
                zd_tick=center.zd_tick,
                zg_tick=center.zg_tick,
            )
        ):
            return _complete_center(center, pending, item)
        if _return_reenters_core(
            pending, item, center.zd_tick, center.zg_tick
        ) and center._touches_core(item):
            return _fold_failed_departure(center, item)
        raise ValueError(
            "return geometry is neither extension nor third-class completion"
        )
    if _is_leave_candidate(center, item):
        return _watch_external_leave(center, item)
    if not center._touches_core(item):
        previous = max((*center.body_units, *center.excursion_units), key=lambda value: value.market_end)
        if center.formation_rule == "three_core" and center._touches_core(previous):
            return _record_core_excursion(center, item)
        raise ValueError("ongoing center unit must re-enter the core")
    return _append_body_unit(center, item)


def center_sources_known(center, unit_by_id, as_of):
    """核对五角色中枢的成员、价格基准以及各段是否在截止时刻前锁定。"""
    roles = (*center.establishment_units, *center.body_units,
              *center.failed_departure_units, *center.excursion_units, *center.supersession_bridge_units,
             center.entry_unit, center.completion_leave_unit,
             center.completion_return_unit)
    return (
        center.structural_level == 0 and center.source_kind is SourceKind.SEGMENT
        and center.formation_rule == "five_role" and len(center.establishment_units) == 5
        and max(u.low_tick for u in center.establishment_units) <= min(u.high_tick for u in center.establishment_units)
        and all(
            unit_by_id.get(unit.unit_id) == unit
            and unit.source_kind is SourceKind.SEGMENT
            and unit.structural_level == 0
            and unit.price_basis_revision == center.price_basis_revision
            and unit.locked and unit.confirmed_at is not None
            and unit.market_start < unit.market_end
            and unit.available_at <= as_of
            for unit in roles if unit is not None
        )
    )


def validate_unit_sequence(values: tuple[ConstituentUnit, ...], structural_level: int, source_kind: SourceKind) -> None:
    source_kind = SourceKind(source_kind)
    if len({item.unit_id for item in values}) != len(values):
        raise ValueError("unit ids must be unique")
    bases = {item.price_basis_revision for item in values}
    if len(bases) > 1:
        raise ValueError("unit price basis mismatch")
    preview_seen = False
    previous = None
    for item in values:
        if (
            item.structural_level != structural_level
            or item.source_kind is not source_kind
        ):
            raise ValueError("unit level/source mismatch")
        if not item.locked:
            preview_seen = True
        elif preview_seen:
            raise ValueError("locked units must form a prefix")
        if previous is not None:
            if _conflicting_pair(previous, item):
                raise ValueError("unit directions must alternate")
            if item.start_tick != previous.end_tick:
                raise ValueError("adjacent unit prices must connect")
            if item.market_start < previous.market_end:
                raise ValueError("unit market intervals must not overlap")
            if item.market_start > previous.market_end:
                raise ValueError("adjacent unit market endpoints must connect")
        previous = item


def establish_three_core_segment_center(
    initial_units: tuple[ConstituentUnit, ...], structural_level: int,
) -> TrendCenter | None:
    """按三个已确认线段复核历史中枢证据。"""
    values = tuple(initial_units)
    if len(values) != 3 or not _alternates(values):
        return None
    source_kind = SourceKind.SEGMENT
    price_basis_revision = _validate_seed_context(values, structural_level, source_kind)
    if any(not unit.locked for unit in values):
        return None
    zd_tick, zg_tick = center_core_interval(values)
    if zd_tick > zg_tick or any(not _touches_core(unit, zd_tick, zg_tick) for unit in values):
        return None
    return _new_ongoing_center(None, None, values, (), None, values, structural_level,
                               source_kind, price_basis_revision, zd_tick, zg_tick, formation_rule="three_core")


SOURCE_CERTIFICATE_POLICY = 'source_pivot_bounded_three_core_v2'
SHARED_CERTIFICATE_POLICY = 'source_pivot_bounded_five_role_v3'


class SourceCertificatePending(ValueError):
    """可见的中枢尚未取得足够的已确认成员。"""


def source_pivot_certificate(pivot, units, quantum, decode, *, known_at=None,
                             material_cuts=None, center_scan=None):
    """从已保存的线段成员重建所选中枢并核对价格带。"""
    if pivot.get('formation_policy') == FORMAL_SEGMENT_POLICY:
        from chanlun.core.center_scan import segment_center_pivots
        if material_cuts is None or len(material_cuts) != len(units) + 1:
            raise ValueError('source_core_material_coordinates_missing')
        scan, pivots = center_scan or segment_center_pivots(units, material_cuts, quantum)
        center = scan.by_native_id.get(pivot.get('id'))
        rebuilt = next((p for p in pivots if p['id'] == pivot.get('id')), None)
        if center is None or rebuilt is None or any(pivot.get(key) != value for key, value in rebuilt.items()):
            raise ValueError('source_selected_core_mismatch')
        if known_at is not None:
            center = replace(center,
                view_id=stable_structure_id(SHARED_CERTIFICATE_POLICY, center.center_id),
                view_available_at=known_at, available_at=max(center.available_at, known_at))
        return center
    start = pivot.get('start')
    end = pivot.get('end')
    if (type(start) is not int or type(end) is not int or start < 0
            or end < start + 3 or end > len(units)):
        raise ValueError('source_core_members_missing')
    core = units[start:start + 3]
    if core[0].market_start != decode(pivot['startTime']):
        raise ValueError('source_core_start_mismatch')
    if units[end - 1].market_end != decode(pivot['endTime']):
        raise ValueError('source_body_end_mismatch')
    if any(not member.locked for member in core):
        raise SourceCertificatePending('source_core_awaiting_confirmation')
    center = establish_three_core_segment_center(core, 0)
    if center is None:
        raise ValueError('source_core_not_qualified')
    if (Decimal(center.zd_tick) * quantum != Decimal(str(pivot['zd']))
            or Decimal(center.zg_tick) * quantum != Decimal(str(pivot['zg']))):
        raise ValueError('source_core_band_mismatch')
    for member in units[start + 3:end]:
        if not member.locked:
            break
        if center.physically_completed:
            raise ValueError('source_body_crosses_completed_center')
        center = advance_center(center, member)
    else:
        # “原始主体区间”就是所选择的“固定分解”方式。其第一个外部配对可能意味着“离开”；如果尝试失败，则无需继续扫描其他选定的中枢，直到找到合适的配对为止。
        for member in units[end:end + 2]:
            if not member.locked or center.physically_completed:
                break
            try:
                trial = advance_center(center, member)
            except ValueError:
                break
            if trial.last_touch_market_time > decode(pivot['endTime']):
                break
            center = trial
    if center.physically_completed:
        if (end + 1 >= len(units) or center.completion_leave_unit != units[end]
                or center.completion_return_unit != units[end + 1]):
            raise ValueError('source_completion_inside_body')
    if known_at is not None:
        center = replace(
            center,
            view_id=stable_structure_id(SOURCE_CERTIFICATE_POLICY, center.center_id),
            view_available_at=known_at,
            available_at=max(center.available_at, known_at),
        )
    return center
