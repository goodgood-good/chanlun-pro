"""依据当前及历史结构成员核验中枢、点位预览和冻结证据。"""

from __future__ import annotations

import math
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from chanlun.core import STRUCTURE_ENGINE
from chanlun.core.centers import (
    _GEOMETRY_STOP_ERRORS, _supersede_center, advance_center, establish_three_core_segment_center,
    validate_unit_sequence,
)
from chanlun.core.macd_htf import contraction_source_valid
from chanlun.core.types.structure import (
    CenterState, ConstituentUnit, SourceKind, TrendCenter, center_core_interval, return_outside_core,
    stable_structure_id,
)


_POINT_PREVIEW_ID_NAMESPACE = 'native_point_unconfirmed_v2'
PREVIEW_AUDIT = ('cold_rebuild', 'closed_bar_replay')


def preview_codes(point, trigger='closed_local_turn'):
    names = {'completed_third_class_departure':'forming_third_class_departure',
             'raw_htf_histogram_area_decay':'provisional_macd_area_margin',
             'first_complete_retest_held':'first_unfinished_retest_held',
             'first_complete_return_held_core':'first_unfinished_return_holds_core'}
    return [names.get(code,code) for code in point['evidence_codes']] + [trigger,'conditional_point_preview']


def point_preview_id(key):
    return stable_structure_id(_POINT_PREVIEW_ID_NAMESPACE, key)


def is_point_preview(point):
    key = point.get('preview_key')
    return (isinstance(key, str) and bool(key) and point.get('point_id') == point_preview_id(key)
            and point.get('rule_basis', _POINT_PREVIEW_ID_NAMESPACE) == _POINT_PREVIEW_ID_NAMESPACE
            and point.get('status') == 'approaching'
            and point.get('formal_point_issued') is False and point.get('confirmed_at') is None)


def preview_source_valid(snapshot, point, centers, units):
    """检查条件证明而不改变冻结的真实结构。"""
    from chanlun.screening.rules import _native_center_signal_source_valid
    try:
        if not is_point_preview(point) or not units or snapshot.get('segment_construction',{}).get('status') == 'unresolved':
            return False
        index = next((i for i, unit in enumerate(units) if unit.get('locked') is False), None)
        if index is None:
            return False
        tail, cutoff = units[index], snapshot['source_closed_at']
        if (tail.get('locked') is not False or tail.get('confirmed_at') is not None
                or tail['unit_id'] != point['anchor_unit_id'] or tail['start_time'] != point['terminal_start_at']
                or tail['end_time'] != point['terminal_end_at'] or point['available_at'] != cutoff
                or any(unit.get('locked') is not True for unit in units[:index])
                or any(unit.get('locked') is not False or unit.get('forming') is not True for unit in units[index+1:])
                or point.get('missing_conditions') != ['unfinished_segment_lock']):
            return False
        proof = point['preview_projection']
        formal, owner = proof['point'], proof['center']
        original = centers[point['center_id']]
        immutable = ('center_id','price_basis_revision','core','entry_unit_id','core_unit_ids',
                     'establishment_leave_unit_id','view_id','view_available_at')
        if any(owner.get(key) != original.get(key) for key in immutable):
            return False
        changed = {'point_id','render_kind','status','strict_status','rule_basis','evidence_version','member_basis',
                   'formal_point_issued','tradable','confirmed_at','available_at','missing_conditions',
                   'terminal_start_at','terminal_end_at','preview_witness','preview_projection',
                   'render_id','points','anchor_price','invalidation_price','center_zd_price','center_zg_price','evidence_codes'}
        if any(point.get(key) != value for key,value in formal.items() if key not in changed):
            return False
        witness=point['preview_witness']
        trigger=witness.get('preview_trigger','closed_local_turn')
        if trigger not in {'closed_local_turn','macd_first_contraction'} or point.get('evidence_codes') != preview_codes(formal,trigger):
            return False
        expected_key = stable_structure_id('native-point-lifecycle-v1', point['price_basis_revision'],
            point['point_type'],point['center_id'],tail['start_time'],
            tuple(key for key in point['related_unit_ids'] if key != tail['unit_id']),point.get('parent_point_id'))
        if point.get('preview_key') != expected_key or point['point_id'] != point_preview_id(expected_key):
            return False
        if formal.get('confirmed_at') != cutoff or formal.get('status') != 'confirmed' or formal.get('formal_point_issued') is not True:
            return False
        times,prices=witness.get('turn_times',[]),witness.get('turn_prices',[])
        turn_valid = (len(times)==len(prices)==3 and times[0]<times[1]<times[2]<=cutoff
                      and times[1]==tail['end_time'] and all(math.isfinite(value) for value in prices)
                      and (prices[1]>max(prices[0],prices[2]) if tail['direction']=='up' else prices[1]<min(prices[0],prices[2])))
        if trigger == 'macd_first_contraction':
            if not contraction_source_valid(witness,tail['start_time'],cutoff):
                return False
        elif not turn_valid:
            return False
        if times and not turn_valid:
            return False
        if point['point_type'].startswith('1'):
            a,c=witness['macd_area_a'],witness['macd_area_c']
            momentum=witness['momentum_values']
            factor = 2 if tail.get('forming') or not turn_valid else 1
            if (witness.get('estimate_factor') != factor
                    or not all(math.isfinite(value) for value in (a,c,*momentum)) or not 0<factor*c<a
                    or (trigger == 'closed_local_turn' and (len(momentum)!=3 or not momentum[0]>momentum[1]>momentum[2]>=0))
                    or (trigger == 'macd_first_contraction' and witness.get('estimated_area_c') != factor*c)):
                return False
        virtual_units = [*units[:index],{**tail,'locked':True,'forming':False,'confirmed_at':cutoff,'available_at':cutoff},*units[index+1:]]
        virtual_centers = {**centers,owner['center_id']:owner}
        # 仅读取冻结证据，共用未更改的行情与指标。
        level = {**snapshot['levels'][0], 'centers':list(virtual_centers.values()),
                 'points':[p for p in snapshot['levels'][0]['points'] if p.get('status')=='confirmed']+[formal]}
        virtual = {**snapshot,'screening_segments':virtual_units,'levels':[level,*snapshot['levels'][1:]]}
        return _native_center_signal_source_valid(virtual, formal, virtual_centers, virtual_units)
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
        return False


ARCHIVED_THREE_CORE_ENGINE = 'chanlun-local-lessons-v1'


def source_center_source_valid(snapshot, center, units, known_at):
    from chanlun.cl_utils.strict_chart import strict_center_to_chart_dict, _with_prices
    from chanlun.core.structure_analysis import MarketClock
    from chanlun.core.centers import SHARED_CERTIFICATE_POLICY, source_pivot_certificate
    from chanlun.core.structure_analysis import native_pivot_body_key
    from chanlun.core.centers import FORMAL_SEGMENT_POLICY

    if (snapshot.get('source_engine') != STRUCTURE_ENGINE or snapshot.get('signal_certificate_policy') != SHARED_CERTIFICATE_POLICY
            or type(known_at) is not int or center.get('formation_rule') != 'five_role'):
        return False
    try:
        def moment(value):
            if type(value) is not int:
                raise ValueError('source clock must be an integer')
            return datetime.fromtimestamp(value, timezone.utc)

        zone = ZoneInfo(snapshot['source_timezone'])
        clock = MarketClock(zone)
        quantum = Decimal(snapshot['structure_price_quantum'])
        native_cuts = snapshot['native_result']['overlays']['segments']
        if len(native_cuts) != len(units) + 1:
            return False
        causal = snapshot['source_causal_evidence']
        minimum_policy = (center.get('native') or {}).get('formation_policy') == FORMAL_SEGMENT_POLICY
        if causal.get('schema') != 'source-causal-clocks-v1':
            return False
        from chanlun.core.segment_evidence import validated_snapshot_units
        canonical = validated_snapshot_units(snapshot, units.values())
        source = []
        for index, unit in enumerate(units.values()):
            if (unit.get('source_kind') != 'segment' or unit.get('structural_level') != 0
                    or unit.get('price_basis_revision') != snapshot['price_basis_revision']
                    or type(unit.get('locked')) is not bool or type(unit.get('forming')) is not bool
                    or unit['forming'] == unit['locked']):
                return False
            if (unit['locked'] is True and causal['segments'].get(unit['unit_id']) != unit['confirmed_at']
                    or unit['locked'] is not True and unit['unit_id'] in causal['segments']):
                return False
            start, end = moment(unit['start_time']), moment(unit['end_time'])
            for date in (start, end):
                clock.observed[clock.encode(date)] = date
            left, right = native_cuts[index:index + 2]
            a, b = (Decimal(str(cut['value'])) / quantum for cut in (left, right))
            if (a != a.to_integral_value() or b != b.to_integral_value()
                    or clock.encode(start) != left['time'] or clock.encode(end) != right['time']):
                return False
            a, b = int(a), int(b)
            if (unit['start_tick'], unit['end_tick']) != (a, b) or right.get('provisional') is not False:
                return False
            from dataclasses import replace
            rebuilt_unit = canonical[index]
            if not minimum_policy and rebuilt_unit.available_at > moment(known_at):
                rebuilt_unit = replace(rebuilt_unit, locked=False, forming=True,
                                       confirmed_at=None, formed_at=None)
            source.append(rebuilt_unit)
        view_at = center.get('view_available_at')
        if type(view_at) is not int or view_at > known_at:
            return False
        pivot = center['native']
        if pivot['id'] != center.get('native_id'):
            return False
        native_levels = snapshot['native_result']['overlays']['levels']
        native_pivots = next(level['pivots'] for level in native_levels if level['level'] == 1)
        matching = [record for record in native_pivots if record.get('id') == pivot['id']]
        if matching != [pivot]:
            return False
        witness = causal['pivots'].get(pivot['id'])
        shape = native_pivot_body_key(pivot, native_cuts)
        if (not isinstance(witness, dict) or witness.get('core_unit_ids') != center.get('core_unit_ids')
                or type(witness.get('known_at')) is not int
                or type(witness.get('body_known_at')) is not int
                or witness.get('body_shape_sha256') != shape
                or causal.get('pivot_bodies', {}).get(shape) != witness['body_known_at']
                or view_at != max(witness['known_at'], witness['body_known_at'])):
            return False
        if minimum_policy:
            # 检查当前完整证书与当前标准材料的一致性，但仅在当时实际可获得的核心/主体事实基础上承认更早的点。后续生命周期事实由每个点自身的证明单独按时间门控。
            formation = (() if canonical is None else canonical[pivot['entry_index']:pivot['establishment_end']])
            if canonical is None or len(formation) != 5 or any(u.available_at > moment(known_at)
                    for u in (*formation, *canonical[pivot['start']:pivot['end']])):
                return False
            if (witness['known_at'] < max(int(u.available_at.timestamp()) for u in formation)
                    or witness['body_known_at'] < max(int(u.available_at.timestamp())
                    for u in canonical[pivot['start']:pivot['end']])):
                return False
        rebuilt = source_pivot_certificate(
            pivot, tuple(source), quantum, clock.decode, known_at=moment(view_at),
            material_cuts=native_cuts,
        )
        expected = strict_center_to_chart_dict(rebuilt)
        recorded = center.get('signal_certificate')
        if not isinstance(recorded, dict) or any(key not in recorded or recorded[key] != value
                                                 for key, value in expected.items()):
            return False
        # 图层单独保存几何极值，其余展开字段必须与重新核验的证书一致。
        presentation = {'schema', 'render_kind', 'render_id', 'state', 'tradable', 'points', 'available_at'}
        projected = _with_prices(deepcopy(expected), quantum)
        return all(center.get(key) == value for key, value in projected.items() if key not in presentation)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError, StopIteration):
        return False


def _validate_archived_center_chain(centers):
    """核对旧中枢的接续、时间顺序与核心区间。"""
    if len({center.center_id for center in centers}) != len(centers):
        raise ValueError("center level identities must be unique")
    for index, center in enumerate(centers):
        if center.state not in (CenterState.SUPERSEDED,):
            continue
        if index + 1 >= len(centers):
            raise ValueError("superseded center requires its successor snapshot")
        successor = centers[index + 1]
        if center.superseded_by_center_id != successor.center_id:
            raise ValueError(
                "superseded center must reference the immediate successor"
            )
        if center.superseded_at != successor.established_at:
            raise ValueError("supersession time must equal successor establishment")
        boundary_unit = (
            center.supersession_bridge_units[-1]
            if center.supersession_bridge_units
            else max((*center.body_units, *center.excursion_units), key=lambda unit: unit.market_end)
        )
        if successor.formation_rule == "three_core":
            if not center.supersession_bridge_units and boundary_unit not in center.excursion_units:
                raise ValueError(
                    "three-core successor requires a connecting lower unit"
                )
        elif successor.entry_unit != boundary_unit:
            raise ValueError(
                "successor entry must equal the supersession boundary unit"
            )
        if boundary_unit.end_tick != successor.body_units[0].start_tick:
            raise ValueError("supersession boundary prices must connect")
        if successor.body_units[0].market_start != boundary_unit.market_end:
            raise ValueError("supersession boundary market endpoints must connect")
        cores_overlap = not (
            successor.zd_tick > center.zg_tick or successor.zg_tick < center.zd_tick
        )
        if cores_overlap and center.state is CenterState.SUPERSEDED:
            raise ValueError(
                "successor center core must stay outside the superseded core"
            )
    ongoing = [
        center for center in centers if center.state is CenterState.ONGOING
    ]
    if len(ongoing) > 1 or (ongoing and centers[-1] is not ongoing[0]):
        raise ValueError("only the terminal center may remain ongoing")


def archived_three_core_centers(
    units: tuple[ConstituentUnit, ...], structural_level: int,
) -> tuple[TrendCenter, ...]:
    """按冻结时已锁定的线段重建旧三段核心，用于核对历史中枢及其接续。"""
    formal = tuple(units)
    validate_unit_sequence(formal, structural_level, SourceKind.SEGMENT)
    if any(not unit.locked for unit in formal):
        raise ValueError("历史中枢复核需要已锁定的线段")
    offsets = {unit.unit_id: index for index, unit in enumerate(formal)}
    centers: list[TrendCenter] = []
    cursor = 0
    while cursor + 3 <= len(formal):
        center = establish_three_core_segment_center(
            formal[cursor:cursor + 3], structural_level,
        )
        if center is None:
            cursor += 1
            continue
        next_offset = cursor + 3
        geometry_stop_at = None
        while next_offset < len(formal):
            try:
                center = advance_center(center, formal[next_offset])
            except ValueError as exc:
                if str(exc) not in _GEOMETRY_STOP_ERRORS:
                    raise
                geometry_stop_at = next_offset
                break

            if center.state is CenterState.COMPLETED:
                break
            next_offset += 1

        successor_start = None
        if center.state is CenterState.ONGOING and geometry_stop_at is not None:
            body_end = offsets[center.body_units[-1].unit_id]
            for start in range(
                max(geometry_stop_at, body_end + 2), len(formal) - 2
            ):
                successor = establish_three_core_segment_center(
                    formal[start:start + 3], structural_level,
                )
                if successor is None or not (
                    successor.zd_tick > center.zg_tick
                    or successor.zg_tick < center.zd_tick
                ):
                    continue
                bridge = (
                    *((center.pending_leave_unit,) if center.pending_leave_unit is not None else ()),
                    *formal[geometry_stop_at:start],
                )
                center = _supersede_center(center, successor, bridge)

                successor_start = start
                break

        centers.append(center)
        if center.state is CenterState.COMPLETED:
            cursor = max(cursor + 1, next_offset)
            continue
        if center.state is CenterState.SUPERSEDED:
            if successor_start is None:
                raise ValueError("superseded center requires a successor offset")
            cursor = successor_start
            continue
        break

    _validate_archived_center_chain(centers)
    return tuple(centers)


def archived_three_core_source_valid(snapshot, center, units, known_at):
    from chanlun.cl_utils.strict_chart import strict_center_to_chart_dict
    if (snapshot.get('source_engine') != ARCHIVED_THREE_CORE_ENGINE
            or center.get('formation_rule') != 'three_core'
            or type(known_at) is not int):
        return False
    def moment(value):
        if type(value) is not int:
            raise ValueError('saved source clock must be an integer')
        return datetime.fromtimestamp(value, timezone.utc)
    try:
        source = []
        for unit in units.values():
            if not unit['locked'] or unit['available_at'] > known_at:
                break
            if (unit.get('source_kind') != 'segment' or unit.get('structural_level') != 0
                    or unit.get('price_basis_revision') != snapshot['price_basis_revision']):
                return False
            source.append(ConstituentUnit(
                unit_id=unit['unit_id'], source_kind=SourceKind.SEGMENT, structural_level=0,
                price_basis_revision=unit['price_basis_revision'], direction=unit['direction'],
                start_tick=unit['start_tick'], end_tick=unit['end_tick'],
                low_tick=unit['low_tick'], high_tick=unit['high_tick'],
                market_start=moment(unit['start_time']), market_end=moment(unit['end_time']),
                confirmed_at=moment(unit['confirmed_at']), available_at=moment(unit['available_at']),
                locked=True, forming=False, child_ids=(),
            ))
        centers = archived_three_core_centers(tuple(source), 0)
        rebuilt = next((c for c in centers if c.center_id == center.get('center_id')), None)
        if rebuilt is None:
            return False
        expected = strict_center_to_chart_dict(rebuilt)
        keys = ('center_id', 'formation_rule', 'core_unit_ids', 'body_unit_ids',
                'completion_leave_unit_id', 'completion_return_unit_id', 'established_at',
                'completed_at', 'third_class_confirmed', 'center_end_available_at',
                'completion_direction', 'source_kind', 'structural_level')
        return (all(expected.get(k) == center.get(k) for k in keys)
                and all(expected['core'][k] == center['core'][k] for k in ('zd_tick', 'zg_tick'))
                and all(expected['envelope'][k] == center['envelope'][k] for k in ('dd_tick', 'gg_tick')))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return False


def _native_center_view_source_valid(snapshot, center, units, positions, known_at):
    """将操作视图绑定到其独立完成的源返回。"""
    view_id, selected_at = center.get("view_id"), center.get("view_available_at")
    if view_id is None:
        return selected_at is None
    try:
        records = [item for item in snapshot.get("center_view_selections", ()) if item["view_id"] == view_id]
        if len(records) != 1:
            return False
        record = records[0]
        if (record["policy"] != "completed_inner_five_role_view_v1"
                or record.get("formation_rule") != "five_role" or type(selected_at) is not int
                or selected_at != record["available_at"] or selected_at > known_at):
            return False
        original = [units[key] for key in record["original_core_unit_ids"]]
        core = [units[key] for key in record["selected_core_unit_ids"]]
        original_roles = [units[key] for key in record["original_establishment_unit_ids"]]
        roles = [units[key] for key in record["selected_establishment_unit_ids"]]
        leave, ret = units[record["leave_unit_id"]], units[record["return_unit_id"]]
        if len(original) != 3 or len(core) != 3 or len(original_roles) != 5 or len(roles) != 5:
            return False
        if original_roles[1:4] != original or roles[1:4] != core:
            return False
        if (original_roles[0]["unit_id"] != record["original_entry_unit_id"]
                or original_roles[4]["unit_id"] != record["original_establishment_leave_unit_id"]
                or roles[0]["unit_id"] != record["selected_entry_unit_id"]
                or roles[4]["unit_id"] != record["selected_establishment_leave_unit_id"]):
            return False
        for seed in (original_roles, roles):
            if any(positions[b["unit_id"]] != positions[a["unit_id"]] + 1 for a, b in zip(seed, seed[1:])):
                return False
            if max(u["low_tick"] for u in seed) > min(u["high_tick"] for u in seed):
                return False
            if any(a["direction"] == b["direction"] or a["end_time"] != b["start_time"]
                   or a["end_tick"] != b["start_tick"] for a, b in zip(seed, seed[1:])):
                return False
        start = positions[roles[0]["unit_id"]]
        original_end = positions[original[-1]["unit_id"]]
        if start < original_end or set(record["original_core_unit_ids"]) & set(record["selected_core_unit_ids"]):
            return False
        connection_ids = tuple(list(units)[original_end:start + 1])
        if tuple(record.get("connection_unit_ids", ())) != connection_ids:
            return False
        shared_entry = (roles[0]["unit_id"],) if roles[0]["unit_id"] in record["original_core_unit_ids"] else ()
        if tuple(record.get("shared_original_entry_unit_ids", ())) != shared_entry:
            return False
        original_zd, original_zg = center_core_interval(original, source_kind='segment')
        zd, zg = center_core_interval(core, source_kind='segment')
        if ((original_zd, original_zg) != (record["original_zd_tick"], record["original_zg_tick"])
                or not original_zd < zd <= zg < original_zg):
            return False
        if (record.get("selected_five_overlap_low_tick"), record.get("selected_five_overlap_high_tick")) != (
                max(u["low_tick"] for u in roles), min(u["high_tick"] for u in roles)):
            return False
        for seed, low, high in ((original_roles, original_zd, original_zg), (roles, zd, zg)):
            if not (seed[4]["end_tick"] > high if seed[4]["direction"] == "up" else seed[4]["end_tick"] < low):
                return False
        from chanlun.core.types.structure import build_center_id, stable_structure_id
        def identity(seed, low, high):
            return build_center_id(price_basis_revision=snapshot["price_basis_revision"], structural_level=0,
                source_kind="segment", entry_unit_id=seed[0]["unit_id"], initial_unit_ids=tuple(u["unit_id"] for u in seed[1:4]),
                establishment_leave_unit_id=seed[4]["unit_id"], zd_tick=low, zg_tick=high, formation_rule="five_role")
        if (record["original_center_id"] != identity(original_roles, original_zd, original_zg)
                or record["selected_center_id"] != identity(roles, zd, zg)
                or view_id != stable_structure_id(record["policy"], snapshot["price_basis_revision"], 0,
                    record["original_center_id"], record["selected_center_id"], leave["unit_id"], ret["unit_id"])):
            return False
        evidence = (*original_roles, *(units[key] for key in connection_ids), *roles, leave, ret)
        return bool(
            all(_causally_locked_role(u, selected_at) and u.get("source_kind") == "segment"
                and u.get("structural_level") == 0 and u.get("price_basis_revision") == snapshot["price_basis_revision"]
                for u in evidence)
            and positions[leave["unit_id"]] > positions[core[-1]["unit_id"]]
            and positions[ret["unit_id"]] == positions[leave["unit_id"]] + 1
            and leave["end_time"] == ret["start_time"] and leave["end_tick"] == ret["start_tick"]
            and leave["direction"] != ret["direction"]
            and max(leave["low_tick"], zd) <= min(leave["high_tick"], zg)
            and (leave["end_tick"] > zg if leave["direction"] == "up" else leave["end_tick"] < zd)
            and return_outside_core(direction=leave["direction"], low_tick=ret["low_tick"],
                                    high_tick=ret["high_tick"], zd_tick=zd, zg_tick=zg)
        )
    except (KeyError, TypeError, ValueError, IndexError):
        return False


def _native_center_body_source_valid(snapshot, center, unit_by_id, unit_position, known_at):
    """检查整个冻结中枢，包括其不可变三段核心。"""
    if snapshot.get('source_engine') == STRUCTURE_ENGINE and snapshot.get('signal_certificate_policy'):
        return source_center_source_valid(snapshot, center, unit_by_id, known_at)
    if snapshot.get('source_engine') == ARCHIVED_THREE_CORE_ENGINE:
        return archived_three_core_source_valid(snapshot, center, unit_by_id, known_at)
    try:
        if center.get("processing_complete") is False or center.get("formation_rule") != "five_role":
            return False
        if not _native_center_view_source_valid(snapshot, center, unit_by_id, unit_position, known_at):
            return False
        core_ids = center["core_unit_ids"]
        body_ids = center["body_unit_ids"]
        if (len(core_ids) != 3 or len(set(core_ids)) != 3 or body_ids[:3] != core_ids
                or len(set(body_ids)) != len(body_ids)):
            return False
        external_ids = {center.get(key) for key in (
            "entry_unit_id", "completion_leave_unit_id", "completion_return_unit_id"
        ) if center.get(key) is not None}
        if (set(body_ids) & external_ids
                or any(unit_position[left] >= unit_position[right]
                       for left, right in zip(body_ids, body_ids[1:]))):
            return False
        role_ids = [center["entry_unit_id"], *core_ids, center["establishment_leave_unit_id"]]
        roles = center["establishment_segments"]
        if (len(roles) != 5 or len(set(role_ids)) != 5 or [role["unit_id"] for role in roles] != role_ids
                or max(role["low_tick"] for role in roles) > min(role["high_tick"] for role in roles)):
            return False
        excursion_ids = center.get("excursion_unit_ids", ())
        if (len(set(excursion_ids)) != len(excursion_ids)
                or set(excursion_ids) & (set(body_ids) | external_ids)):
            return False
        identities = set((*role_ids, *body_ids, *center.get("failed_departure_unit_ids", ()), *excursion_ids,
                          *center.get("supersession_bridge_unit_ids", ())))
        identities.update(center.get(field) for field in (
            "completion_leave_unit_id", "completion_return_unit_id", "pending_leave_unit_id"
        ) if center.get(field) is not None)
        positions = sorted(unit_position[identity] for identity in identities)
        if positions != list(range(positions[0], positions[-1] + 1)):
            return False
        chain = list(unit_by_id.values())[positions[0]:positions[-1] + 1]
        if any(
            not _causally_locked_role(unit, known_at)
            or unit.get("source_kind") != "segment" or unit.get("structural_level") != 0
            or unit.get("price_basis_revision") != snapshot.get("price_basis_revision")
            for unit in chain
        ):
            return False
        if any(left["end_time"] != right["start_time"]
               or left["end_tick"] != right["start_tick"]
               or left["direction"] == right["direction"]
               for left, right in zip(chain, chain[1:])):
            return False
        if any(unit_position[right] != unit_position[left] + 1
               for left, right in zip(role_ids, role_ids[1:])):
            return False
        audit_fields = ("direction", "start_time", "end_time", "start_tick", "end_tick",
                        "low_tick", "high_tick", "locked", "forming", "confirmed_at", "available_at")
        if any(any(role.get(key) != unit_by_id[role["unit_id"]].get(key) for key in audit_fields)
               for role in roles):
            return False
        core = [unit_by_id[identity] for identity in core_ids]
        body = [unit_by_id[identity] for identity in body_ids]
        excursions = [unit_by_id[identity] for identity in excursion_ids]
        if any(max(unit["low_tick"], center["core"]["zd_tick"])
               <= min(unit["high_tick"], center["core"]["zg_tick"]) for unit in excursions):
            return False
        envelope_units = [*body, *excursions, *(unit_by_id[identity] for identity in center.get("failed_departure_unit_ids", ()))]
        return bool(
            (center["core"]["zd_tick"], center["core"]["zg_tick"])
            == center_core_interval(core, source_kind='segment')
            and center["core"]["zd_tick"] <= center["core"]["zg_tick"]
            and (roles[-1]["end_tick"] > center["core"]["zg_tick"]
                 if roles[-1]["direction"] == "up" else roles[-1]["end_tick"] < center["core"]["zd_tick"])
            and all(max(unit["low_tick"], center["core"]["zd_tick"])
                    <= min(unit["high_tick"], center["core"]["zg_tick"]) for unit in body)
            and (center["envelope"]["dd_tick"], center["envelope"]["gg_tick"])
            == (min(unit["low_tick"] for unit in envelope_units), max(unit["high_tick"] for unit in envelope_units))
            and center.get("established_at") == roles[-1]["confirmed_at"]
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def _native_comparison_entry_id(center, units, by_id, positions, direction):
    """镜像 center_entry_comparison_leg 无需分配额外核心角色。"""
    if center.get("formation_rule") != "three_core":
        return center.get("entry_unit_id")
    core_ids = center.get("core_unit_ids") or ()
    first = by_id.get(core_ids[0]) if core_ids else None
    if first is None:
        return None
    if first["direction"] == direction:
        return first["unit_id"]
    offset = positions.get(first["unit_id"], -1)
    return units[offset - 1]["unit_id"] if offset > 0 else None


def _valid_center_roles(center, point):
    try:
        return _valid_center_roles_checked(center, point)
    except (AttributeError, KeyError, TypeError, ValueError):
        # 已保存或外部提供的快照可能缺少角色字段。缺少该字段的候选对象将被排除，但这并不表示筛选过程出现了故障。
        return False


def _causally_locked_role(unit, available_at):
    if not isinstance(unit, dict) or type(available_at) is not int:
        return False
    clocks = tuple(unit.get(key) for key in (
        "start_time", "end_time", "confirmed_at", "available_at"
    ))
    return (all(type(clock) is int for clock in clocks)
            and clocks[0] < clocks[1] <= clocks[2] <= clocks[3] <= available_at
            and unit.get("locked") is True and unit.get("forming") is False)


def _valid_center_roles_checked(center, point):
    if center.get("formation_rule") == "three_core":
        return _valid_three_core_roles(center, point)
    if center.get("formation_rule") not in (None, "five_role"):
        return False
    roles = center.get("establishment_segments", [])
    if len(roles) != 5 or len({r["unit_id"] for r in roles}) != 5:
        return False
    available_at = point.get("available_at")
    if (any(not _causally_locked_role(role, available_at) for role in roles)
            or [r["unit_id"] for r in roles[1:4]] != center["core_unit_ids"]
            or roles[0]["unit_id"] != center["entry_unit_id"]
            or roles[-1]["unit_id"] != center["establishment_leave_unit_id"]):
        return False
    if any(a["end_time"] != b["start_time"] or a["end_tick"] != b["start_tick"]
           or a["direction"] == b["direction"] for a, b in zip(roles, roles[1:])):
        return False
    zd, zg = center_core_interval(roles[1:4], source_kind='segment')
    if (zd > zg or zd != center["core"]["zd_tick"] or zg != center["core"]["zg_tick"]
            or any(max(r["low_tick"], zd) > min(r["high_tick"], zg) for r in (roles[0], roles[-1]))):
        return False
    ret = center.get("completion_return_segment")
    leave = center.get("lifecycle_leaving_segment")
    buy = point["side"] == "buy"
    return bool(_causally_locked_role(leave, available_at)
                and _causally_locked_role(ret, available_at)
                and type(point.get("confirmed_at")) is int
                and ret["confirmed_at"] <= point["confirmed_at"] <= available_at
                and leave["unit_id"] not in {r["unit_id"] for r in roles}
                and ret["unit_id"] not in {r["unit_id"] for r in roles}
                and ret["unit_id"] != leave["unit_id"]
                and leave["direction"] == ("up" if buy else "down")
                and ret["direction"] == ("down" if buy else "up")
                and roles[-1]["end_time"] == leave["start_time"]
                and leave["end_time"] == ret["start_time"]
                and leave["end_tick"] == ret["start_tick"]
                and ret["unit_id"] == point["anchor_unit_id"]
                and ret["start_time"] <= point.get("anchor_at", -1) <= ret["end_time"]
                and point.get("anchor_tick") == (ret["low_tick"] if buy else ret["high_tick"])
                and return_outside_core(direction="up" if buy else "down",
                                        low_tick=ret["low_tick"], high_tick=ret["high_tick"],
                                        zd_tick=zd, zg_tick=zg))


def _valid_three_core_roles(center, point):
    """检查源级形态及独立确认的进入/离开。"""
    roles = center.get("establishment_segments", [])
    role_ids = [role.get("unit_id") for role in roles]
    available_at = point.get("available_at")

    def causally_locked(unit):
        return _causally_locked_role(unit, available_at)

    if (
        len(roles) != 3
        or len(set(role_ids)) != 3
        or role_ids != center.get("core_unit_ids")
        or center.get("entry_unit_id") is not None
        or center.get("establishment_leave_unit_id") is not None
        or any(not causally_locked(role) for role in roles)
    ):
        return False
    if any(
        left.get("end_time") != right.get("start_time")
        or left.get("end_tick") != right.get("start_tick")
        or left.get("direction") == right.get("direction")
        for left, right in zip(roles, roles[1:])
    ):
        return False
    zd, zg = center_core_interval(roles, source_kind=center.get('source_kind', 'segment'))
    if (
        zd > zg
        or (zd, zg) != (center["core"]["zd_tick"], center["core"]["zg_tick"])
    ):
        return False
    body_ids = center.get("body_unit_ids", [])
    leave = center.get("lifecycle_leaving_segment")
    ret = center.get("completion_return_segment")
    if (
        body_ids[:3] != role_ids
        or not isinstance(leave, dict)
        or not isinstance(ret, dict)
        or leave.get("unit_id") in body_ids
        or ret.get("unit_id") in body_ids
        or leave.get("unit_id") != center.get("completion_leave_unit_id")
        or ret.get("unit_id") != center.get("completion_return_unit_id")
        or not causally_locked(leave)
        or not causally_locked(ret)
        or type(point.get("confirmed_at")) is not int
        or ret["confirmed_at"] > point["confirmed_at"]
        or point["confirmed_at"] > available_at
        or leave.get("start_time") < roles[-1]["end_time"]
        or leave.get("end_time") != ret.get("start_time")
        or leave.get("end_tick") != ret.get("start_tick")
        or ret.get("unit_id") != point.get("anchor_unit_id")
    ):
        return False
    overlap = center.get("overlap_components", [])
    overlap_ids = [unit.get("unit_id") for unit in overlap]
    if (
        len(overlap) < 4
        or len(set(overlap_ids)) != len(overlap_ids)
        or overlap_ids[:3] != role_ids
        or overlap_ids[-1] != leave["unit_id"]
        or not set(body_ids) <= set(overlap_ids)
        or any(not causally_locked(unit) for unit in overlap)
        or any(
            left.get("end_time") != right.get("start_time")
            or left.get("end_tick") != right.get("start_tick")
            or left.get("direction") == right.get("direction")
            for left, right in zip(overlap, overlap[1:])
        )
    ):
        return False
    buy = point["side"] == "buy"
    if (
        leave.get("direction") != ("up" if buy else "down")
        or ret.get("direction") != ("down" if buy else "up")
        or (ret["low_tick"] < zg if buy else ret["high_tick"] > zd)
        or point.get("anchor_tick") != (
            ret["low_tick"] if buy else ret["high_tick"]
        )
        or not ret["start_time"] <= point.get("anchor_at", -1) <= ret["end_time"]
    ):
        return False
    return True
