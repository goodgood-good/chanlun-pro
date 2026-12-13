"""将同一份线段分解与点位证据序列化，供图表、选股与监听使用。"""

from __future__ import annotations
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable
from chanlun.core.types.structure import stable_structure_id
from chanlun.core.centers import SHARED_CERTIFICATE_POLICY
from chanlun.cl_utils.point_exits import attach_point_reviews, with_point_exit_plans
from chanlun.core.types.structure import (
    CenterState, ConstituentUnit, SourceKind, TrendCenter, center_overlap_interpretation,
)

# 历史图层、冻结通知和标记共用的哈希命名空间，变更将改变持久标识。
CENTER_VIEW_ID_NAMESPACE = "chanxi-pivot-view"

CHART_STRUCTURE_SCHEMA = "chanlun-chart-structure"
CHART_CENTER_SCHEMA = "chanlun-chart-center"


def _unique_units_in_time_order(
    units: Iterable[ConstituentUnit],
) -> tuple[ConstituentUnit, ...]:
    """按市场时间返回不重复的中心角色证据。"""
    by_id: dict[str, ConstituentUnit] = {}
    for unit in units:
        by_id.setdefault(unit.unit_id, unit)
    return tuple(
        sorted(
            by_id.values(),
            key=lambda unit: (unit.market_start, unit.market_end, unit.unit_id),
        )
    )


def _center_overlap_units(center: TrendCenter) -> tuple[ConstituentUnit, ...]:
    """返回中枢声明的源重叠策略下的生命周期角色。"""
    candidates = _unique_units_in_time_order(
        (
            *((center.entry_unit,) if center.entry_unit is not None else ()),
            *center.body_units,
            *(
                ()
                if center.establishment_leave_unit is None
                else (center.establishment_leave_unit,)
            ),
            *center.failed_departure_units,
            *(
                ()
                if center.lifecycle_leave_unit is None
                else (center.lifecycle_leave_unit,)
            ),
        )
    )
    return tuple(
        (
            item
            for item in candidates
            if (
                max(item.low_tick, center.zd_tick)
                <= min(item.high_tick, center.zg_tick)
                if center.formation_rule == "three_core"
                or center.zd_tick == center.zg_tick
                else max(item.low_tick, center.zd_tick)
                < min(item.high_tick, center.zg_tick)
            )
        )
    )


def aware_datetime_to_epoch_seconds(value: datetime) -> int:
    """把带时区时间精确转换为 UTC Unix 秒坐标。"""
    if not isinstance(value, datetime):
        raise TypeError("chart time must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("chart time must be timezone-aware")
    if value.microsecond:
        raise ValueError("chart time must have whole-second precision")
    return int(value.astimezone(timezone.utc).timestamp())


def _optional_epoch(value: datetime | None) -> int | None:
    return None if value is None else aware_datetime_to_epoch_seconds(value)


def _unit_audit_payload(unit: ConstituentUnit) -> dict[str, object]:
    """序列化一个严格单元，供中枢进入、离开证据审计展示。"""
    if not isinstance(unit, ConstituentUnit):
        raise TypeError("center audit unit must be a ConstituentUnit")
    return {
        "unit_id": unit.unit_id,
        "direction": unit.direction,
        "start_time": aware_datetime_to_epoch_seconds(unit.market_start),
        "end_time": aware_datetime_to_epoch_seconds(unit.market_end),
        "start_tick": unit.start_tick,
        "end_tick": unit.end_tick,
        "low_tick": unit.low_tick,
        "high_tick": unit.high_tick,
        "locked": unit.locked,
        "forming": unit.forming,
        "confirmed_at": _optional_epoch(unit.confirmed_at),
        "available_at": aware_datetime_to_epoch_seconds(unit.available_at),
    }


def _center_lifecycle_payload(
    *,
    pending_leave: ConstituentUnit | None,
    completion_leave: ConstituentUnit | None,
    completed: bool,
    provisional: bool = False,
    observation: bool = False,
    departure_direction: str | None = None,
    independent_leave: bool = True,
    closed_state: CenterState | None = None,
) -> dict[str, object]:
    """序列化唯一的同级离开、回返生命周期契约。"""
    leave = completion_leave if completed else pending_leave
    expected_point_type = (
        None
        if leave is None
        else "3buy"
        if (departure_direction or leave.direction) == "up"
        else "3sell"
    )
    if observation:
        phase = "NON_TRADABLE_OBSERVATION"
        point_type = None
        point_status = None
    elif not independent_leave:
        phase = "SHARED_CORE_EXIT_INTERPRETATION"
        point_type = None
        expected_point_type = None
        point_status = "interpretation_only"
    elif completed and provisional:
        phase = "GEOMETRIC_THIRD_CLASS_POINT"
        point_type = expected_point_type
        point_status = "provisional"
    elif completed:
        phase = "FORMAL_THIRD_CLASS_POINT"
        point_type = expected_point_type
        point_status = "confirmed"
    elif closed_state in (CenterState.DIVERGENCE_CLOSED, CenterState.SUPERSEDED):
        phase = ("CLOSED_AT_DIVERGENCE" if closed_state is CenterState.DIVERGENCE_CLOSED
                 else "SUPERSEDED_BY_SUCCESSOR")
        point_type = None
        expected_point_type = None
        point_status = None
    elif pending_leave is not None:
        phase = "AWAITING_SAME_LEVEL_RETURN"
        point_type = None
        point_status = None
    else:
        phase = "AWAITING_SAME_LEVEL_DEPARTURE"
        point_type = None
        point_status = None
    return {
        "completion_phase": phase,
        "completion_point_type": point_type,
        "expected_completion_point_type": expected_point_type,
        "completion_point_status": point_status,
    }


def _boundary_leave(center: TrendCenter) -> ConstituentUnit | None:
    """从当前、建立时及先前失败的离开段中，取首个仍符合核心边界的成员。"""
    core_ids = {unit.unit_id for unit in center.initial_units}
    core_end = center.initial_units[-1].market_end
    for unit in (center.lifecycle_leave_unit, center.establishment_leave_unit, *center.failed_departure_units):
        if (unit is not None and unit.unit_id not in core_ids and unit.market_start >= core_end
                and max(unit.low_tick, center.zd_tick) <= min(unit.high_tick, center.zg_tick)
                and (unit.end_tick > center.zg_tick if unit.direction == "up" else unit.end_tick < center.zd_tick)):
            return unit
    return None


def _center_frame_payload(center: TrendCenter, boundary_leave: ConstituentUnit | None) -> dict[str, object]:
    """把中枢的进入、离开及首次可知时刻投影为图表字段。"""
    core = center.initial_units
    if center.formation_rule == "three_core":
        leave = boundary_leave
        missing = ["leave_unavailable"] if leave is None else []
        known = max(center.established_at, *(unit.available_at for unit in core),
                    *((leave.available_at,) if leave is not None else ()))
    else:
        five_role = center.formation_rule == "five_role"
        leave = center.establishment_leave_unit if five_role else boundary_leave
        entry = center.entry_unit
        expected = {("down", "up", "down"): "up", ("up", "down", "up"): "down"}.get(
            tuple(unit.direction for unit in core))
        missing = ["core_direction_not_alternating"] if expected is None else []
        for role, unit in (("entry", entry), ("leave", leave)):
            if unit is None:
                missing.append(f"{role}_unavailable")
            elif (role == "entry" or five_role) and expected is not None and unit.direction != expected:
                missing.append(f"{role}_direction_mismatch")
            elif max(unit.low_tick, center.zd_tick) > min(unit.high_tick, center.zg_tick):
                missing.append(f"{role}_does_not_intersect_core")
        known = max(unit.available_at for unit in (*core, entry, leave) if unit is not None)
    return {
        "third_class_confirmation_rule": "independent_leave_after_three_core_children",
        "minimum_third_class_role_count": 5,
        "third_class_confirmed": center.third_class_confirmed,
        "core_formed": True,
        "frame_qualified": not missing,
        "frame_missing_conditions": missing,
        "frame_leave_unit_id": None if leave is None else leave.unit_id,
        "frame_available_at": aware_datetime_to_epoch_seconds(known),
        "center_ended": center.third_class_confirmed,
        "center_end_available_at": _optional_epoch(
            center.completion_available_at if center.third_class_confirmed else None
        ),
        "center_end_rule": "independent_completed_lower_leave_and_first_disjoint_return",
    }


def _center_payload(
    center: TrendCenter, *, render_kind: str, tradable: bool
) -> dict[str, object]:
    if not isinstance(center, TrendCenter):
        raise TypeError("center must be a TrendCenter")
    if not center.has_minimum_physical_roles:
        raise ValueError("chart center lacks its declared formation evidence")
    three_seed = center.formation_rule == "three_core"
    overlap_policy, source_differences = center_overlap_interpretation(
        center.zd_tick, center.zg_tick
    )
    if center.zd_tick > center.zg_tick:
        raise ValueError("formal chart center violates source overlap contract")
    boundary_leave = _boundary_leave(center)
    leaving_unit = (center.establishment_leave_unit
                    if center.formation_rule == "five_role" else boundary_leave)
    frame_end = center.display_range_end_market_time
    establishment_units = center.establishment_units
    overlap_units = _center_overlap_units(center)
    failed_revision = (
        ""
        if not center.failed_departure_units
        else f"@failed{len(center.failed_departure_units)}"
    )
    return {
        "schema": CHART_CENTER_SCHEMA,
        "render_kind": render_kind,
        "center_id": center.center_id,
        "price_basis_revision": center.price_basis_revision,
        "render_id": f"{center.center_id}@{center.body_revision}{failed_revision}@excursion{len(center.excursion_units)}@{center.state.value}",
        "body_revision": center.body_revision,
        "structural_level": center.structural_level,
        "source_kind": center.source_kind.value,
        "runtime_overlap_policy": overlap_policy,
        "unresolved_source_difference_ids": list(source_differences),
        "formation_rule": center.formation_rule,
        "view_id": center.view_id,
        "view_available_at": _optional_epoch(center.view_available_at),
        "boundary_contact": center.boundary_contact,
        "state": center.state.value,
        "tradable": bool(tradable and center.third_class_confirmed),
        **_center_frame_payload(center, boundary_leave),
        **_center_lifecycle_payload(
            pending_leave=center.pending_leave_unit,
            completion_leave=center.completion_leave_unit,
            completed=center.physically_completed,
            observation=center.source_kind is SourceKind.STROKE_OBSERVATION,
            departure_direction=center.departure_direction(center.lifecycle_leave_unit)
            if center.lifecycle_leave_unit
            else None,
            independent_leave=center.lifecycle_leave_unit is None
            or center.has_independent_third_class_leave(center.lifecycle_leave_unit),
            closed_state=center.state,
        ),
        "points": [
            {
                "time": aware_datetime_to_epoch_seconds(
                    center.display_range_start_market_time
                ),
                "price_tick": center.zg_tick,
            },
            {
                "time": aware_datetime_to_epoch_seconds(frame_end),
                "price_tick": center.zd_tick,
            },
        ],
        "display_range": {
            "start_role": (
                "first_three_start" if center.formation_rule == "three_core"
                else "middle_three_first_start"
            ),
            "end_role": "external_leave_start"
            if center.lifecycle_leave_unit is not None
            and center.lifecycle_leave_unit != center.establishment_leave_unit
            else "body_tail_end"
            if center.extension_units
            else "middle_three_last_end",
            "includes_entry": False,
            "includes_leave": False,
            "price_core_source": (
                "first_three_intersection" if center.formation_rule == "three_core"
                else "middle_three_intersection"
            ),
        },
        "directional_ownership_pending": bool(
            center.third_class_confirmed and center.entry_unit is not None and boundary_leave is not None
            and center.completion_direction != center.entry_unit.direction
        ),
        "lifecycle_range_end": aware_datetime_to_epoch_seconds(
            center.display_range_end_market_time
        ),
        "frame_body_unit_ids": [
            u.unit_id
            for u in sorted(
                (*center.body_units, *center.failed_departure_units, *center.excursion_units),
                key=lambda unit: unit.market_start,
            )
            if u.market_end <= frame_end
        ],
        "core": {"zd_tick": center.zd_tick, "zg_tick": center.zg_tick},
        "envelope": {"dd_tick": center.dd_tick, "gg_tick": center.gg_tick},
        "entry_unit_id": None
        if center.entry_unit is None
        else center.entry_unit.unit_id,
        "entry_role": None if center.entry_unit is None else "external_entry",
        "lifecycle_role_count": center.lifecycle_role_count,
        "minimum_lifecycle_role_count": 3 if three_seed else 5,
        "core_component_count": 3,
        "overlap_component_count": len(overlap_units),
        "establishment_component_count": len(establishment_units),
        "establishment_segment_ids": [unit.unit_id for unit in establishment_units],
        "middle_three_component_ids": [unit.unit_id for unit in center.core_units],
        "core_unit_ids": [unit.unit_id for unit in center.core_units],
        "establishment_leave_unit_id": None
        if center.establishment_leave_unit is None
        else center.establishment_leave_unit.unit_id,
        "initial_exit_unit_id": None
        if center.establishment_leave_unit is None
        else center.establishment_leave_unit.unit_id,
        "initial_unit_ids": [unit.unit_id for unit in center.initial_units],
        "body_unit_ids": [unit.unit_id for unit in center.body_units],
        "extension_unit_ids": [unit.unit_id for unit in center.extension_units],
        "failed_departure_unit_ids": [
            unit.unit_id for unit in center.failed_departure_units
        ],
        "excursion_unit_ids": [unit.unit_id for unit in center.excursion_units],
        "excursion_segments": [_unit_audit_payload(unit) for unit in center.excursion_units],
        "pending_leave_unit_id": None
        if center.pending_leave_unit is None
        else center.pending_leave_unit.unit_id,
        "completion_leave_unit_id": None
        if center.completion_leave_unit is None
        else center.completion_leave_unit.unit_id,
        "completion_return_unit_id": None
        if center.completion_return_unit is None
        else center.completion_return_unit.unit_id,
        "completion_direction": center.completion_direction,
        "boundary_divergence_id": center.boundary_divergence_id,
        "boundary_anchor_unit_id": center.boundary_anchor_unit_id,
        "superseded_by_center_id": center.superseded_by_center_id,
        "superseded_at": None
        if center.superseded_at is None
        else aware_datetime_to_epoch_seconds(center.superseded_at),
        "supersession_bridge_unit_ids": [
            item.unit_id for item in center.supersession_bridge_units
        ],
        "supersession_bridge_units": [
            _unit_audit_payload(item) for item in center.supersession_bridge_units
        ],
        "entering_segment": None
        if center.entry_unit is None
        else _unit_audit_payload(center.entry_unit),
        "middle_three_components": [
            _unit_audit_payload(unit) for unit in center.core_units
        ],
        "overlap_components": [_unit_audit_payload(unit) for unit in overlap_units],
        "establishment_segments": [
            _unit_audit_payload(unit) for unit in establishment_units
        ],
        "leaving_segment": None
        if leaving_unit is None
        else _unit_audit_payload(leaving_unit),
        "establishment_leaving_segment": None
        if center.establishment_leave_unit is None
        else _unit_audit_payload(center.establishment_leave_unit),
        "boundary_leave_unit_id": None
        if boundary_leave is None else boundary_leave.unit_id,
        "boundary_leaving_segment": None
        if boundary_leave is None else _unit_audit_payload(boundary_leave),
        "lifecycle_leaving_segment": None
        if center.lifecycle_leave_unit is None
        else _unit_audit_payload(center.lifecycle_leave_unit),
        "completion_return_segment": None
        if center.completion_return_unit is None
        else _unit_audit_payload(center.completion_return_unit),
        "established_market_time": aware_datetime_to_epoch_seconds(
            center.established_market_time
        ),
        "established_at": aware_datetime_to_epoch_seconds(center.established_at),
        "completed_at": _optional_epoch(center.completed_at),
        "available_at": aware_datetime_to_epoch_seconds(center.available_at),
    }


def strict_center_to_chart_dict(center: TrendCenter) -> dict[str, object]:
    """在不改变来源几何的前提下序列化正式中枢。"""
    if center.source_kind is SourceKind.STROKE_OBSERVATION:
        raise ValueError("formal serializer rejects stroke observation")
    if not center.tradable:
        raise ValueError("formal chart center must be tradable")
    return _center_payload(center, render_kind="formal_center", tradable=True)


def _tick_price(tick: int, quantum: Decimal) -> float:
    if type(tick) is not int:
        raise TypeError("price_tick must be an integer")
    value = Decimal(tick) * quantum
    if not value.is_finite():
        raise ValueError("chart price must be finite")
    return float(value)


_TICK_PRICE_NAMES = {
    "price_tick": "price",
    "anchor_tick": "anchor_price",
    "invalidation_tick": "invalidation_price",
    "center_zd_tick": "center_zd_price",
    "center_zg_tick": "center_zg_price",
    "zd_tick": "zd_price",
    "zg_tick": "zg_price",
    "dd_tick": "dd_price",
    "gg_tick": "gg_price",
    "low_tick": "low_price",
    "high_tick": "high_price",
    "start_tick": "start_price",
    "end_tick": "end_price",
}


def _with_prices(value: object, quantum: Decimal) -> object:
    if isinstance(value, list):
        return [_with_prices(item, quantum) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: _with_prices(item, quantum) for (key, item) in value.items()}
    for tick_name, price_name in _TICK_PRICE_NAMES.items():
        tick = value.get(tick_name)
        if tick is not None:
            result[price_name] = _tick_price(tick, quantum)
    return result


def build_native_center_snapshot(cd, *, interval, display_bar_closed_at, include_signals=True, review_frame=None):
    """在同一次行情修订内生成中枢、点位及其证据。"""
    with cd._strict_evidence_lock:
        snapshot = _build_native_center_snapshot(cd, interval=interval,
                                                 display_bar_closed_at=display_bar_closed_at,
                                                 include_signals=include_signals)
        if review_frame is not None and snapshot["point_exit_plans"]:
            bars = cd.kline_processor.klines
            closed = cd._stroke_close_times
            count = len(bars) - int(bars[-1].date not in closed)
            if len(bars) == len(display_bar_closed_at) and count:
                units = cd.get_segment_units()
                successors = {a.unit_id: aware_datetime_to_epoch_seconds(b.available_at)
                              for a, b in zip(units, units[1:]) if b.locked}
                attach_point_reviews(
                    snapshot, display_bar_closed_at[:count], review_frame.low.to_numpy()[:count],
                    review_frame.high.to_numpy()[:count], review_frame.close.to_numpy()[:count],
                    close_at=lambda i: aware_datetime_to_epoch_seconds(closed[bars[i].date]), successors=successors,
                )
        return snapshot


def _build_native_center_snapshot(cd, *, interval, display_bar_closed_at, include_signals=True):
    if interval != cd.get_frequency():
        raise ValueError('source and display series must share the supplied input')
    bars = cd.kline_processor.klines
    if not bars or not display_bar_closed_at:
        raise ValueError('source snapshot requires bars')
    if (display_bar_closed_at[-1] != int(bars[-1].date.timestamp())
            or any(a >= b for a, b in zip(display_bar_closed_at, display_bar_closed_at[1:]))):
        raise ValueError('display source coordinates do not match the input')
    # 在同一把计算锁内读取结构与时钟，避免混入下一次行情更新。
    source = cd.structure_analysis()
    engine = cd.source_engine_id
    engine_revision = cd.source_engine
    source_attrs = getattr(cd, '_source_frame_attrs', {})
    clock = source.clock
    cutoff = int(cd._strict_as_of().timestamp())
    basis = cd._strict_price_basis_revision()
    quantum = cd._strict_price_quantum()
    centers = []
    for pivot in source.center_result.centers:
        certificate = source.center_result.certificate_by_native_id.get(pivot.get('id'))
        key = stable_structure_id(CENTER_VIEW_ID_NAMESPACE, cd.get_code(), interval, basis,
                                  1, pivot.get('id'), pivot['startTime'],
                                  pivot['zd'], pivot['zg'], pivot.get('birthTime'))
        certificate_fields = {}
        certificate_payload = None
        if certificate is not None:
            certificate_payload = strict_center_to_chart_dict(certificate)
            certificate_fields = _with_prices(certificate_payload, quantum)
            key = certificate.center_id
        item = dict(
            schema='chanlun-segment-center', render_kind='segment_center',
            center_id=key, native_id=pivot.get('id'), native_level=1,
            structural_level=0, price_basis_revision=basis,
            available_at=cutoff, tradable=False, open=bool(pivot.get('open')),
            point_center=pivot['zd'] == pivot['zg'],
            state='forming' if pivot.get('open') else 'closed',
            native=deepcopy(pivot),
            points=[{'time': clock.epoch(pivot['startTime']), 'price': pivot['zg']},
                    {'time': clock.epoch(pivot['endTime']), 'price': pivot['zd']}],
        )
        # 兼容性证明字段仅属于附加项目信号策略。原生几何、标签、开盘/出生及原始结果始终优先；证书永远不能替代原生中枢。
        item = {**certificate_fields, **item,
                'certificate_fields_scope': 'project_signal_policy' if certificate_fields else None,
                'signal_certificate': certificate_payload,
                'signal_certificate_state': ('confirmed' if certificate is not None else
                    'pending' if pivot.get('id') in source.center_result.pending_native_ids
                    else 'unavailable')}
        item['formation_rule'] = pivot['formation_rule']
        item['render_id'] = stable_structure_id('segment-center-render', key, pivot)
        centers.append(item)
    level = dict(structural_level=0, native_level=1, label='L1',
                 origin='segment_decomposition', centers=centers, points=[])
    if not source.levels:
        level['level_present'] = False
    levels = [level]

    points = []
    semantic_checks = {}
    signal_error = None
    signal_complete = not source.center_result.certificate_errors
    signal_status = 'ready' if signal_complete else 'partial' if source.center_result.signal_centers else 'unavailable'
    if not include_signals:
        # 短但完整的列表历史可以描述几何形态，而不必声称有MACD历史、买卖点或交易准入。
        signal_complete = False
        signal_status = 'background_only'
        signal_error = 'background_geometry_only'
    elif signal_status != 'unavailable':
        from chanlun.core.points import build_third_class_points
        try:
            strength = cd.structure_strength()
            points = [_with_prices(p, quantum)
                      for run in source.center_result.certificate_runs
                      for p in build_third_class_points(source.units, run, as_of=source.cutoff) if p['available_at'] <= cutoff]
            from chanlun.core.points import admit_source_points
            from chanlun.core.points import build_source_turn_points
            points.extend(_with_prices(p, quantum)
                          for p in build_source_turn_points(source, strength) if p['available_at'] <= cutoff)
            points, semantic_checks = admit_source_points(points, source)
            if not signal_complete:
                signal_error = 'source_center_signal_certificate_partial'
        except (ValueError, ArithmeticError, AttributeError) as exc:
            signal_complete = False
            signal_error = type(exc).__name__
            signal_status = 'unavailable'
            points = []
    else:
        signal_error = 'source_center_signal_certificate_unavailable'
    for point in points:
        point['signal_certificate_center_id'] = point['center_id']
        point['calculation_source'] = 'project_signal_policy_on_shared_pen_segments'
    points.sort(key=lambda p: (p['available_at'], p['point_id']))
    levels[0]['points'] = points
    source_l1 = next((value for value in source.raw['overlays']['levels'] if value['level'] == 1), {})
    unresolved_members = list(source_l1.get('unprocessed_unit_ids', ()))
    revision = stable_structure_id('chanlun-structure-chart', engine_revision,
                                   cd.get_code(), interval, basis, cutoff, source.raw, points,
                                   signal_complete, signal_error, source.center_result.certificate_errors,
                                    source_attrs, source.request_sha256, levels)
    snapshot = dict(
        schema='chanlun-chart-structure', analysis_scope='native_centers',
        source_engine=engine, source_engine_revision=engine_revision,
        source_input_sha256=source.request_sha256,
        native_result=deepcopy(source.raw),
        source_timezone=str(clock.zone),
        source_causal_evidence=dict(
            schema='source-causal-clocks-v1',
            segments={u.unit_id: int(u.confirmed_at.timestamp()) for u in source.units if u.locked},
            pivots=source.pivot_evidence(),
            pivot_bodies={key: clock.epoch(value) for key, value in source.pivot_body_known_at.items()},
            canonical_material=deepcopy(source.canonical_material),
        ),
        native_member_policy=dict(source_frequency=interval, member_basis='confirmed_shared_pen_segments',
                                  center_formation='selected_five_role',
                                  minimum_establishment_segments=5),
        center_processing=dict(complete=not unresolved_members,
                               reason='independent_successor_not_yet_proven' if unresolved_members else None,
                               unprocessed_unit_ids=unresolved_members, affected_center_id=None),
        symbol=cd.get_code(), source_frequency=interval,
        display_frequency=interval, source_closed_at=cutoff,
        price_basis_revision=basis, structure_price_quantum=format(quantum.normalize(), 'f'),
        strict_config_revision=cd._strict_config_revision(), structure_revision=revision,
        snapshot_revision=revision, render_revision=revision, levels=levels,
        signal_policy_complete=signal_complete, signal_policy_error=signal_error,
        signal_policy_status=signal_status, signal_certificate_policy=SHARED_CERTIFICATE_POLICY,
        signal_semantic_checks=semantic_checks,
        signal_certificate_status=dict(
            required_centers=len(source.center_result.centers),
            qualified_centers=len(source.center_result.certificate_by_native_id),
            pending_centers=len(source.center_result.pending_native_ids),
            continuous_runs=len(source.center_result.certificate_runs),
            reasons=list(source.center_result.certificate_errors)),
        segment_construction=cd.get_segment_construction_state(),
        formal_point_issued=bool(points), tradable=bool(points),
    )
    snapshot['source_market'] = cd.market
    snapshot['unconfirmed_segment_tail'] = [dict(
        start_time=int(line.start.k.date.timestamp()), end_time=int(line.end.k.date.timestamp()),
        start_value=line.start.val, end_value=line.end.val, forming=True,
    ) for line in cd.xd_calculator.xds if not line.is_done()]
    if interval == '1m':
        try:
            snapshot['screening_strokes'] = source.stroke_evidence()
        except (ValueError, ArithmeticError) as exc:
            # 可选的更细证据不能压制权威图表。
            # 失败的比较结果仍然未知，并不能被确认为阴性。
            snapshot['screening_strokes'] = []
            snapshot['interval_stroke_error'] = f'source_stroke_evidence_unavailable:{type(exc).__name__}'
    # 合约获取合同是证据。仅保留提供的元数据；不要从供应商名称中重建旧的缺失合同。
    for field in ('source_time_contract', 'source_auxiliary_events'):
        if field in source_attrs:
            snapshot[field] = deepcopy(source_attrs[field])
    from chanlun.core.centers import validate_segment_core_snapshot
    validate_segment_core_snapshot(snapshot, source_units=source.units)
    return with_point_exit_plans(snapshot, native_source_valid={p['point_id']: True for p in points})
