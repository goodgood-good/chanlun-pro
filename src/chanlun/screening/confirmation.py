"""核验点位可知时刻、后继线段、中枢序号及历史点的筛选有效期。"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

from chanlun.core.segment_evidence import _tick
from chanlun.screening.cache import REPLAY_CHECKS, candidate_signature
from chanlun.screening.center_evidence import _native_center_body_source_valid


def is_confirmed(point):
    return (point.get("status") == "confirmed" and point.get("confirmed_at") is not None
            and not point.get("missing_conditions"))


def confirmation_reasons(point, catalog):
    if not is_confirmed(point):
        return []
    status = catalog.get(point.get("point_id"), {}).get("state")
    if status == "completed":
        return ["CONFIRMING_SEGMENT_COMPLETED"]
    if status == "unresolved":
        return ["CONFIRMING_SEGMENT_UNRESOLVED"]
    return [] if status == "in_progress" else ["CONFIRMING_SEGMENT_MISSING"]


def native_selection_lifetime_reasons(point, points, catalog, source_valid):
    """当前机会窗口；不可变的历史点事实保持完整。"""
    reasons = (["CONFIRMING_SEGMENT_COMPLETED"]
               if catalog.get(point.get("point_id"), {}).get("state") == "completed" else [])
    if point.get("point_type") in {"1buy", "1sell"}:
        child_kind = "2buy" if point["point_type"] == "1buy" else "2sell"
        if any(child.get("parent_point_id") == point["point_id"]
               and child.get("point_type") == child_kind and is_confirmed(child)
               and source_valid.get(child.get("point_id")) is True
               and child.get("structural_level") == point.get("structural_level")
               and child.get("price_basis_revision") == point.get("price_basis_revision")
               and child.get("anchor_at", -1) > point["anchor_at"]
               and child.get("available_at", -1) >= point["available_at"]
               for child in points):
            reasons.append("FIRST_ADVANCED_TO_SECOND")
    return reasons


def consolidation_lifetime_reasons(snapshot, alert):
    """当后续的“线段”完成之后，原本的对比关系就会失效。

    此设置控制当前通知窗口，而非MACD比较的历史真实性。后续的中枢锁定无法更新更早的比较。
    """
    if alert.get("status") != "confirmed":
        return []
    terminal = (alert.get("signal_leg_unit_ids") or [None])[-1]
    units = snapshot.get("screening_segments") or []
    index = next((i for i, unit in enumerate(units) if unit.get("unit_id") == terminal), None)
    if index is None:
        return ["CONSOLIDATION_SIGNAL_SEGMENT_MISSING"]
    cutoff = snapshot.get("source_closed_at")
    if any(unit.get("locked") is True and type(unit.get("available_at")) is int
           and type(cutoff) is int and unit["available_at"] <= cutoff for unit in units[index + 1:]):
        return ["CONSOLIDATION_FOLLOWING_SEGMENT_COMPLETED"]
    return []


def confirmation_catalog(snapshot):
    """遵循结构锚点的立即反向源单元。

    一个已确认的点需要将其anchor/return单位锁定。
    其选择窗口在下一个单位锁定时结束。价格锚点可能位于一个单位或更早的走势中，因此新的证据使用单位ID。
    只有那些能够明确识别出载体的几何信息才被视作有效的证据；仅仅图表线条的样式并不能作为完成证据。
    """
    native = next((level for level in snapshot.get("levels", ())
                   if level.get("structural_level", 0) == 0), {})
    points = [p for p in native.get("points", ()) if is_confirmed(p)]
    if not points:
        return {}
    cutoff = snapshot.get("source_closed_at")
    units = snapshot.get("screening_segments")
    legacy = units is None
    roles = {}
    if legacy:
        for center in native.get("centers", ()):
            for role in [*center.get("establishment_segments", ()),
                         center.get("lifecycle_leaving_segment"), center.get("completion_return_segment")]:
                if isinstance(role, dict) and role.get("unit_id"):
                    roles[role["unit_id"]] = role
        try:
            quantum = Decimal(str(snapshot["structure_price_quantum"]))
            units = []
            for line in snapshot.get("chart", {}).get("xds", ()):
                start, end = line["points"]
                units.append({"start_time": start["time"], "end_time": end["time"],
                              "start_tick": _tick(start["price"], quantum), "end_tick": _tick(end["price"], quantum),
                              "direction": "up" if end["price"] > start["price"] else "down",
                              "locked": line.get("locked"), "forming": line.get("state") == "forming"})
        except (KeyError, TypeError, ValueError, ArithmeticError):
            units = []
    if not isinstance(units, list) or any(not isinstance(u, dict) for u in units):
        return {}
    by_id = {}
    by_end = {}
    for index, unit in enumerate(units):
        by_id.setdefault(unit.get("unit_id"), []).append(index)
        by_end.setdefault((unit.get("end_time"), unit.get("end_tick")), []).append(index)
    result = {}
    for point in points:
        record = {"state": "unavailable", "source_closed_at": cutoff,
                  "anchor_unit_id": point.get("anchor_unit_id")}
        result[point["point_id"]] = record
        if (not isinstance(point.get("anchor_unit_id"), str) or not point["anchor_unit_id"]
                or point.get("side") not in {"buy", "sell"}
                or point.get("source_kind") != "segment" or point.get("structural_level") != 0):
            continue
        positions = by_id.get(point.get("anchor_unit_id"), []) if not legacy else []
        if legacy:
            role = roles.get(point.get("anchor_unit_id"))
            if role and role.get("end_time") is not None and role.get("end_tick") is not None:
                positions = by_end.get((role["end_time"], role["end_tick"]), [])
            elif (point.get("anchor_unit_id") and
                  point.get("price_anchor_unit_id", point["anchor_unit_id"]) == point["anchor_unit_id"]):
                positions = by_end.get((point.get("anchor_at"), point.get("anchor_tick")), [])
        if len(positions) != 1:
            continue
        anchor = units[positions[0]]
        construction = snapshot.get("segment_construction") or {}
        tail = construction.get("tail") or {}
        # 永远不要让某个已绘制的旧投影覆盖掉该点直接完成的锚点所关联的未解决区间。
        if (construction.get("status") == "unresolved" and anchor.get("locked") is True
                and anchor.get("forming") is False
                and tail.get("start_time") == anchor.get("end_time")
                and tail.get("direction") == ("up" if point.get("side") == "buy" else "down")
                and type(cutoff) is int and tail.get("available_at") == cutoff):
            try:
                start_tick = _tick(tail["start_price"], Decimal(str(snapshot["structure_price_quantum"])))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            if start_tick == anchor.get("end_tick"):
                record.update(state="unresolved", unresolved_tail=dict(tail))
                continue
        if positions[0] + 1 >= len(units):
            continue
        anchor, segment = units[positions[0]:positions[0] + 2]
        direction = "up" if point.get("side") == "buy" else "down"
        times = [anchor.get("start_time"), anchor.get("end_time"), segment.get("end_time")]
        if (type(cutoff) is not int or any(type(t) is not int for t in times)
                or not times[0] < times[1] < times[2] <= cutoff
                or anchor.get("locked") is not True or anchor.get("forming") is not False
                or segment.get("start_time") != anchor["end_time"]
                or segment.get("start_tick") != anchor.get("end_tick")
                or anchor.get("direction") == direction or segment.get("direction") != direction
                or type(segment.get("locked")) is not bool or type(segment.get("forming")) is not bool
                or (segment["locked"] and segment["forming"])
                or not anchor["end_time"] <= point["confirmed_at"] <= cutoff):
            continue
        if not legacy:
            locked_at = segment.get("confirmed_at")
            anchor_locked_at = anchor.get("confirmed_at")
            if (type(anchor_locked_at) is not int or not anchor["end_time"] <= anchor_locked_at <= point["confirmed_at"]
                    or segment["locked"] and (type(locked_at) is not int or not segment["end_time"] <= locked_at <= cutoff)
                    or not segment["locked"] and locked_at is not None
                    or any(
                        "available_at" in unit and (
                            type(unit["available_at"]) is not int
                            or unit["available_at"] > cutoff
                        ) for unit in (anchor, segment)
                    )):
                continue
        record.update(state="completed" if segment["locked"] else "in_progress", segment=dict(segment))
    return result


def point_timing(snapshot, point):
    units = {u['unit_id']: u for u in snapshot.get('screening_segments', ())}
    unit = units.get(point.get('anchor_unit_id'), {})
    center = next((c for c in snapshot.get('levels', [{}])[0].get('centers', ())
                   if c.get('center_id') == point.get('center_id')), {})
    causal = snapshot.get('source_causal_evidence', {})
    pivot = causal.get('pivots', {}).get(center.get('native_id'), {})
    known = point.get('available_at')
    if known == unit.get('available_at'):
        limiting = ('characteristic_fractal' if point.get('anchor_unit_id') in causal.get('segment_end_proofs', {})
                    else 'segment_commit')
    elif known == pivot.get('body_known_at'):
        limiting = 'selected_center_body'
    elif known == (point.get('source_turn_witness') or {}).get('known_at'):
        limiting = 'center_turn'
    else:
        limiting = 'structural_dependencies'
    positions = {u['unit_id']: i for i, u in enumerate(snapshot.get('screening_segments', ()))}
    position = positions.get(point.get('anchor_unit_id'))
    sequence = snapshot.get('screening_segments', ())
    successor = sequence[position + 1] if position is not None and position + 1 < len(sequence) else {}
    ended = successor.get('available_at') if successor.get('locked') is True else None
    return {'schema': 'confirmation-timing-v1', 'anchor_at': point.get('anchor_at'),
            'segment_available_at': unit.get('available_at'),
            'center_core_available_at': pivot.get('known_at'),
            'center_body_available_at': pivot.get('body_known_at'),
            'structure_available_at': known, 'limiting_evidence': limiting,
            'successor_completed_at': ended,
            'window_ended_at_confirmation': type(ended) is int and type(known) is int and ended <= known}


def with_lower(timing, point, witness, *, confirmed):
    main_at = point['available_at']
    lower_at = witness['available_at'] if witness is not None else None
    return {**(timing or {}), 'schema': 'confirmation-timing-v1', 'anchor_at': point['anchor_at'],
            'structure_available_at': main_at, 'lower_available_at': lower_at,
            'joint_available_at': max(main_at, lower_at) if confirmed and lower_at is not None else None,
            'lower_additional_seconds': max(0, lower_at - main_at) if lower_at is not None else None}


def confirmed_minute_buy_points(
    snapshot: dict, *, known_from: int,
) -> tuple[dict, ...]:
    """按可知时刻取出窗口内已确认的 1 分钟买点，供冻结证据复核。"""
    if (
        snapshot.get("source_frequency") != "1m"
        or not snapshot.get("symbol")
        or not snapshot.get("price_basis_revision")
        or type(snapshot.get("source_closed_at")) is not int
        or type(known_from) is not int
        or known_from > snapshot["source_closed_at"]
    ):
        raise ValueError("1 分钟结构或观察窗口无效")
    output = []
    for level in snapshot.get("levels", ()):
        for point in level.get("points", ()):
            known_at = point.get("available_at")
            if (
                point.get("status") != "confirmed"
                or point.get("point_type") not in {"1buy", "2buy", "3buy"}
                or point.get("side") != "buy"
                or point.get("source_kind") != "segment"
                or point.get("structural_level") != 0
                or point.get("price_basis_revision")
                != snapshot["price_basis_revision"]
                or type(point.get("anchor_at")) is not int
                or type(point.get("anchor_tick")) is not int
                or type(known_at) is not int
                or not known_from <= known_at <= snapshot["source_closed_at"]
            ):
                continue
            output.append({
                "status": "lower_formal_buy_point_only",
                "symbol": snapshot["symbol"],
                "source_frequency": "1m",
                "price_basis_revision": snapshot["price_basis_revision"],
                "point_id": point["point_id"],
                "point_type": point["point_type"],
                "anchor_at": point["anchor_at"],
                "anchor_tick": point["anchor_tick"],
                "known_at": known_at,
                "source_closed_at": snapshot["source_closed_at"],
                "source_snapshot_revision": snapshot.get("snapshot_revision"),
                "tradable": False,
            })
    return tuple(sorted(output, key=lambda item: (item["known_at"], item["point_id"])))


CENTER_SEQUENCE_SCHEMA = 'native-first-center-sequence-v2'


class CenterSequences:
    def __init__(self, snapshot, source_valid):
        self.snapshot = snapshot
        self.source_valid = source_valid
        self.units = {u['unit_id']: u for u in snapshot.get('screening_segments', [])}
        self.positions = {u['unit_id']: i for i, u in enumerate(snapshot.get('screening_segments', []))}
        self.centers = snapshot['levels'][0].get('centers', [])
        self.points = snapshot['levels'][0].get('points', [])
        self._bodies = {}

    def _body(self, center, known_at):
        key = center['center_id'], known_at
        if key not in self._bodies:
            self._bodies[key] = _native_center_body_source_valid(
                self.snapshot, center, self.units, self.positions, known_at)
        return self._bodies[key]

    def assess(self, point):
        if point.get('point_type') not in {'3buy', '3sell'}:
            return None
        side = point['side']
        direction = 'up' if side == 'buy' else 'down'
        known = point.get('available_at')
        output = {'schema': CENTER_SEQUENCE_SCHEMA, 'scope': 'native_operating_sequence',
                  'direction': direction, 'state': 'unverified', 'ordinal': None,
                  'minimum_ordinal': None, 'center_id': point.get('center_id'),
                  'known_at': known, 'origin_center_id': None, 'origin_witness': None,
                  'symbol': self.snapshot.get('symbol'), 'frequency': self.snapshot.get('source_frequency'),
                  'origin_center_started_at': None,
                  'preceding_center_ids': [], 'reason': 'SEQUENCE_HISTORY_UNVERIFIED'}
        try:
            return self._assess(point, output)
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            return {**output, 'state': 'unverified', 'ordinal': None, 'reason': 'SEQUENCE_METADATA_INCOMPLETE'}

    def _assess(self, point, output):
        known = output['known_at']
        direction = output['direction']
        opposite = 'down' if direction == 'up' else 'up'
        if (type(known) is not int or known > self.snapshot['source_closed_at']
                or self.snapshot.get('analysis_scope') != 'native_centers'
                or self.source_valid.get(point.get('point_id')) is not True):
            return output
        ids = [c['center_id'] for c in self.centers]
        if len(ids) != len(set(ids)) or point['center_id'] not in ids:
            return output
        # 一个当前快照可能包含后续的中枢。它们绝不能改变在此点自身available_at上所能确立的内容。
        target_index = ids.index(point['center_id'])
        centers = self.centers[:target_index + 1]
        clocks = [c['points'][0]['time'] for c in centers]
        if clocks != sorted(clocks) or len(set(clocks)) != len(clocks):
            return output
        departures = {}
        for candidate in self.points:
            if (candidate.get('point_type') in {'3buy', '3sell'} and candidate.get('status') == 'confirmed'
                    and type(candidate.get('available_at')) is int and candidate['available_at'] <= known
                    and self.source_valid.get(candidate.get('point_id')) is True):
                departures[candidate['center_id']] = candidate
        previous, previous_valid = None, False
        origin_witness = None
        active = []
        uncertain = False
        for center in centers:
            identity = center['center_id']
            valid = self._body(center, known)
            prior = departures.get(previous['center_id']) if previous else None
            prior_direction = ('up' if prior['point_type'] == '3buy' else 'down') if prior else None
            separated_opposite = bool(previous and valid and previous_valid and (
                center['envelope']['gg_tick'] < previous['envelope']['dd_tick'] if direction == 'up'
                else center['envelope']['dd_tick'] > previous['envelope']['gg_tick']))
            if separated_opposite and prior_direction == opposite:
                origin_witness = {'kind': 'opposite_departure_and_separated_centers',
                                  'center_ids': [previous['center_id'], identity],
                                  'departure_point_id': prior['point_id'],
                                  'departure_available_at': prior['available_at']}
                active = []
                uncertain = False
            is_target = identity == point['center_id']
            event = departures.get(identity)
            if not valid or (not is_target and event is None):
                # 一个“缺口”可以隐藏一个重置点。只需计算其后的所有可验证的“后缀”数量，而无需为这些“后缀”指定一个绝对的“起点”。
                active = []
                origin_witness = None
                uncertain = True
                previous, previous_valid = center, valid
                continue
            observed_direction = ('up' if event['point_type'] == '3buy' else 'down') if event else None
            if is_target or active or observed_direction == direction:
                active.append(identity)
            if is_target:
                output.update(origin_center_id=active[0] if active else None,
                              origin_witness=origin_witness,
                              preceding_center_ids=active[:-1])
                if active:
                    output['origin_center_started_at'] = next(c['points'][0]['time'] for c in centers if c['center_id'] == active[0])
                if len(active) > 1:
                    output.update(state='later', minimum_ordinal=len(active),
                                  ordinal=len(active) if origin_witness else None,
                                  reason='EARLIER_CENTER_IN_OPERATING_SEQUENCE')
                elif origin_witness:
                    output.update(state='first', ordinal=1, minimum_ordinal=1,
                                  reason='VERIFIED_FIRST_AFTER_OPPOSITE_SEQUENCE')
                elif uncertain:
                    output['reason'] = 'SEQUENCE_CAUSAL_GAP'
                return output
            previous, previous_valid = center, valid
        return output


def first_verified(sequence):
    if not isinstance(sequence, dict):
        return False
    witness = sequence.get('origin_witness') or {}
    return (sequence.get('schema') == CENTER_SEQUENCE_SCHEMA and sequence.get('state') == 'first'
            and type(sequence.get('ordinal')) is int and sequence['ordinal'] == 1
            and isinstance(witness, dict) and witness.get('kind') == 'opposite_departure_and_separated_centers'
            and isinstance(witness.get('center_ids'), list) and len(witness['center_ids']) == 2
            and all(isinstance(value, str) and value for value in witness['center_ids'])
            and witness['center_ids'][0] != witness['center_ids'][1]
            and isinstance(witness.get('departure_point_id'), str) and bool(witness['departure_point_id'])
            and type(witness.get('departure_available_at')) is int and type(sequence.get('known_at')) is int
            and witness['departure_available_at'] <= sequence['known_at']
            and sequence.get('origin_center_id') == sequence.get('center_id')
            and sequence.get('preceding_center_ids') == [])


def history_detail(point, points, following, valid):
    reasons = native_selection_lifetime_reasons(point, points, following, valid)
    if point.get('point_type') not in {'1buy', '1sell'} or not reasons:
        return None
    successors = [{key: p.get(key) for key in ('point_id', 'point_type', 'anchor_at', 'available_at')}
                  for p in points if p.get('parent_point_id') == point['point_id']
                  and p.get('point_type') == ('2buy' if point['side'] == 'buy' else '2sell')
                  and p.get('status') == 'confirmed' and valid.get(p.get('point_id')) is True
                  and p.get('anchor_at', 0) > point['anchor_at']
                  and p.get('available_at', 0) >= point['available_at']]
    return {'reasons': reasons, 'successors': successors,
            'simultaneous_confirmation': any(p['available_at'] == point['available_at'] for p in successors)}


def review_history(snapshot, frame, rejected, reviewed, review, code, frequency):
    from chanlun.screening.rules import PointSourceValidator
    if not any(item.get('point', {}).get('point_type') in {'1buy', '1sell'}
               and set(item.get('reasons', [])) & {'FIRST_ADVANCED_TO_SECOND', 'CONFIRMING_SEGMENT_COMPLETED'}
               for item in rejected):
        return [], False
    points = snapshot['levels'][0].get('points', [])
    centers = {c['center_id']: c for c in snapshot['levels'][0].get('centers', [])}
    following = confirmation_catalog(snapshot)
    check = PointSourceValidator(snapshot, centers, snapshot['screening_segments']).valid
    valid = {p['point_id']: check(p) for p in points}
    candidates, pending, details = [], [], {}
    for item in rejected:
        point = item.get('point') or {}
        if point.get('status') != 'confirmed' or not valid.get(point.get('point_id')):
            continue
        detail = history_detail(point, points, following, valid)
        if detail is None or not set(item.get('reasons', [])) <= {'FIRST_ADVANCED_TO_SECOND', 'CONFIRMING_SEGMENT_COMPLETED'}:
            continue
        child = {'point': deepcopy(point), 'center': deepcopy(centers[point['center_id']]), 'reasons': []}
        details[point['point_id']] = detail
        checks = reviewed.get(candidate_signature(child))
        if checks and all(checks.get(key) is True for key in REPLAY_CHECKS):
            candidates.append({**child, 'audit': dict(checks)})
        else:
            pending.append(child)
    if pending:
        accepted, _ = review(snapshot, frame, pending, code, frequency)
        for candidate in accepted:
            reviewed[candidate_signature(candidate)] = dict(candidate['audit'])
        candidates.extend(accepted)
    return [{**candidate, 'historical_only': True, 'selection_status': 'historical',
             'history': details[candidate['point']['point_id']]} for candidate in candidates], bool(pending)
