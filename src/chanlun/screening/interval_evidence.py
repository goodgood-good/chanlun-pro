"""读取旧批次冻结的跨周期证据，复核当时的选股资格。"""

from __future__ import annotations
from chanlun.screening.confirmation import is_confirmed
from chanlun.screening.cache import REPLAY_CHECKS
from copy import deepcopy

import math
import re
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from chanlun.core import STRUCTURE_ENGINE
from chanlun.core.types.structure import stable_structure_id


# 历史提醒按价格基准和三笔成员生成身份。
_STROKE_COMPARISON_ID_NAMESPACE = 'source-internal-stroke-comparison-v1'


def _connected(a, b, c):
    return (a['direction'] == c['direction'] != b['direction']
            and all(x['end_time'] == y['start_time'] and x['end_tick'] == y['start_tick']
                    for x, y in ((a, b), (b, c))))


def internal_stroke_evidence_valid(snapshot, alert):
    try:
        if (snapshot.get('source_engine') != STRUCTURE_ENGINE or snapshot.get('source_frequency') != '1m'
                or alert.get('schema') != 'lower-stroke-comparison-v1'
                or alert.get('signal_type') != 'internal_stroke_divergence'
                or alert.get('source_kind') != 'stroke_observation' or alert.get('structural_level') != 0
                or alert.get('status') != 'confirmed' or alert.get('formal_point_issued') is not False
                or alert.get('tradable') is not False or alert.get('strength_source') != 'macd_htf'
                or alert.get('strength_frequency') != '5m'
                or alert.get('evidence_scope') != 'lower_internal_stroke_comparison'
                or alert.get('comparison_form') != 'stroke_internal'
                or alert.get('price_basis_revision') != snapshot['price_basis_revision']):
            return False
        units = snapshot['screening_strokes']
        positions = {u['unit_id']: i for i, u in enumerate(units)}
        ids = alert['source_unit_ids']
        if len(positions) != len(units) or len(ids) != 3 or len(set(ids)) != 3:
            return False
        indexes = [positions[key] for key in ids]
        if indexes != list(range(indexes[0], indexes[0] + 3)):
            return False
        a, b, c = chain = [units[i] for i in indexes]
        for unit in chain:
            if (any(type(unit.get(k)) is not int for k in ('start_time', 'end_time', 'start_tick', 'end_tick',
                                                         'low_tick', 'high_tick', 'confirmed_at', 'available_at'))
                    or not unit['start_time'] < unit['end_time'] <= unit['confirmed_at'] == unit['available_at'] <= snapshot['source_closed_at']
                    or unit.get('source_kind') != 'stroke_observation' or unit.get('structural_level') != 0
                    or unit.get('price_basis_revision') != snapshot['price_basis_revision']
                    or unit.get('locked') is not True or unit.get('forming') is not False
                    or unit['direction'] != ('up' if unit['end_tick'] > unit['start_tick'] else 'down')
                    or unit['start_tick'] == unit['end_tick']
                    or (unit['low_tick'], unit['high_tick']) != (min(unit['start_tick'], unit['end_tick']), max(unit['start_tick'], unit['end_tick']))):
                return False
            if unit['unit_id'] != stable_structure_id('source-completed-stroke-v1', snapshot['symbol'], '1m',
                    snapshot['price_basis_revision'], unit['start_time'], unit['end_time'], unit['start_tick'], unit['end_tick']):
                return False
        low, high = max(u['low_tick'] for u in chain), min(u['high_tick'] for u in chain)
        area_a, area_c = alert['macd_area_a'], alert['macd_area_c']
        return bool(
            _connected(a, b, c) and low <= high
            and (c['end_tick'] > a['high_tick'] if c['direction'] == 'up' else c['end_tick'] < a['low_tick'])
            and alert['direction'] == c['direction'] and alert['anchor_at'] == c['end_time']
            and alert['anchor_tick'] == c['end_tick'] and alert['price_anchor_unit_id'] == c['unit_id']
            and alert['compare_leg_unit_ids'] == [a['unit_id']] and alert['signal_leg_unit_ids'] == [c['unit_id']]
            and alert['analogue_overlap'] == {'low_tick': low, 'high_tick': high}
            and alert.get('price_extreme_confirmed') is True
            and type(alert['available_at']) is int and alert['confirmed_at'] == alert['available_at'] == max(u['available_at'] for u in chain)
            and alert.get('rule_basis', _STROKE_COMPARISON_ID_NAMESPACE) == _STROKE_COMPARISON_ID_NAMESPACE
            and alert['alert_id'] == stable_structure_id(_STROKE_COMPARISON_ID_NAMESPACE, snapshot['price_basis_revision'], ids)
            and all(type(v) in (float, int) and math.isfinite(v) for v in (area_a, area_c, alert['macd_area_ratio']))
            and 0 < area_c < area_a and math.isclose(alert['macd_area_ratio'], area_c / area_a, rel_tol=1e-12)
        )
    except (KeyError, ValueError, TypeError, IndexError, ZeroDivisionError):
        return False


CN = ZoneInfo('Asia/Shanghai')


def a_share_opening(snapshot, stamp, *, minute):
    if type(stamp) is not int or not re.fullmatch(r'(?:SH|SZ|BJ)\.\d{6}', str(snapshot.get('symbol', ''))):
        return False
    clock = datetime.fromtimestamp(stamp, CN)
    return (clock.hour, clock.minute, clock.second) == (9, minute, 0)


def interval_contains(interval, stamp, *, pivot=False):
    left, right = ('pivot_after', 'pivot_through') if pivot else ('start_after', 'end_at')
    inclusive = interval.get('pivot_start_inclusive' if pivot else 'start_inclusive') is True
    return type(stamp) is int and (interval[left] <= stamp if inclusive else interval[left] < stamp) and stamp <= interval[right]


def minute_start(snapshot, stamp):
    return stamp if a_share_opening(snapshot, stamp, minute=30) else stamp - 60


def payload(candidate):
    return candidate.get('point') or candidate['alert']


def identity(candidate):
    value = payload(candidate)
    return value.get('point_id') or value['alert_id']


def order(candidate):
    return payload(candidate)['available_at'], identity(candidate)


def catalog(snapshot):
    from chanlun.screening.rules import PointSourceValidator
    from chanlun.screening.consolidation import native_consolidation_source_valid
    centers = {c['center_id']: c for c in snapshot['levels'][0].get('centers', [])}
    confirmed = [p for p in snapshot['levels'][0].get('points', [])
                 if p.get('status') == 'confirmed' and p.get('evidence_scope') == 'native_center_signal']
    checks = PointSourceValidator(snapshot, centers, snapshot['screening_segments']).validate_all(confirmed)
    points = [{'point': p, 'center': centers.get(p['center_id']), 'reasons': []}
              for p in confirmed if checks[p['point_id']]]
    comparisons = [{'alert': a, 'reasons': []} for a in snapshot.get('native_consolidation_alerts', [])
                   if a.get('status') == 'confirmed' and native_consolidation_source_valid(snapshot, a)]
    internal = [{'alert': a, 'reasons': []} for a in snapshot.get('interval_stroke_alerts', ())
                if internal_stroke_evidence_valid(snapshot, a)]
    return points + comparisons + internal


def assess(main, point, lower, candidates, interval):
    if (main.get('analysis_scope') != 'native_centers' or lower.get('analysis_scope') != 'native_centers'
            or lower.get('source_frequency') != '1m' or lower.get('symbol') != main.get('symbol')
            or lower.get('source_closed_at') != main.get('source_closed_at')
            or lower.get('price_basis_revision') != main.get('price_basis_revision')
            or Decimal(str(lower.get('structure_price_quantum'))) != Decimal(str(main.get('structure_price_quantum')))):
        raise ValueError('LOWER_CONTEXT_MISMATCH')
    history_start = interval['start_after'] + (0 if interval.get('start_inclusive') else 60)
    if type(lower.get('source_started_at')) is not int or lower['source_started_at'] > history_start:
        raise ValueError('LOWER_HISTORY_INCOMPLETE')
    units = lower.get('screening_segments', [])
    positions = {u['unit_id']: i for i, u in enumerate(units)}
    by_id = {u['unit_id']: u for u in units}
    counts = {name: 0 for name in ('sources', 'direction', 'inside_interval', 'inside_pivot', 'same_price', 'contained')}
    matches = []
    for candidate in candidates:
        value = payload(candidate)
        counts['sources'] += 1
        local = 'alert' in candidate
        stroke = local and value.get('signal_type') == 'internal_stroke_divergence'
        if stroke:
            if not internal_stroke_evidence_valid(lower, value):
                continue
        side = ('buy' if value.get('direction') == 'down' else 'sell') if local else value.get('side')
        if (value.get('status') != 'confirmed' or side != point['side']
                or value.get('source_kind') != ('stroke_observation' if stroke else 'segment') or value.get('structural_level') != 0
                or value.get('price_basis_revision') != main['price_basis_revision']
                or not value['anchor_at'] <= value['available_at'] <= lower['source_closed_at']):
            continue
        if not local and (value.get('evidence_scope') != 'native_center_signal'
                or point['point_type'].startswith('1') and (
                    value.get('point_type') != '1' + point['side']
                    or (value.get('divergence') or {}).get('kind') != 'native_two_center_divergence')
                or value.get('point_type') not in {n + point['side'] for n in ('1', '2', '3')}):
            continue
        counts['direction'] += 1
        if not interval_contains(interval, value['anchor_at']):
            continue
        counts['inside_interval'] += 1
        if not interval_contains(interval, value['anchor_at'], pivot=True):
            continue
        counts['inside_pivot'] += 1
        if value.get('anchor_tick') != point['anchor_tick']:
            continue
        counts['same_price'] += 1
        if local:
            # 两者比较腿，以及每一个连接单元，必须属于父点的实际离开/第一次回试/第一次返回。
            identifiers = [*value.get('compare_leg_unit_ids', []), *value.get('signal_leg_unit_ids', [])]
        elif value.get('point_type', '').startswith('1'):
            identifiers = (value.get('divergence') or {}).get('signal_leg_unit_ids', [])
        else:
            # 正式的较低级别second/third点数拥有自己的完整回试过程。
            # 其终点 alone 无法确定此回试属于父点的区间。其更早的父/中枢可能位于外部；约束实际终端载体，而非无关历史。
            identifiers = [value.get('price_anchor_unit_id') or value.get('anchor_unit_id')]
        source_units = lower.get('screening_strokes', ()) if stroke else units
        source_positions = {u['unit_id']: i for i, u in enumerate(source_units)} if stroke else positions
        source_by_id = {u['unit_id']: u for u in source_units} if stroke else by_id
        if not identifiers or any(key not in source_by_id for key in identifiers):
            continue
        left, right = min(source_positions[k] for k in identifiers), max(source_positions[k] for k in identifiers)
        legs = source_units[left:right + 1]
        if (minute_start(lower, legs[0]['start_time']) < interval['start_after']
                or legs[-1]['end_time'] > interval['leg_end_at']):
            continue
        if local and (any(u.get('locked') is not True or u.get('available_at', lower['source_closed_at'] + 1) > lower['source_closed_at'] for u in legs)
                      or any(a['end_time'] != b['start_time'] or a['end_tick'] != b['start_tick']
                             or a['direction'] == b['direction'] for a, b in zip(legs, legs[1:]))):
            continue
        counts['contained'] += 1
        matches.append(candidate)
    matches.sort(key=order)
    reason = ('LOWER_MATCHED' if matches else 'LOWER_NO_CORRESPONDING_STRUCTURE' if not counts['inside_interval']
              else 'LOWER_PIVOT_WINDOW_MISMATCH' if not counts['inside_pivot']
              else 'LOWER_PIVOT_PRICE_MISMATCH' if not counts['same_price'] else 'LOWER_LEGS_OUTSIDE_INTERVAL')
    diagnostics = {'schema': 'lower-interval-assessment-v2', 'checked_at': lower['source_closed_at'],
                   'reason': reason, 'counts': counts}
    if lower.get('native_consolidation_error'):
        diagnostics['warnings'] = ['LOWER_INTERNAL_COMPARISON_UNAVAILABLE']
    if lower.get('interval_stroke_error'):
        diagnostics.setdefault('warnings', []).append('LOWER_INTERNAL_STROKE_UNAVAILABLE')
    return matches, diagnostics


STRATEGY = "5m_with_1m_confirmation"
MAIN_FREQUENCY = "5m"
CONFIRMATION_FREQUENCY = "1m"


def main_interval(snapshot, point):
    """确定 5 分钟信号的实际末段区间，价格拐点所在 K 线向前覆盖五分钟。"""
    if (snapshot.get("source_frequency") != MAIN_FREQUENCY
            or point.get("source_kind") != "segment" or point.get("structural_level") != 0):
        raise ValueError("组合确认主信号必须来自 5m 原生线段")
    units = snapshot.get("screening_segments", [])
    indices = {u["unit_id"]: i for i, u in enumerate(units)}
    first = point["point_type"] in {"1buy", "1sell"}
    identifiers = ((point.get("divergence") or {}).get("signal_leg_unit_ids", []) if first
                   else [point.get("anchor_unit_id")])
    positions = [indices.get(identifier) for identifier in identifiers]
    if (not positions or any(i is None for i in positions)
            or positions != list(range(positions[0], positions[0] + len(positions)))):
        raise ValueError("缺少 5m 离开或首次回试区间的连续线段证据")
    selected = [units[i] for i in positions]
    anchor = point["anchor_at"]
    start = selected[0]["start_time"] - 300
    if not start < anchor <= selected[-1]["end_time"]:
        raise ValueError("5m 价格拐点不在对应的离开或回试区间内")
    return {"kind": "terminal_departure" if first else "first_retest",
            "unit_ids": identifiers, "start_after": start, "end_at": anchor,
            "pivot_after": anchor - 300, "pivot_through": anchor,
            "start_inclusive": a_share_opening(snapshot, selected[0]['start_time'], minute=35),
            "pivot_start_inclusive": a_share_opening(snapshot, anchor, minute=35),
            "anchor_tick": point["anchor_tick"]}


def matching_confirmations(main_snapshot, point, lower_snapshot, candidates):
    """匹配终端走势背驰或在5m回试中的同侧点。"""
    interval = main_interval(main_snapshot, point)
    if (lower_snapshot.get("symbol") != main_snapshot.get("symbol")
            or lower_snapshot.get("source_frequency") != CONFIRMATION_FREQUENCY
            or lower_snapshot.get("source_closed_at") != main_snapshot.get("source_closed_at")
            or lower_snapshot.get("price_basis_revision") != main_snapshot.get("price_basis_revision")
            or Decimal(str(lower_snapshot.get("structure_price_quantum")))
            != Decimal(str(main_snapshot.get("structure_price_quantum")))):
        raise ValueError("5m 与 1m 的标的、截止时间或价格基准不一致")
    if (type(lower_snapshot.get("source_started_at")) is not int
            or lower_snapshot["source_started_at"] > interval["start_after"] + 60):
        raise ValueError("1m 历史未覆盖完整的 5m 离开或回试区间，不能判断区间内确认")
    matches = []
    for candidate in candidates:
        lower = candidate["point"]
        if (lower.get("source_kind") != "segment" or lower.get("structural_level") != 0
                or lower.get("side") != point["side"]
                or lower.get("price_basis_revision") != main_snapshot["price_basis_revision"]
                or lower.get("point_type") not in {"1" + point["side"], "2" + point["side"], "3" + point["side"]}
                or not interval_contains(interval, lower['anchor_at'])
                or not lower["anchor_at"] <= lower["available_at"] <= lower_snapshot["source_closed_at"]):
            continue
        if (point["point_type"].startswith("1")
                and (lower.get("point_type") != "1" + point["side"]
                     or (lower.get("divergence") or {}).get("kind") != "trend"
                     or not interval_contains(interval, lower['anchor_at'], pivot=True)
                     or lower["anchor_tick"] != point["anchor_tick"]
                     or type(lower.get("dependency_from")) is not int
                     or lower["dependency_from"] <= interval["start_after"])):
            continue
        matches.append(candidate)
    # 每个完成的主点对应一个可复现的关联。等待点不会取代目标区间内已确认的低位反转。
    matches.sort(key=lambda item: (not is_confirmed(item["point"]),
                                  item["point"]["available_at"], item["point"]["point_type"],
                                  item["point"]["point_id"]))
    return interval, matches


def attach_confirmation(candidate, interval, lower):
    """保持不可变的图表点与组合选择状态分开。"""
    point = candidate["point"]
    lower_confirmed = lower is not None and is_confirmed(lower["point"])
    missing = list(point.get("missing_conditions", []))
    if not lower_confirmed:
        missing.append("lower_1m_confirmation")
    ready = is_confirmed(point) and lower_confirmed
    return {**candidate,
            "selection_status": "confirmed" if ready else "approaching",
            "selection_available_at": max(point["available_at"], lower["point"]["available_at"] if lower else 0),
            "selection_missing_conditions": missing,
            "reasons": list(dict.fromkeys([*candidate.get("reasons", []), *([] if lower_confirmed else [PENDING])])),
            "nested_confirmation": {"strategy": STRATEGY, "frequency": CONFIRMATION_FREQUENCY,
                                    "state": "confirmed" if lower_confirmed else "waiting",
                                    "interval": interval, "point": lower["point"] if lower else None,
                                    "audit": dict(lower.get("audit", {})) if lower else {}}}


def is_nested_observation(item):
    if item.get('nested_confirmation', {}).get('policy') == ARCHIVED_POLICY:
        return (item.get('selection_status') == 'approaching'
                and item.get('point', {}).get('evidence_scope') == 'native_center_signal'
                and bool(item.get('selection_missing_conditions'))
                and (set(item.get('reasons', [])) in ({PENDING}, {'NOT_CONFIRMED', PENDING})
                     or set(item.get('reasons', [])) == {'NOT_CONFIRMED'}
                     and item.get('point', {}).get('status') == 'approaching'
                     and item.get('nested_confirmation', {}).get('state') == 'confirmed'))
    return (item.get("nested_confirmation", {}).get("strategy") == STRATEGY
            and item.get("point", {}).get("source_kind") == "segment"
            and item.get("point", {}).get("structural_level") == 0
            and item.get("selection_status") == "approaching"
            and bool(item.get("selection_missing_conditions"))
            and bool(item.get("reasons"))
            and set(item["reasons"]) <= {"NOT_CONFIRMED", PENDING})


def saved_confirmation_valid(candidate, main_snapshot, lower_snapshot):
    """按保存时的策略与截止时刻核对多周期关系。"""
    record = candidate.get("nested_confirmation", {})
    if record.get('policy') == ARCHIVED_POLICY:
        return saved_binding_valid(candidate, main_snapshot, lower_snapshot)
    if record.get("strategy") != STRATEGY:
        return False
    try:
        from chanlun.screening.rules import point_semantic_reasons
        point_catalog = {p["point_id"]: p for level in lower_snapshot["levels"] for p in level.get("points", [])}
        center_catalog = {c["center_id"]: c for level in lower_snapshot["levels"] for c in level.get("centers", [])}
        interval, matches = matching_confirmations(
            main_snapshot, candidate["point"], lower_snapshot,
            lower_snapshot.get("screening_interval_signals", []))
        lower = matches[0] if matches else None
        if lower is not None and (point_catalog.get(lower["point"]["point_id"]) != lower["point"]
                                  or point_semantic_reasons(lower["point"], point_catalog, center_catalog)):
            return False
        if lower is not None and is_confirmed(lower["point"]):
            if not all(lower.get("audit", {}).get(k) is True for k in REPLAY_CHECKS):
                return False
        expected = attach_confirmation({"point": candidate["point"]}, interval, lower)
        return all(candidate.get(k) == expected[k] for k in (
            "nested_confirmation", "selection_status", "selection_available_at", "selection_missing_conditions"))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False


ARCHIVED_POLICY = '30m_background_5m_trade_1m_short_v2'
ARCHIVED_ROLES = {'30m': 'background', '5m': 'trade', '1m': 'short_term'}
PENDING = 'LOWER_CONFIRMATION_PENDING'
NONHOLDING_BUY = 'nonholding_5m_buy'


def nonholding_buy_selection(point):
    """在普通点审核之后，主线路的选择字段已经确定。"""
    return {'timeframe_policy': ARCHIVED_POLICY, 'operating_role': 'trade', 'confirmation_mode': NONHOLDING_BUY,
            'selection_status': point['status'], 'selection_available_at': point['available_at'],
            'selection_missing_conditions': list(point.get('missing_conditions', ()))}


def interval_for(snapshot, point):
    interval = main_interval(snapshot, point)
    units = {u['unit_id']: u for u in snapshot['screening_segments']}
    interval['leg_end_at'] = units[interval['unit_ids'][-1]]['end_time']
    interval['kind'] = {'1': 'terminal_divergence', '2': 'first_retest_after_first',
                        '3': 'first_return_outside_center'}[point['point_type'][0]]
    return interval


def assess_for(main, point, lower, candidates):
    interval = interval_for(main, point)
    matches, diagnostics = assess(main, point, lower, candidates, interval)
    return interval, matches, diagnostics


def attach(candidate, interval=None, lower=None, *, data_errors=(), assessment=None):
    from chanlun.screening.confirmation import with_lower
    point = candidate['point']
    lower_ready = lower is not None and all(lower.get('audit', {}).get(key) is True for key in REPLAY_CHECKS)
    main_ready = point.get('status') == 'confirmed'
    witness = payload(lower) if lower_ready else None
    missing = list(point.get('missing_conditions', []))
    if not lower_ready:
        missing.append('lower_1m_confirmation')
    check_state = ('confirmed' if lower_ready else 'replay_failed' if 'LOWER_REPLAY_FAILED' in data_errors
                   else 'unavailable' if data_errors else 'no_match' if assessment is not None else 'not_checked')
    return {**candidate, 'timeframe_policy': ARCHIVED_POLICY, 'operating_role': 'trade',
            'confirmation_timing': with_lower(candidate.get('confirmation_timing'), point, witness,
                                              confirmed=main_ready and lower_ready),
            'selection_status': 'confirmed' if main_ready and lower_ready else 'approaching',
            'selection_available_at': max(point['available_at'], witness['available_at'] if lower_ready else 0),
            'selection_missing_conditions': list(dict.fromkeys(missing)),
            'reasons': list(dict.fromkeys([r for r in candidate.get('reasons', []) if r != PENDING]
                                         + ([] if lower_ready else [PENDING]))),
            'nested_confirmation': {'strategy': STRATEGY, 'policy': ARCHIVED_POLICY, 'frequency': '1m',
                'state': 'confirmed' if lower_ready else 'unavailable' if data_errors else 'waiting',
                'check_state': check_state, 'assessment': deepcopy(assessment),
                'interval': interval,
                'evidence_type': (('internal_stroke_divergence' if lower['alert'].get('signal_type') == 'internal_stroke_divergence'
                                   else 'internal_divergence') if 'alert' in lower else 'native_point') if lower_ready else None,
                'point': deepcopy(lower.get('point')) if lower_ready else None,
                'divergence': deepcopy(lower.get('alert')) if lower_ready else None,
                'audit': dict(lower['audit']) if lower_ready else {}, 'data_errors': list(data_errors)}}


def saved_binding_valid(candidate, main, lower):
    record = candidate.get('nested_confirmation') or {}
    try:
        if record.get('policy') != ARCHIVED_POLICY or candidate.get('timeframe_policy') != ARCHIVED_POLICY:
            return False
        try:
            interval = interval_for(main, candidate['point'])
        except (KeyError, TypeError, ValueError, ArithmeticError):
            if record.get('data_errors') != ['MAIN_INTERVAL_UNAVAILABLE']:
                return False
            expected = attach({'point': candidate['point']}, data_errors=['MAIN_INTERVAL_UNAVAILABLE'])
            return all(candidate.get(key) == expected[key] for key in (
                'nested_confirmation', 'selection_status', 'selection_available_at', 'selection_missing_conditions'))
        match, assessment = None, None
        errors = record.get('data_errors', [])
        if lower is None and not errors:
            return False
        if lower is not None:
            raw = catalog(lower)
            try:
                interval, matches, assessment = assess_for(main, candidate['point'], lower, raw)
            except ValueError as exc:
                if errors != [str(exc)]:
                    return False
                matches = []
            source = {identity(c): c for c in raw}
            eligible = {identity(c) for c in matches}
            frozen = [*lower.get('screening_interval_signals', []), *lower.get('screening_interval_divergences', [])]
            verified = []
            for child in frozen:
                key = identity(child)
                if key not in eligible:
                    continue
                original = source.get(key)
                field = 'alert' if 'alert' in child else 'point'
                if (original is None or child.get(field) != original.get(field)
                        or not all(child.get('audit', {}).get(k) is True for k in REPLAY_CHECKS)):
                    return False
                verified.append(child)
            match = min(verified, key=order) if verified else None
            if match and errors:
                return False
            if matches and not match and errors != ['LOWER_REPLAY_FAILED']:
                return False
            if not matches and errors == ['LOWER_REPLAY_FAILED']:
                return False
            if not matches and assessment and errors != assessment.get('warnings', []):
                return False
        expected = attach({'point': candidate['point']}, interval, match,
                          data_errors=errors, assessment=assessment)
        return all(candidate.get(key) == expected[key] for key in (
            'nested_confirmation', 'selection_status', 'selection_available_at', 'selection_missing_conditions'))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False


def background(snapshot, *, side, expected_cutoff, as_of=None, price_basis=None):
    """用相邻 30 分钟中枢标注风险背景，5 分钟反转按自身证据判定。"""
    from chanlun.screening.center_evidence import _native_center_body_source_valid
    if (snapshot is None or snapshot.get('source_frequency') != '30m' or snapshot.get('source_closed_at') != expected_cutoff
            or type(expected_cutoff) is not int or as_of is not None and expected_cutoff > as_of
            or price_basis is not None and snapshot.get('price_basis_revision') != price_basis):
        return {'frequency': '30m', 'state': 'unavailable', 'direction': 'unknown', 'alignment': 'unverified'}
    units = snapshot.get('screening_segments', [])
    by_id = {u['unit_id']: u for u in units}
    positions = {u['unit_id']: i for i, u in enumerate(units)}
    centers = [c for c in snapshot['levels'][0].get('centers', [])
               if _native_center_body_source_valid(snapshot, c, by_id, positions, expected_cutoff)]
    centers.sort(key=lambda c: (c.get('frame_available_at', 0), c['points'][0]['time']))
    direction = 'range' if centers else 'unknown'
    if len(centers) >= 2:
        previous, current = centers[-2:]
        if current['envelope']['dd_tick'] > previous['envelope']['gg_tick']:
            direction = 'up'
        elif current['envelope']['gg_tick'] < previous['envelope']['dd_tick']:
            direction = 'down'
    intent = 'up' if side == 'buy' else 'down'
    alignment = ('unverified' if direction == 'unknown' else 'range' if direction == 'range'
                 else 'aligned' if direction == intent else 'countertrend')
    return {'frequency': '30m', 'state': 'verified' if centers else 'unavailable',
            'source_closed_at': expected_cutoff, 'direction': direction, 'alignment': alignment,
            'center_id': centers[-1]['center_id'] if centers else None,
            'price_basis_revision': snapshot['price_basis_revision'],
            **({'history_repair': {key: value for key, value in snapshot['history_repair'].items() if key != 'bars'}}
               if snapshot.get('history_repair') else {})}
