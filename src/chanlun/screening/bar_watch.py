"""按已经形成但尚待锁定的回试线段安排下一根检查。提示只参与轮巡排序。"""

from decimal import Decimal

import pandas as pd

from chanlun.core.centers import five_role_lines_overlap
from chanlun.core.segment_evidence import _tick
from chanlun.core.types.structure import center_core_interval
from chanlun.screening import NOTIFICATION_LIFETIME
from chanlun.screening.rules import BUY_TYPES


def _pending_leg_extreme(frame, line, side):
    """只读已收盘的真实 K 线；缺少端点时不据此提高优先级。"""
    dates = frame.date
    first = dates.searchsorted(pd.Timestamp(line['start_time'], unit='s', tz='UTC'))
    last = dates.searchsorted(pd.Timestamp(line['end_time'], unit='s', tz='UTC'))
    if (not 0 <= first < last < len(dates) or int(dates.iat[first].timestamp()) != line['start_time']
            or int(dates.iat[last].timestamp()) != line['end_time']):
        return None
    prices = frame[side].iloc[first:last + 1]
    return prices.min() if side == 'low' else prices.max()


def _return_above_core(snapshot, frame, line, center):
    """三买回试必须整段在上沿之上，旧的无行情提示仍按端点判断。"""
    core = center.get("core") or {}
    low = line["end_value"] if frame is None else _pending_leg_extreme(frame, line, "low")
    if low is None:
        return False
    if snapshot.get("structure_price_quantum") and type(core.get("zg_tick")) is int:
        return _tick(low, Decimal(str(snapshot["structure_price_quantum"]))) > core["zg_tick"]
    return low > core.get("zg_price", float("inf"))


def _joint_lock_checks(snapshot, frame, units, level, rebound, retest, include_weak_second):
    """同根可能锁定反弹与回试时，分别核对潜在新中枢、已有父点和仍待锁定的父点。"""
    kinds = set()
    last = units[-1]
    if (frame is None or last['direction'] != 'down' or last['end_time'] != rebound['start_time']
            or rebound['end_time'] != retest['start_time'] or rebound['end_value'] != retest['start_value']
            or rebound['start_value'] >= rebound['end_value'] or retest['start_value'] <= retest['end_value']):
        return kinds
    low = _pending_leg_extreme(frame, retest, 'low')
    if low is None:
        return kinds
    quantum = Decimal(str(snapshot['structure_price_quantum']))
    low_tick = _tick(low, quantum)
    leave = {'start_tick': _tick(rebound['start_value'], quantum), 'end_tick': _tick(rebound['end_value'], quantum)}
    if len(units) >= 4 and leave['start_tick'] == last['end_tick'] and five_role_lines_overlap((*units[-4:], leave)):
        zd, zg = center_core_interval(units[-3:], source_kind='segment')
        if zd <= zg < low_tick and leave['end_tick'] > zg:
            kinds.add('3buy')
    if any(p.get('point_type') == '1buy' and p.get('price_anchor_unit_id') == last['unit_id']
           and (include_weak_second or low_tick >= p['anchor_tick']) for p in level['points']):
        kinds.add('2buy')
    centers = level['centers']
    if len(centers) >= 2:
        previous, current = centers[-2:]
        if (current.get('pending_leave_unit_id') == last['unit_id']
                and current.get('expected_completion_point_type') == '3sell'
                and current.get('envelope', {}).get('gg_tick', float('inf'))
                < previous.get('envelope', {}).get('dd_tick', float('-inf'))):
            high = _pending_leg_extreme(frame, rebound, 'high')
            if high is not None and _tick(high, quantum) < current['core']['zd_tick']:
                kinds.update(('1buy', '2buy'))
    return kinds


def next_bar_buy_checks(snapshot, rejected=(), *, frame=None, include_weak_second=False):
    return sorted(next_bar_buy_hints(snapshot, rejected, frame=frame, include_weak_second=include_weak_second))


def next_bar_buy_hints(snapshot, rejected=(), *, frame=None, include_weak_second=False):
    """已确认点只在原提醒期限内优先。尚未确认的结构没有可提前计算的期限。"""
    if snapshot.get("source_frequency") != "5m" or not snapshot.get("signal_policy_complete"):
        return {}
    cutoff = snapshot["source_closed_at"]
    deadlines = {}
    for candidate in rejected:
        point = candidate.get("point") or {}
        kind = point.get("point_type")
        known = point.get("available_at")
        confirmed = point.get("confirmed_at", known)
        if (candidate.get("reasons") == ["ANCHOR_DISTANCE_EXCEEDED"] and kind in BUY_TYPES
                and (include_weak_second or point.get("variant") != "weak_divergence")
                and type(confirmed) is int and type(known) is int and confirmed <= known <= cutoff
                and cutoff + 300 < confirmed + NOTIFICATION_LIFETIME):
            deadlines[kind] = max(deadlines.get(kind, 0), confirmed + NOTIFICATION_LIFETIME)
    kinds = set()
    units = snapshot.get("screening_segments") or []
    tail = snapshot.get("unconfirmed_segment_tail") or []
    state = snapshot.get("segment_construction") or {}
    if units and tail and state.get("awaiting_confirmation_segments", 0) > 0:
        last, retest = units[-1], tail[0]
        levels = snapshot["levels"][0]
        centers = levels["centers"]
        awaiting = state["awaiting_confirmation_segments"]
        if awaiting >= 2 and len(tail) >= 2:
            kinds.update(_joint_lock_checks(snapshot, frame, units, levels, tail[0], tail[1], include_weak_second))
        # 离开与首次回试有时在同一根 K 线上一起锁定，此时最后一条已锁定线段仍然向下。
        for leave, pullback in zip(tail[:awaiting], tail[1:awaiting]):
            if (leave["end_time"] == pullback["start_time"] and leave["start_value"] < leave["end_value"]
                    and pullback["start_value"] > pullback["end_value"]
                    and centers and _return_above_core(snapshot, frame, pullback, centers[-1])):
                kinds.add("3buy")
        if (last["direction"] == "up" and retest["start_time"] == last["end_time"]
                and retest["end_value"] < retest["start_value"]):
            if any(c.get("pending_leave_unit_id") == last["unit_id"]
                   and c.get("expected_completion_point_type") == "3buy"
                   and _return_above_core(snapshot, frame, retest, c)
                   for c in centers[-2:]):
                kinds.add("3buy")
            origins = {unit["unit_id"] for unit in units[-2:]}
            parents = [p for p in levels["points"]
                       if p["point_type"] == "1buy" and p.get("price_anchor_unit_id") in origins]
            if parents:
                low = retest["end_value"] if frame is None else _pending_leg_extreme(frame, retest, "low")
                if low is not None and (include_weak_second or frame is None or any(
                    _tick(low, Decimal(str(snapshot["structure_price_quantum"]))) >= p["anchor_tick"]
                    for p in parents
                )):
                    kinds.add("2buy")
            if len(centers) >= 2:
                previous, current = centers[-2:]
                if (current.get("completion_direction") == "down"
                        and current.get("envelope", {}).get("gg_tick", float("inf"))
                        < previous.get("envelope", {}).get("dd_tick", float("-inf"))):
                    # 同一根收盘可能同时锁定末段及父点的首次回试，正式归类仍由点位引擎决定。
                    kinds.update(("1buy", "2buy"))
    # 同一类别还有待锁定的走势时，旧点到期不应移除这条独立线索。
    return {**deadlines, **dict.fromkeys(kinds)}
