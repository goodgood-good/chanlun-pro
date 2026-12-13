"""按趋势转折、父点回试和中枢离开返回生成买卖点，统一取舍同锚点候选。"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime, timezone

from chanlun.core.centers import center_sources_known
from chanlun.core.macd_htf import _comparison_leg, compare_comparison_legs
from chanlun.core.point_evidence import (
    POINT_EVIDENCE_VERSION, _center_turn, _source_context, _turn_prefixes, comparison_ranges,
    evaluate_source_turn, native_point_id, source_point_ownership, terminal_center_pair,
)
from chanlun.core.types.structure import (
    CenterRelation, ConstituentUnit, TrendCenter, classify_center_relation, preview_key,
    return_outside_core, stable_structure_id,
)


def weak_retest_evidence(source, rebound, retest, strength, *, comparison_form='first_retest_after_first'):
    if strength is None:
        return None
    from chanlun.core.macd_htf import compare_divergence
    comparison = compare_divergence(source, retest, strength, kind='consolidation')
    if (comparison.strength_source != 'macd_htf' or not isinstance(getattr(strength, 'frequency', None), str)
            or not comparison.price_extreme_confirmed or not comparison.histogram_area_decayed):
        return None
    area_a, area_c = comparison.compare_histogram_area, comparison.signal_histogram_area
    if (area_a is None or area_c is None or not math.isfinite(area_a)
            or not math.isfinite(area_c) or not 0 < area_c < area_a):
        return None
    return {'kind': 'native_second_retest_divergence',
            'comparison_form': comparison_form,
            'compare_leg_unit_ids': [source.unit_id], 'signal_leg_unit_ids': [retest.unit_id],
            'source_unit_ids': [source.unit_id, rebound.unit_id, retest.unit_id],
            'price_extreme_confirmed': True, 'histogram_area_decayed': True,
            'macd_area_a': area_a, 'macd_area_c': area_c, 'macd_area_ratio': area_c / area_a,
            'strength_source': comparison.strength_source,
            'strength_frequency': getattr(strength, 'frequency', None)}


def area_decay_valid(evidence):
    """两段同向柱面积必须为正、严格衰减，展示比值须与原值一致。"""
    earlier, later, ratio = (evidence.get(k) for k in ("macd_area_a", "macd_area_c", "macd_area_ratio"))
    return (all(type(value) in (int, float) and math.isfinite(value) for value in (earlier, later, ratio))
            and 0 < later < earlier and math.isclose(ratio, later / earlier, rel_tol=1e-12))


def second_variant_valid(point, parent, source, rebound, retest):
    """用一类父点的极值和 MACD 周期核验二类回试。"""
    return retest_variant_valid(point, parent.get('anchor_tick'),
        (parent.get('divergence') or {}).get('strength_frequency'), source, rebound, retest)


def retest_variant_valid(point, first, strength_frequency, source, rebound, retest,
                          *, comparison_form='first_retest_after_first'):
    """守住参考极值时按严格二类核验，越界时还须验证三段回试的力度衰减。"""
    side = point.get('side')
    if side not in ('buy', 'sell'):
        return False
    boundary = retest.get('low_tick' if side == 'buy' else 'high_tick')
    if type(boundary) is not int or type(first) is not int:
        return False
    held = boundary >= first if side == 'buy' else boundary <= first
    variant = point.get('variant')
    if held:
        return variant in (None, 'strict') and point.get('divergence') is None
    if variant != 'weak_divergence':
        return False
    evidence = point.get('divergence') or {}
    if not isinstance(evidence, dict):
        return False
    members = [unit.get('unit_id') for unit in (source, rebound, retest)]
    if any(not isinstance(key, str) or not key for key in members) or len(set(members)) != 3:
        return False
    return bool(
        evidence.get('kind') == 'native_second_retest_divergence'
        and evidence.get('comparison_form') == comparison_form
        and evidence.get('compare_leg_unit_ids') == [source.get('unit_id')]
        and evidence.get('signal_leg_unit_ids') == [retest.get('unit_id')]
        and evidence.get('source_unit_ids') == members
        and evidence.get('price_extreme_confirmed') is True
        and evidence.get('histogram_area_decayed') is True
        and evidence.get('strength_source') == 'macd_htf'
        and isinstance(evidence.get('strength_frequency'), str)
        and evidence['strength_frequency'] == strength_frequency
        and area_decay_valid(evidence)
    )


def _epoch(moment: datetime) -> int:
    return int(moment.timestamp())


def advance_point_clock(point, known):
    point['confirmed_at'] = point['available_at'] = max(point['available_at'], known)
    point['render_id'] = stable_structure_id(
        'native-point-render-v2', point['point_id'], point['anchor_at'], point['anchor_tick'], point['available_at'],
    )


def confirmed_point(
    kind: str, unit: ConstituentUnit, center: TrendCenter, *,
    related_unit_ids: tuple[str, ...], evidence_codes: tuple[str, ...],
    parent_point_id: str | None = None, divergence: dict | None = None,
    anchor_at: datetime | None = None, anchor_tick: int | None = None,
    price_anchor_unit_id: str | None = None,
    source_known_at: datetime | None = None,
    center_ordinal: int | None = None,
) -> dict[str, object]:
    side = "buy" if kind.endswith("buy") else "sell"
    if anchor_tick is None:
        anchor_tick = unit.low_tick if side == "buy" else unit.high_tick
    if anchor_at is None:
        anchor_at = unit.price_anchor_time(side)
    point_id = native_point_id(center.price_basis_revision, kind, center.center_id, related_unit_ids)
    center_known_at = (
        center.completion_available_at if kind.startswith("3")
        else center.established_at
    )
    if center_known_at is None or unit.confirmed_at is None:
        raise ValueError("confirmed center signal requires locked source clocks")
    confirmed_at = max(
        value for value in (unit.available_at, center_known_at, source_known_at, center.view_available_at)
        if value is not None
    )
    available_at = max(unit.available_at, confirmed_at)
    return {
        "schema": "chanlun-chart-point",
        "render_kind": "point_confirmed",
        "render_id": stable_structure_id("native-point-render-v2", point_id, anchor_at, anchor_tick, available_at),
        "point_id": point_id,
        "preview_key": preview_key(kind, center.center_id, center.price_basis_revision, unit, related_unit_ids, parent_point_id),
        "point_type": kind,
        "side": side,
        "status": "confirmed",
        "strict_status": "confirmed",
        "evidence_scope": "native_center_signal",
        "evidence_version": POINT_EVIDENCE_VERSION,
        "member_basis": "native_locked_segment",
        "strength_source": "macd_htf",
        "formal_point_issued": True,
        "tradable": True,
        "structural_level": 0,
        "source_kind": "segment",
        "price_basis_revision": center.price_basis_revision,
        "anchor_unit_id": unit.unit_id,
        "price_anchor_unit_id": price_anchor_unit_id or unit.unit_id,
        "anchor_at": _epoch(anchor_at),
        "anchor_tick": anchor_tick,
        "invalidation_tick": (
            center.zg_tick if kind == "3buy" else
            center.zd_tick if kind == "3sell" else anchor_tick
        ),
        "confirmed_at": _epoch(confirmed_at),
        "available_at": _epoch(available_at),
        "center_id": center.center_id,
        "view_id": center.view_id,
        "view_available_at": None if center.view_available_at is None else _epoch(center.view_available_at),
        "price_anchor_basis": "source_extreme",
        "center_zd_tick": center.zd_tick,
        "center_zg_tick": center.zg_tick,
        "center_ordinal": center_ordinal,
        "parent_point_id": parent_point_id,
        "related_unit_ids": list(related_unit_ids),
        "evidence_codes": list(evidence_codes),
        "missing_conditions": [],
        "divergence": divergence,
        "points": [{"time": _epoch(anchor_at), "price_tick": anchor_tick}],
    }


def third_class_ordinals(centers, valid_centers):
    """按连续同向、区间分离的中枢计数。缺少证书时重新起算。"""
    ordinal_by_center: dict[str, tuple[int, int]] = {}
    up_run = down_run = 1
    for index, center in enumerate(centers):
        if index:
            try:
                relation = (
                    classify_center_relation(centers[index - 1], center)
                    if {centers[index - 1].center_id, center.center_id} <= valid_centers
                    else CenterRelation.RECOMPOSITION_PENDING
                )
            except ValueError:
                relation = CenterRelation.RECOMPOSITION_PENDING
            if relation is CenterRelation.UP_TREND:
                up_run += 1
                down_run = 1
            elif relation is CenterRelation.DOWN_TREND:
                down_run += 1
                up_run = 1
            else:
                up_run = down_run = 1
        ordinal_by_center[center.center_id] = (up_run, down_run)
    return ordinal_by_center


def build_third_class_points(units, centers, *, as_of: datetime) -> list[dict[str, object]]:
    """从已确认中枢的独立离开段与首次回试生成三类点。"""
    values = tuple(units)
    visible = tuple(center for center in centers if center.available_at <= as_of)
    unit_index = {unit.unit_id: index for index, unit in enumerate(values)}
    if len(unit_index) != len(values):
        raise ValueError("native signal source unit identities must be unique")
    unit_by_id = {unit.unit_id: unit for unit in values}
    valid_centers = {
        center.center_id for center in visible
        if center_sources_known(center, unit_by_id, as_of)
    }
    signals: list[dict[str, object]] = []
    ordinal_by_center = third_class_ordinals(visible, valid_centers)

    for center in visible:
        if center.center_id not in valid_centers:
            continue
        leave, retest = center.completion_leave_unit, center.completion_return_unit
        if not center.physically_completed or leave is None or retest is None:
            continue
        leave_index = unit_index.get(leave.unit_id)
        if (leave_index is None or leave_index + 1 >= len(values)
                or values[leave_index] != leave
                or values[leave_index + 1] != retest
                or not leave.locked or not retest.locked
                or retest.available_at > as_of
                or leave.market_end != retest.market_start
                or leave.end_tick != retest.start_tick):
            continue
        if (leave.direction == "up" and retest.direction == "down"
                and return_outside_core(direction="up", low_tick=retest.low_tick,
                                        high_tick=retest.high_tick, zd_tick=center.zd_tick, zg_tick=center.zg_tick)):
            kind = "3buy"
            ordinal = ordinal_by_center[center.center_id][0]
        elif (leave.direction == "down" and retest.direction == "up"
              and return_outside_core(direction="down", low_tick=retest.low_tick,
                                      high_tick=retest.high_tick, zd_tick=center.zd_tick, zg_tick=center.zg_tick)):
            kind = "3sell"
            ordinal = ordinal_by_center[center.center_id][1]
        else:
            continue
        signals.append(confirmed_point(
            kind, retest, center,
            related_unit_ids=(leave.unit_id, retest.unit_id),
            evidence_codes=("native_center", "independent_leave",
                            "first_complete_return_held_core",
                            "user_declared_signal_policy"),
            center_ordinal=ordinal,
        ))

    signals.sort(key=lambda item: (item["available_at"], item["point_id"]))
    return signals[-100:]


def _first(source, prefix, pair, certificates, strength):
    previous, center = (certificates.get(pivot['id']) for pivot in pair)
    if previous is None or center is None or not center.physically_completed:
        return None
    b, c = comparison_ranges(len(prefix.units), *pair)
    if not b or len(b) % 2 == 0 or len(c) < 3 or len(c) % 2 == 0:
        return None
    entry = source.units[b.start:b.stop]
    departure = source.units[c.start:c.stop]
    direction = departure[-1].direction
    if (entry[0].direction != direction or departure[0] != center.completion_leave_unit
            or departure[1] != center.completion_return_unit or center.completion_direction != direction):
        return None
    try:
        evidence = compare_comparison_legs(_comparison_leg(entry), _comparison_leg(departure), strength, kind='trend')
    except (ValueError, TypeError):
        return None
    if not evidence.is_divergent or not evidence.histogram_area_decayed or evidence.strength_source != 'macd_htf':
        return None
    area_a, area_c = evidence.compare_histogram_area, evidence.signal_histogram_area
    prior = source.units[pair[0]['entry_index']:c.start]
    side = 'buy' if direction == 'down' else 'sell'
    if (evidence.anchor_tick >= min(unit.low_tick for unit in prior) if side == 'buy'
            else evidence.anchor_tick <= max(unit.high_tick for unit in prior)):
        return None
    point = confirmed_point('1' + side, departure[-1], center,
        related_unit_ids=(*evidence.compare_leg_unit_ids, *evidence.signal_leg_unit_ids),
        evidence_codes=('two_separated_same_grade_centers', 'completed_third_class_departure',
                        'new_trend_price_extreme', 'raw_htf_histogram_area_decay', 'adjacent_center_comparison'),
        divergence=dict(kind='native_two_center_divergence', first_center_id=previous.center_id,
            last_center_id=center.center_id, compare_unit_id=evidence.compare_unit_id,
            signal_unit_id=evidence.signal_unit_id, compare_leg_unit_ids=list(evidence.compare_leg_unit_ids),
            signal_leg_unit_ids=list(evidence.signal_leg_unit_ids), histogram_area_decayed=True,
            macd_area_a=area_a, macd_area_c=area_c, macd_area_ratio=area_c / area_a,
            histogram_peak_decayed=evidence.histogram_peak_decayed, dif_extreme_decayed=evidence.dif_extreme_decayed,
            strength_source=evidence.strength_source, strength_frequency=strength.frequency),
        anchor_at=evidence.anchor_at, anchor_tick=evidence.anchor_tick,
        price_anchor_unit_id=evidence.price_anchor_unit_id,
        source_known_at=max(evidence.available_at, center.completion_available_at))
    proof = _center_turn(point, prefix)
    known = proof['earliest_available_at']
    if known is None or known > prefix.cutoff:
        return None
    if point['available_at'] < known:
        advance_point_clock(point, known)
    return point if source_point_ownership(point, source) is not None else None


def _second(source, end, center, first, strength):
    if first is None:
        return None
    # 从真正创出极值的成员开始核对首次回试，并等待一类父点的证据可知。
    origin_index = next(i for i, unit in enumerate(source.units)
                        if unit.unit_id == first['price_anchor_unit_id'])
    side = first['side']
    approach = 'down' if side == 'buy' else 'up'
    width = 3 if source.units[origin_index].direction == approach else 2
    members = source.units[origin_index:origin_index + width]
    if len(members) != width:
        return None
    origin, rebound, retest = members[0], members[-2], members[-1]
    boundary = first['anchor_tick']
    latest = max(unit.available_at for unit in members)
    broken = retest.low_tick < boundary if side == 'buy' else retest.high_tick > boundary
    weak = None
    if broken:
        if width == 2:
            return None  # 反弹无法提供同方向MACD参考。
        try:
            weak = weak_retest_evidence(origin, rebound, retest, strength, comparison_form='first_retest_after_first')
        except (ValueError, TypeError):
            return None
        if weak is None:
            return None
    point = confirmed_point('2' + side, retest, center,
        related_unit_ids=tuple(unit.unit_id for unit in members),
        evidence_codes=('confirmed_first_class_parent',
                        'first_complete_retest', 'first_retest_consolidation_divergence' if weak
                        else 'first_retest_held_origin'),
        parent_point_id=first['point_id'], divergence=weak,
        source_known_at=max(latest, datetime.fromtimestamp(first['available_at'], timezone.utc)))
    if width == 2:
        point['evidence_codes'].append('rebound_from_first_extreme')
    if origin_index + width <= end:
        point['evidence_codes'].append('internal_first_retest')
    if weak:
        point['variant'] = 'weak_divergence'
    return point


def build_source_turn_points(source, strength):
    """在各个已知的线段截止时刻，根据相邻中枢生成一类点与其首次回试的二类点。"""
    if source.canonical_material is None or not source.center_result.signal_centers:
        return []
    context = _source_context(source)
    if context.cutoff is None:
        return []
    certificates = source.center_result.certificate_by_native_id
    if len(context.centers) < 2:
        return []
    earliest = sorted(pivot['end'] for pivot in context.centers.values())[1] + 3
    points = []
    for end, prefix in _turn_prefixes(context, earliest):
        pair = terminal_center_pair(prefix)
        if pair is None:
            continue
        center = certificates[pair[-1]['id']]
        first = _first(source, prefix, pair, certificates, strength)
        if first is not None:
            points.append(first)
            second = _second(source, end, center, first, strength)
            if second is not None:
                points.append(second)
    return points


def _anchor(point):
    return (point['structural_level'], point['price_basis_revision'],
            point['anchor_at'], point['anchor_tick'])


def _canonical_points(points, *, surviving_firsts=None):
    by_anchor, retained, coincident = {}, set(), Counter()
    orphaned = 0

    def priority(point):
        return int(point['point_type'][0]), point['available_at'], point['point_id'], point.get('parent_point_id') or ''

    for point in sorted(points, key=priority):
        parent = point.get('parent_point_id')
        if point['point_type'].startswith('2') and (
                not parent or point.get('secondary_kind') == 'turn_retest' or point.get('secondary_origin')
                or surviving_firsts is not None and parent not in surviving_firsts):
            orphaned += 1
            continue
        if point.get('third_kind') == 'reversal_first_return':
            coincident[point['point_type']] += 1
            continue
        if parent is not None and parent not in retained:
            # 子点引用的父点必须出现在同一快照中。被排除的父点不能由另一份趋势证明替代。
            orphaned += 1
            continue
        anchor = _anchor(point)
        if anchor in by_anchor:
            coincident[point['point_type']] += 1
            continue
        by_anchor[anchor] = point
        retained.add(point['point_id'])
    return list(by_anchor.values()), dict(coincident), orphaned


def _points_by_center(points):
    """同一中枢和类别只保留一个候选，回试仍依赖入选的一类点。"""
    points = {p['point_id']: p for p in points}
    kept, suppressed = {}, Counter()
    orphaned = 0

    def choose(candidates):
        families = defaultdict(list)
        for point in candidates:
            families[(point['structural_level'], point['price_basis_revision'],
                      point['point_type'], point['center_id'])].append(point)
        for family in families.values():
            def order(point):
                kind = point['point_type']
                if kind.startswith('3'):
                    return (point['anchor_at'], point['available_at'], point['point_id'])
                origin = points[point['parent_point_id']] if kind.startswith('2') else point
                price = origin['anchor_tick'] if kind.endswith('buy') else -origin['anchor_tick']
                return (price, point['anchor_at'], point['available_at'], point['point_id'])

            selected = min(family, key=order)
            kept[selected['point_id']] = selected
            if len(family) > 1:
                suppressed[selected['point_type']] += len(family) - 1

    choose(p for p in points.values() if not p['point_type'].startswith('2'))
    seconds = []
    for p in points.values():
        if p['point_type'].startswith('2'):
            parent = p.get('parent_point_id')
            if parent is not None and parent not in kept:
                orphaned += 1
            else:
                seconds.append(p)
    choose(seconds)
    # 去掉父点已被筛除的信号，避免子点引用缺失的证据。
    for identity, point in tuple(kept.items()):
        if point.get('parent_point_id') is not None and point['parent_point_id'] not in kept:
            del kept[identity]
            orphaned += 1
    return kept.values(), dict(suppressed), orphaned


def admit_source_points(candidates, source):
    accepted, rejected, decisions = {}, [], {}
    cutoff = None if source.closed_through is None else int(source.closed_through.timestamp())
    ordered = sorted(candidates, key=lambda p: (int(p['point_type'][0]), p['available_at'], p['point_id']))
    for original in ordered:
        point = deepcopy(original)
        kind = point['point_type']
        parent = accepted.get((point.get('parent_point_id'), None))
        reason = None
        status = 'rejected'
        parent_reason = None
        origin_reason = None
        if kind.startswith('1') and getattr(source, 'canonical_material', None) is not None:
            native = source.levels[0]['pivots'] if source.levels else []
            certificates = source.center_result.certificate_by_native_id
            owner = next((i for i, pivot in enumerate(native)
                          if pivot['id'] in certificates
                          and certificates[pivot['id']].center_id == point.get('center_id')), None)
            previous = certificates.get(native[owner - 1]['id']) if owner is not None and owner > 0 else None
            if previous is None or previous.center_id != (point.get('divergence') or {}).get('first_center_id'):
                reason = 'SOURCE_TREND_NOT_ADJACENT_SELECTED_CENTERS'
        if kind.startswith('2') and parent is not None:
            advance_point_clock(point, parent['available_at'])
        if reason is None and kind.startswith(('1', '2')):
            proof = evaluate_source_turn(point, source, parent_point=parent)
            earliest = proof.get('earliest_available_at')
            if (proof['status'] == 'pending' and type(earliest) is int and cutoff is not None
                    and point['available_at'] < earliest <= cutoff):
                advance_point_clock(point, earliest)
                proof = evaluate_source_turn(point, source, parent_point=parent)
            if proof['status'] != 'proven':
                reason = proof['reason']
                status = proof['status']
                origin_reason = proof.get('origin_reason')
                if kind.startswith('2') and parent is None:
                    prior = decisions.get(point.get('parent_point_id'))
                    if prior:
                        reason, status, parent_reason = 'SOURCE_TREND_PARENT_UNPROVEN', prior['status'], prior['reason']
            else:
                point['source_turn_witness'] = proof['witness']
                point['evidence_codes'] = [*point['evidence_codes'], 'source_center_turn_proven']
        elif point.get('third_kind') == 'reversal_first_return':
            reason = 'COINCIDENT_POINT_CLASS_EXCLUDED'
        if reason is None:
            ownership = source_point_ownership(point, source, parent_point=parent)
            if ownership is None:
                reason = 'SOURCE_CENTER_OWNERSHIP_UNVERIFIED'
                status = 'pending'
            else:
                point['source_ownership'] = ownership
                point['evidence_codes'] = [*point['evidence_codes'], 'source_single_center_owner']
        if reason is not None:
            record = {'point_id': point['point_id'], 'point_type': kind,
                             'anchor_at': point['anchor_at'], 'available_at': point['available_at'],
                             'center_id': point['center_id'], 'reason': reason, 'status': status}
            if parent_reason:
                record['parent_reason'] = parent_reason
            if origin_reason:
                record['origin_reason'] = origin_reason
            rejected.append(record)
            decisions[point['point_id']] = record
        else:
            # 同一次回试的两份证明可能共用操作标识。取舍候选前，分别保留与各自父点的绑定。
            key = point['point_id'], point.get('parent_point_id')
            if key not in accepted or point['available_at'] < accepted[key]['available_at']:
                accepted[key] = point
    # 修复每个锚点的分类之前需先处理延伸部分。停用早期的一类前缀不得使其与之同时发生的弱回试恢复。
    # 同一价格和时刻参与竞争的二类点，须由最终保留的一类父点支持。下方仍为所有一类点锚点保留其类别。
    firsts, _, _ = _canonical_points(p for p in accepted.values() if p['point_type'].startswith('1'))
    firsts, _, _ = _points_by_center(firsts)
    surviving_firsts = {p['point_id'] for p in firsts}
    visible, coincident, orphaned = _canonical_points(accepted.values(), surviving_firsts=surviving_firsts)
    visible, center_suppressed, center_orphaned = _points_by_center(visible)
    points = sorted(visible, key=lambda p: (p['available_at'], p['point_id']))
    diagnostics = {'schema': 'source-signal-admission-v1',
                   'proven_points': len(points), 'rejected_candidates': len(rejected),
                   'reasons': dict(Counter(record['reason'] for record in rejected)),
                   'records': rejected, 'coincident_suppressed': coincident,
                   'center_candidates_superseded': center_suppressed,
                   'suppressed_with_unretained_parent': orphaned + center_orphaned}
    return points, diagnostics
