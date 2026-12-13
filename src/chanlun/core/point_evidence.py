"""核对各类点位的所属中枢、转折及力度比较的可知时刻。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from functools import cached_property
from zoneinfo import ZoneInfo

from chanlun.core import STRUCTURE_ENGINE


# 格式版本只用于核验保存的证据。点位和提醒的持久身份由各自的结构成员生成。
POINT_EVIDENCE_VERSION = 8
CONSOLIDATION_EVIDENCE_VERSION = 3


def _matches_version(record, current, legacy_family, allow_older=False):
    if not isinstance(record, dict):
        return False
    accepted = range(1, current + 1) if allow_older else (current,)
    if "evidence_version" in record:
        version = record["evidence_version"]
        return type(version) is int and version in accepted and "rule_basis" not in record
    legacy = record.get("rule_basis")
    return any(legacy == f"{legacy_family}_v{version}" for version in accepted)


def point_evidence_supported(point, *, allow_older=False, frozen=False):
    """当前入选要求完整证据。冻结回看兼容未记录一类柱面积的第七版，更早版本只恢复待复核名单。"""
    family = "user_declared_native_center_macd"
    return (_matches_version(point, POINT_EVIDENCE_VERSION, family, allow_older)
            or frozen and _matches_version(point, 7, family))


def native_point_id(basis, kind, center_id, related_unit_ids):
    """由中枢和成员确定点位身份，证据格式升级时仍能定位同一个点。"""
    from chanlun.core.types.structure import stable_structure_id
    return stable_structure_id("native-center-signal-v3", basis, kind, center_id, tuple(related_unit_ids))


def point_coordinates_match(point, owner, quantum):
    """按原始档位和成员复算展示价格、画线坐标以及用作提醒去重的标识。"""
    related = point.get("related_unit_ids")
    if (not isinstance(related, list) or not all(isinstance(key, str) for key in related)
            or point["point_id"] != native_point_id(point["price_basis_revision"], point["point_type"],
                                                    owner["center_id"], related)):
        return False
    for key in ("anchor", "invalidation", "center_zd", "center_zg"):
        tick, price = point.get(key + "_tick"), point.get(key + "_price")
        if type(tick) is not int or type(price) not in (int, float) or price != float(tick * quantum):
            return False
    core = owner["core"]
    return (point["center_zd_tick"] == core["zd_tick"] and point["center_zg_tick"] == core["zg_tick"]
            and point.get("points") == [{"time": point["anchor_at"], "price_tick": point["anchor_tick"],
                                         "price": point["anchor_price"]}])


def consolidation_evidence_supported(alert):
    return _matches_version(alert, CONSOLIDATION_EVIDENCE_VERSION, "user_declared_native_consolidation_macd")


def first_class_comparison_basis_valid(point: dict, center: dict | None) -> bool:
    """核对一类点的力度比较是否属于该点记录的中枢。"""

    if not isinstance(point, dict) or point.get("point_type") not in {"1buy", "1sell"}:
        return False
    if not isinstance(center, dict):
        return False
    divergence = point.get("divergence")
    if not isinstance(divergence, dict) or divergence.get("kind") != "trend":
        return False
    center_id = point.get("center_id")
    if (not isinstance(center_id, str) or not center_id
            or center.get("center_id") != center_id
            or divergence.get("comparison_center_id") != center_id):
        return False
    for field in ("structural_level", "source_kind", "price_basis_revision"):
        if (point.get(field) != center.get(field)
                or point.get(field) != divergence.get(field)):
            return False
    established = center.get("established_at")
    divergence_established = divergence.get("comparison_center_established_at")
    comparison_known = divergence.get("comparison_center_known_at")
    divergence_available = divergence.get("available_at")
    point_available = point.get("available_at")
    if point.get("status") == "confirmed" and (
        not isinstance(divergence.get("divergence_id"), str)
        or center.get("boundary_divergence_id") != divergence["divergence_id"]
        or center.get("boundary_anchor_unit_id") != divergence.get("signal_unit_id")
    ):
        return False
    return (
        all(type(value) is int for value in (
            established, divergence_established, comparison_known,
            divergence_available, point_available,
        ))
        and established == divergence_established
        and established <= comparison_known <= divergence_available <= point_available
    )


OWNERSHIP_SCHEMA = 'source-point-ownership-v1'
OWNERSHIP_POLICY = 'fixed_native_l1_nearest_core_v1'


def _evaluate_ownership(point, centers, pivots, units, causal, *, parent_point=None):
    kind = point['point_type']
    reversal = kind.startswith('3') and point.get('third_kind') == 'reversal_first_return'
    if reversal and (parent_point is None or parent_point.get('point_type') != '2' + point['side']
            or parent_point.get('point_id') != point.get('parent_point_id')
            or parent_point.get('center_id') != point.get('center_id')):
        return None
    if kind.startswith('2') and (point.get('secondary_kind') == 'turn_retest' or point.get('secondary_origin')):
        return None
    reference = parent_point if kind.startswith('2') else point
    if reference is None:
        return None
    if kind.startswith('2') and (reference.get('point_id') != point.get('parent_point_id')
            or reference.get('point_type') != '1' + point['side']
            or reference.get('center_id') != point.get('center_id')):
        return None
    owner = centers.get(reference['center_id'])
    if owner is None:
        return None
    if kind.startswith(('1', '2')):
        identifiers = (reference.get('divergence') or reference.get('trend_context') or {}).get('signal_leg_unit_ids') or []
    else:
        identifiers = reference.get('related_unit_ids') or []
    if not identifiers:
        return None
    positions = {unit['unit_id']: i for i, unit in enumerate(units)}
    position = positions.get(identifiers[0])
    known = reference.get('available_at')
    from chanlun.core.centers import FORMAL_SEGMENT_POLICY
    completed_lifecycle = (kind.startswith('3') and owner.get('formation_policy') == FORMAL_SEGMENT_POLICY)
    if (position is None or type(known) is not int
            or (position < owner.get('end') if reversal or completed_lifecycle else position != owner.get('end'))
            or type(point.get('available_at')) is not int or point['available_at'] < known):
        return None
    eligible = []
    for pivot in pivots:
        start = pivot.get('start')
        if type(start) is not int or start < 0 or start + 3 > position:
            continue
        evidence = causal.get(pivot.get('id'))
        core = units[start:start + 3]
        if len(core) != 3:
            return None
        if not all(unit.get('locked') is True and type(unit.get('confirmed_at')) is int
                   and unit['confirmed_at'] <= unit['available_at'] <= known for unit in core):
            continue
        if (not isinstance(evidence, dict) or type(evidence.get('known_at')) is not int
                or evidence.get('core_unit_ids') != [unit['unit_id'] for unit in core]):
            return None
        if evidence['known_at'] <= known:
            eligible.append((pivot, evidence, core))
    if not eligible:
        return None
    last = max(pivot['start'] for pivot, _, _ in eligible)
    selected = [(pivot, evidence, core) for pivot, evidence, core in eligible if pivot['start'] == last]
    if len(selected) != 1 or selected[0][0] != owner:
        return None
    pivot, evidence, core = selected[0]
    result = {
        'schema': OWNERSHIP_SCHEMA, 'policy': OWNERSHIP_POLICY,
        'owner_native_id': pivot['id'], 'owner_center_id': point['center_id'],
        'owner_known_at': max(evidence['known_at'], *(unit['available_at'] for unit in core)),
        'known_at': point['available_at'], 'reference_known_at': known,
        'structural_level': 0, 'reference_segment_id': identifiers[0],
        'reference_segment_position': position,
        'selected_core_unit_ids': [unit['unit_id'] for unit in core],
        'parent_point_id': point.get('parent_point_id') if kind.startswith('2') or reversal else None,
    }
    if reversal:
        result['reference_kind'] = 'reversal_first_return'
    return result


def source_point_ownership(point, source, *, parent_point=None):
    try:
        pivots = next(level['pivots'] for level in source.levels if level['level'] == 1)
        by_native = {pivot['id']: pivot for pivot in pivots}
        centers = {certificate.center_id: by_native[native]
                   for native, certificate in source.center_result.certificate_by_native_id.items()}
        units = [{'unit_id': unit.unit_id, 'locked': unit.locked,
                  'confirmed_at': None if unit.confirmed_at is None else int(unit.confirmed_at.timestamp()),
                  'available_at': int(unit.available_at.timestamp())} for unit in source.units]
        return _evaluate_ownership(point, centers, pivots, units, source.pivot_evidence(), parent_point=parent_point)
    except (KeyError, TypeError, ValueError, IndexError, StopIteration, AttributeError):
        return None


def snapshot_point_ownership(point, snapshot, *, parent_point=None):
    try:
        pivots = next(level['pivots'] for level in snapshot['native_result']['overlays']['levels']
                      if level['level'] == 1)
        centers = {center['center_id']: center['native'] for center in snapshot['levels'][0]['centers']}
        return _evaluate_ownership(point, centers, pivots, snapshot['screening_segments'],
                         snapshot['source_causal_evidence']['pivots'], parent_point=parent_point)
    except (KeyError, TypeError, ValueError, IndexError, StopIteration, AttributeError):
        return None


TURN_PROOF_SCHEMA = "source-center-turn-v1"
TURN_PROOF_POLICY = "adjacent_confirmed_centers_v1"
@dataclass(frozen=True)
class _Context:
    raw: dict
    units: tuple
    centers: dict
    cutoff: int | None
    quantum: Decimal
    clock: object
    price_basis_revision: str
    canonical_units: tuple | None = None
    pivot_clocks: dict | None = None
    canonical_material: dict | None = None

    @cached_property
    def center_scan(self):
        """每份冻结材料只回放一次完整中枢。前缀使用独立的上下文。"""
        from chanlun.core.center_scan import segment_center_pivots
        return segment_center_pivots(self.canonical_units, self.raw["overlays"]["segments"], self.quantum)

    @cached_property
    def center_ordinals(self):
        from chanlun.core.centers import center_sources_known
        from chanlun.core.points import third_class_ordinals
        centers = self.center_scan[0].centers
        by_id = {unit.unit_id: unit for unit in self.canonical_units}
        cutoff = datetime.fromtimestamp(self.cutoff, timezone.utc)
        valid = {center.center_id for center in centers
                 if center.center_id in self.centers and center_sources_known(center, by_id, cutoff)}
        return third_class_ordinals(centers, valid)


def _result(reason=None, *, status="rejected", witness=None, earliest=None, **details):
    return {
        "status": "proven" if reason is None else status,
        "reason": reason, "witness": witness,
        "earliest_available_at": earliest,
        **details,
    }


def _epoch(value):
    return None if value is None else int(value.timestamp())


def _source_context(source):
    units = tuple({
        "unit_id": unit.unit_id, "direction": unit.direction,
        "source_kind": unit.source_kind.value, "structural_level": unit.structural_level,
        "price_basis_revision": unit.price_basis_revision,
        "start_time": _epoch(unit.market_start), "end_time": _epoch(unit.market_end),
        "start_tick": unit.start_tick, "end_tick": unit.end_tick,
        "low_tick": unit.low_tick, "high_tick": unit.high_tick,
        "low_market_time": _epoch(getattr(unit, 'low_market_time', None)),
        "high_market_time": _epoch(getattr(unit, 'high_market_time', None)),
        "locked": unit.locked, "confirmed_at": _epoch(unit.confirmed_at),
        "available_at": _epoch(unit.available_at),
    } for unit in source.units)
    native = next(level["pivots"] for level in source.raw["overlays"]["levels"] if level["level"] == 1)
    by_native = {pivot["id"]: pivot for pivot in native}
    return _Context(
        raw=source.raw, units=units,
        centers={certificate.center_id: by_native[native_id]
                 for native_id, certificate in source.center_result.certificate_by_native_id.items()},
        cutoff=_epoch(source.closed_through), quantum=source.quantum,
        clock=source.clock, price_basis_revision=source.price_basis_revision,
        canonical_units=source.units if getattr(source, 'canonical_material', None) is not None else None,
        canonical_material=getattr(source, 'canonical_material', None),
        pivot_clocks=source.pivot_evidence() if callable(getattr(source, 'pivot_evidence', None)) else None,
    )


def _snapshot_context(snapshot):
    from chanlun.core.structure_analysis import MarketClock

    clock = MarketClock(ZoneInfo(snapshot["source_timezone"]))
    units = tuple(snapshot["screening_segments"])
    canonical = None
    if snapshot.get('source_engine') == STRUCTURE_ENGINE:
        from chanlun.core.segment_evidence import validated_snapshot_units
        canonical = validated_snapshot_units(snapshot, units)
    for unit in units:
        for key in ("start_time", "end_time"):
            stamp = datetime.fromtimestamp(unit[key], timezone.utc)
            clock.observe(stamp)
    level = next(level for level in snapshot["levels"] if level["structural_level"] == 0)
    return _Context(
        raw=snapshot["native_result"], units=units,
        centers={center["center_id"]: center["native"] for center in level["centers"]
                 if center.get("native") is not None},
        cutoff=snapshot["source_closed_at"], quantum=Decimal(snapshot["structure_price_quantum"]),
        clock=clock, price_basis_revision=snapshot["price_basis_revision"],
        canonical_units=canonical,
        canonical_material=snapshot.get('source_causal_evidence', {}).get('canonical_material') if canonical is not None else None,
        pivot_clocks=snapshot.get('source_causal_evidence', {}).get('pivots', {}),
    )


def _unit_coordinates_match(context, index, cuts):
    unit = context.units[index]
    left, right = cuts[index:index + 2]
    ticks = [Decimal(str(cut["value"])) / context.quantum for cut in (left, right)]
    if any(tick != tick.to_integral_value() for tick in ticks):
        return False
    a, b = map(int, ticks)
    low, high = ((context.canonical_units[index].low_tick, context.canonical_units[index].high_tick)
                 if context.canonical_units is not None else (min(a, b), max(a, b)))
    return (
        unit["source_kind"] == "segment" and unit["structural_level"] == 0
        and unit["price_basis_revision"] == context.price_basis_revision
        and unit["start_time"] == context.clock.epoch(left["time"])
        and unit["end_time"] == context.clock.epoch(right["time"])
        and unit["start_time"] < unit["end_time"]
        and type(unit.get("available_at")) is int and unit["available_at"] >= unit["end_time"]
        and (unit.get("locked") is not True or
             type(unit.get("confirmed_at")) is int
             and unit["end_time"] <= unit["confirmed_at"] <= unit["available_at"])
        and (unit["start_tick"], unit["end_tick"], unit["low_tick"], unit["high_tick"])
        == (a, b, low, high)
        and unit["direction"] == ("up" if b > a else "down")
    )


def terminal_center_pair(context):
    pivots = context.raw['overlays']['levels'][0]['pivots']
    if len(pivots) >= 2 and all(pivot in context.centers.values() for pivot in pivots[-2:]):
        return tuple(pivots[-2:])


def comparison_ranges(end, first, last):
    return range(first['end'], last['start']), range(last['end'], end)


def _center_turn(point, context):
    """用相邻中枢、连接段和已确认离开段核验一类点的结构。"""
    side = point.get('side')
    direction = "down" if side == "buy" else "up"
    if side not in ('buy', 'sell') or point.get("price_basis_revision") != context.price_basis_revision:
        return _result("SOURCE_TREND_POINT_MISMATCH")
    divergence = point.get("divergence") or {}
    first = context.centers.get(divergence.get("first_center_id"))
    last = context.centers.get(divergence.get("last_center_id"))
    if first is None or last is None or first["id"] == last["id"]:
        return _result("SOURCE_TREND_TWO_CENTERS_REQUIRED")
    if point.get("center_id") != divergence.get("last_center_id"):
        return _result("SOURCE_TREND_POINT_MISMATCH")
    if terminal_center_pair(context) != (first, last):
        return _result("SOURCE_TREND_NOT_TERMINAL_CENTER_PAIR")
    cuts = context.raw['overlays']['segments']
    start, end = first['entry_index'], len(context.units)

    positions = {unit["unit_id"]: i for i, unit in enumerate(context.units)}
    if len(positions) != len(context.units) or len(cuts) != len(context.units) + 1:
        return _result("SOURCE_TREND_SOURCE_MISMATCH")
    entry_ids = divergence.get("compare_leg_unit_ids") or []
    departure_ids = divergence.get("signal_leg_unit_ids") or []
    if (not entry_ids or len(entry_ids) % 2 == 0 or len(departure_ids) < 3
            or len(departure_ids) % 2 == 0):
        return _result("SOURCE_TREND_COMPARISON_LEG_MISMATCH")
    entry = [positions[identifier] for identifier in entry_ids]
    departure = [positions[identifier] for identifier in departure_ids]
    for leg in (entry, departure):
        if leg != list(range(leg[0], leg[0] + len(leg))):
            return _result("SOURCE_TREND_COMPARISON_LEG_MISMATCH")
        if leg[0] < start or leg[-1] >= end:
            return _result("SOURCE_TREND_COMPARISON_LEG_OUTSIDE_SOURCE")
    bridge, selected_departure = comparison_ranges(end, first, last)
    if entry != list(bridge):
        return _result("SOURCE_TREND_ENTRY_NOT_CENTER_BRIDGE")
    if departure[0] != selected_departure.start:
        return _result("SOURCE_TREND_COMPARISON_ROLE_MISMATCH")
    if any(context.units[i]["direction"] != direction
           for i in (entry[0], entry[-1], departure[0], departure[-1])):
        return _result("SOURCE_TREND_COMPARISON_LEG_MISMATCH")
    if (point.get("anchor_unit_id") != departure_ids[-1]
            or departure[-1] + 1 != end):
        return _result("SOURCE_TREND_TERMINAL_NOT_CONFIRMED_END")
    from chanlun.core.center_scan import segment_center_pivots
    from chanlun.core.centers import source_pivot_certificate
    from chanlun.core.types.structure import CenterRelation, classify_center_relation
    scan = segment_center_pivots(context.canonical_units, cuts, context.quantum)
    previous, center = (source_pivot_certificate(
        pivot, context.canonical_units, context.quantum, context.clock.decode, material_cuts=cuts, center_scan=scan,
    ) for pivot in (first, last))
    if (not center.physically_completed or center.completion_direction != direction
            or [center.completion_leave_unit.unit_id, center.completion_return_unit.unit_id] != departure_ids[:2]):
        return _result('SOURCE_TREND_COMPARISON_ROLE_MISMATCH')
    price_index = positions[point["price_anchor_unit_id"]]
    if price_index not in departure:
        return _result("SOURCE_TREND_PRICE_ANCHOR_OUTSIDE_DEPARTURE")
    # 同时核对中枢之间和离开方向上的每一条确认线段。
    referenced = range(start, end)
    if any(not _unit_coordinates_match(context, i, cuts) for i in referenced):
        return _result("SOURCE_TREND_SOURCE_MISMATCH")
    if any(context.units[i]["locked"] is not True
           or type(context.units[i].get("confirmed_at")) is not int for i in referenced):
        return _result("SOURCE_TREND_MEMBER_NOT_CONFIRMED", status="pending")
    # 失败离开和返回也属于震荡范围，要用转折当时两个中枢的完整证书。
    trend = CenterRelation.DOWN_TREND if direction == 'down' else CenterRelation.UP_TREND
    if classify_center_relation(previous, center) != trend:
        return _result('SOURCE_TREND_CENTER_SEQUENCE_INVALID')
    anchor = context.units[price_index]
    extreme = min if side == "buy" else max
    actual = extreme(unit["low_tick"] if side == "buy" else unit["high_tick"]
                     for unit in context.units[start:end])
    if (point["anchor_tick"] != actual or not anchor["start_time"] <= point["anchor_at"] <= anchor["end_time"]
            or point["anchor_tick"] != (anchor["low_tick"] if side == "buy" else anchor["high_tick"])):
        return _result("SOURCE_TREND_PRICE_EXTREME_MISMATCH")
    known = []
    cores = []
    for pivot in (first, last):
        evidence = (context.pivot_clocks or {}).get(pivot['id']) or {}
        clocks = evidence.get('known_at'), evidence.get('body_known_at')
        core = [context.units[i]['unit_id'] for i in range(pivot['start'], pivot['start'] + 3)]
        if (evidence.get('core_unit_ids') != core
                or any(type(value) is not int for value in clocks)):
            return _result('SOURCE_TREND_CLOCK_UNAVAILABLE', status='pending')
        known.extend(clocks)
        cores.append(core)
    earliest = max(*known, *(context.units[i]["available_at"] for i in referenced))
    if (context.cutoff is None or earliest > context.cutoff
            or earliest > point["available_at"] or earliest > point["confirmed_at"]):
        return _result("SOURCE_TREND_CLOCK_PENDING", status="pending", earliest=earliest)
    witness = {
        "schema": TURN_PROOF_SCHEMA, "policy": TURN_PROOF_POLICY,
        "point_type": point.get("point_type"), "known_at": earliest,
        "direction": direction, "center_core_unit_ids": cores,
        "first_center_id": divergence["first_center_id"],
        "last_center_id": divergence["last_center_id"],
        "compare_leg_unit_ids": list(entry_ids), "signal_leg_unit_ids": list(departure_ids),
        "terminal_unit_id": point["anchor_unit_id"], "price_anchor_unit_id": point["price_anchor_unit_id"],
    }
    return _result(witness=witness, earliest=earliest)


def _first_point(point, context):
    if point.get('side') != ('buy' if point.get('point_type') == '1buy' else 'sell'):
        return _result('SOURCE_TREND_POINT_MISMATCH')
    terminal = next(i for i, unit in enumerate(context.units)
                    if unit['unit_id'] == point.get('anchor_unit_id'))
    return _center_turn(point, _turn_context(context, terminal + 1))


def _turn_context(context, end, *, scanner=None):
    """从转折当时已确认的线段前缀独立重建中枢。"""
    from chanlun.core.center_scan import segment_center_pivots

    if context.canonical_units is None or not 3 <= end <= len(context.units):
        raise ValueError('independent turn requires canonical completed material')
    cuts = context.raw['overlays']['segments'][:end + 1]
    _, pivots = segment_center_pivots(context.canonical_units[:end], cuts, context.quantum, scanner=scanner)
    return _prefix_context(context, end, cuts, pivots)


def _turn_prefixes(context, first):
    """逐一生成与单独回放相同的转折证据，避免为每个前缀重复转换端点价格。"""
    from chanlun.core.center_scan import iter_segment_center_pivots

    if first > len(context.units):
        return
    material = context.canonical_units
    if material is None or len(material) != len(context.units) or first < 3:
        raise ValueError('independent turn requires canonical completed material')
    cuts = context.raw['overlays']['segments']
    for end, prefix, pivots in iter_segment_center_pivots(material, cuts, context.quantum, first):
        yield end, _prefix_context(context, end, prefix, pivots)


def _prefix_context(context, end, cuts, pivots):
    by_id = {p['id']: p for p in pivots}
    shape_fields = ('start', 'end', 'zd', 'zg', 'formation_policy', 'core_end')
    centers = {key: by_id[p['id']] for key, p in context.centers.items()
               if p['id'] in by_id and all(by_id[p['id']].get(f) == p.get(f) for f in shape_fields)}
    raw = {'overlays': {'segments': cuts, 'levels': [{'level': 1, 'pivots': pivots}]}}
    return replace(context, raw=raw, units=context.units[:end], centers=centers,
                   canonical_units=context.canonical_units[:end])


def _retest_anchor_time(context, unit, side):
    if context.canonical_units is None:
        return unit['end_time']
    return unit.get('low_market_time' if side == 'buy' else 'high_market_time')


def _rebound_from_extreme(material, parent, rebound, retest, cutoff):
    """从父点实际发生的价格和时刻起，核验第一次完整反弹。"""
    if material is None or type(cutoff) is not int:
        return None
    anchor, tick = parent['anchor_at'], parent['anchor_tick']
    extreme = 'low' if parent['side'] == 'buy' else 'high'
    departure = (parent.get('divergence') or {}).get('signal_leg_unit_ids', ())
    if ((rebound['unit_id'], retest['unit_id']) not in zip(departure, departure[1:])
            or (anchor, tick) != (rebound[extreme + '_market_time'], rebound[extreme + '_tick'])
            or not rebound['start_time'] <= anchor < rebound['end_time'] or cutoff > material['cutoff']):
        return None
    if anchor == rebound['start_time'] and tick == rebound['start_tick']:
        basis = 'shared_endpoint'
        rebound_at, retest_at = rebound['available_at'], retest['available_at']
    else:
        from chanlun.core.segment_evidence import replay_segment_units, unit_payload
        rows = material['pens']
        start = next((i for i, row in enumerate(rows) if row[0] == anchor and row[2] == tick), None)
        if start is None or start + 2 >= len(rows) or rows[start + 2][1] > rebound['end_time']:
            return None
        pens = []
        for row in rows[start:]:
            if row[4] > cutoff:
                break
            pens.append(row)
        if len(pens) < 6:
            return None
        rebuilt = replay_segment_units({**material, 'cutoff': cutoff, 'pens': pens})
        if len(rebuilt) < 2:
            return None
        outward, back = map(unit_payload, rebuilt[:2])
        if (outward['start_time'] != anchor or outward['start_tick'] != tick
                or any(outward[k] != rebound[k] for k in ('direction', 'end_time', 'end_tick'))
                or any(back[k] != retest[k] for k in ('direction', 'start_time', 'end_time', 'start_tick',
                       'end_tick', 'low_tick', 'high_tick', 'low_market_time', 'high_market_time'))):
            return None
        basis = 'confirmed_pen_replay'
        rebound_at, retest_at = outward['available_at'], back['available_at']
    return {'basis': basis, 'anchor_at': anchor, 'anchor_tick': tick,
            'rebound_unit_id': rebound['unit_id'], 'rebound_confirmed_at': rebound_at,
            'retest_unit_id': retest['unit_id'], 'retest_confirmed_at': retest_at}


def _second_point(point, parent, context):
    if point.get('secondary_kind') == 'turn_retest' or point.get('secondary_origin') is not None:
        return _result('SOURCE_SECOND_FIRST_PARENT_REQUIRED')
    if parent is None or not point.get('parent_point_id'):
        return _result('SOURCE_SECOND_FIRST_PARENT_REQUIRED')
    parent_kind = "1buy" if point["point_type"] == "2buy" else "1sell"
    if (parent is None or parent.get("point_type") != parent_kind
            or point.get("parent_point_id") != parent.get("point_id")
            or point.get("center_id") != parent.get("center_id")
            or point.get("side") != parent.get("side")
            or parent.get('structural_level') != point.get('structural_level')
            or parent.get('source_kind') != point.get('source_kind')
            or parent.get('status') != 'confirmed' or parent.get('missing_conditions') != []
            or point.get("price_basis_revision") != context.price_basis_revision
            or parent["anchor_at"] >= point["anchor_at"]):
        return _result("SOURCE_TREND_PARENT_MISMATCH")
    result = _first_point(parent, context)
    if result["status"] != "proven":
        return _result("SOURCE_TREND_PARENT_UNPROVEN", status=result["status"],
                       earliest=result["earliest_available_at"], parent_reason=result["reason"])
    positions = {unit["unit_id"]: i for i, unit in enumerate(context.units)}
    related = point.get("related_unit_ids") or []
    if (len(related) not in (2, 3) or related[0] != parent["price_anchor_unit_id"]
            or (len(related) == 2) != ('rebound_from_first_extreme' in point.get('evidence_codes', ()))):
        return _result("SOURCE_TREND_SECOND_RETEST_MISMATCH")
    indices = [positions[identifier] for identifier in related]
    if (indices != list(range(indices[0], indices[0] + len(related)))
            or related[-1] != point.get("anchor_unit_id")):
        return _result("SOURCE_TREND_SECOND_RETEST_MISMATCH")
    # 第一个证明已将相关[0]绑定到其真实价格极值。
    # 要求成员为软件腿的最后一个成员会失去内部的第一个反弹/回试；下方仍包含父时间。
    cuts = context.raw["overlays"]["segments"]
    if any(not _unit_coordinates_match(context, i, cuts) for i in indices):
        return _result("SOURCE_TREND_SOURCE_MISMATCH")
    if any(context.units[i]["locked"] is not True
           or type(context.units[i].get("confirmed_at")) is not int for i in indices):
        return _result("SOURCE_TREND_MEMBER_NOT_CONFIRMED", status="pending")
    source = context.units[indices[0]]
    rebound, retest = (context.units[i] for i in indices[-2:])
    direction = "down" if point["side"] == "buy" else "up"
    boundary = retest["low_tick"] if point["side"] == "buy" else retest["high_tick"]
    from chanlun.core.points import second_variant_valid
    if ((len(related) == 3 and source["direction"] != direction) or rebound["direction"] == direction
            or retest["direction"] != direction
            or rebound['end_time'] != retest['start_time'] or rebound['end_tick'] != retest['start_tick']
            or point.get("price_anchor_unit_id") != related[-1]
            or point["anchor_at"] != _retest_anchor_time(context, retest, point['side']) or point["anchor_tick"] != boundary
            or not second_variant_valid(point, parent, source, rebound, retest)):
        return _result("SOURCE_TREND_SECOND_RETEST_MISMATCH")
    known = max(parent["available_at"], *(context.units[i]["available_at"] for i in indices))
    rebound_proof = None
    if len(related) == 2:
        if context.canonical_material is None or context.cutoff is None or point.get('variant') == 'weak_divergence':
            return _result('SOURCE_TREND_SECOND_RETEST_MISMATCH')
        at = min(point['confirmed_at'], context.cutoff)
        rebound_proof = _rebound_from_extreme(context.canonical_material, parent, rebound, retest, at)
        if rebound_proof is None:
            if at < context.cutoff:
                subsequent = _rebound_from_extreme(context.canonical_material, parent, rebound, retest, context.cutoff)
                if subsequent and subsequent['retest_confirmed_at'] > at:
                    return _result('SOURCE_TREND_CLOCK_PENDING', status='pending', earliest=subsequent['retest_confirmed_at'])
            return _result('SOURCE_SECOND_REBOUND_UNPROVEN')
        known = max(known, rebound_proof['rebound_confirmed_at'], rebound_proof['retest_confirmed_at'])
    if (context.cutoff is None or known > context.cutoff
            or known > point["available_at"] or known > point["confirmed_at"]):
        return _result("SOURCE_TREND_CLOCK_PENDING", status="pending", earliest=known)
    return _result(witness={
        "schema": TURN_PROOF_SCHEMA, "policy": TURN_PROOF_POLICY,
        "point_type": point["point_type"], "parent_point_id": parent["point_id"],
        "parent_witness": result["witness"], "retest_unit_ids": list(related),
        **({'rebound_from_extreme': rebound_proof} if rebound_proof else {}),
        "known_at": known,
    }, earliest=known)


def _evaluate(point, context, parent):
    if context.raw.get("_id_scheme", "gid0") != "gid0":
        return _result("SOURCE_TREND_INDEX_SCHEME_UNSUPPORTED")
    if point.get("source_kind") != "segment" or point.get("structural_level") != 0:
        return _result("SOURCE_TREND_POINT_MISMATCH")
    if (not all(type(point.get(key)) is int for key in ("anchor_at", "confirmed_at", "available_at"))
            or not point["anchor_at"] <= point["confirmed_at"] <= point["available_at"]):
        return _result("SOURCE_TREND_POINT_MISMATCH")
    if point.get("point_type") in {"1buy", "1sell"}:
        return _first_point(point, context)
    if point.get("point_type") in {"2buy", "2sell"}:
        return _second_point(point, parent, context)
    return _result("SOURCE_TREND_NOT_APPLICABLE")


def evaluate_source_turn(point, source, *, parent_point=None):
    """评估生成的点，不改变其几何结构或时钟信息。"""
    try:
        return _evaluate(point, _source_context(source), parent_point)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, StopIteration, ArithmeticError, OSError):
        return _result("SOURCE_TREND_SOURCE_MISMATCH")


def evaluate_snapshot_turn(point, snapshot, *, parent_point=None, context=None):
    """从被冻结的源图中重新生成相同的所有权见证节点。"""
    try:
        if parent_point is None and point.get("parent_point_id"):
            parent_point = next((candidate for level in snapshot["levels"] for candidate in level["points"]
                                 if candidate["point_id"] == point["parent_point_id"]), None)
        return _evaluate(point, context if context is not None else _snapshot_context(snapshot), parent_point)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, StopIteration, ArithmeticError, OSError):
        return _result("SOURCE_TREND_SOURCE_MISMATCH")
