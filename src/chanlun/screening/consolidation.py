"""生成持仓盘整背驰，并按已确认成员和截止时刻核验当前及历史记录。"""

from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from chanlun.core import STRUCTURE_ENGINE
from chanlun.core.centers import center_sources_known
from chanlun.core.macd_htf import (
    FormalDivergenceUnavailable, MacdStrengthUnavailable, _comparison_leg, center_departure_comparison_leg,
    center_entry_comparison_leg, compare_comparison_legs,
)
from chanlun.core.point_evidence import CONSOLIDATION_EVIDENCE_VERSION, consolidation_evidence_supported
from chanlun.core.segment_evidence import _tick
from chanlun.core.types.structure import CenterRelation, CenterState, classify_center_relation, stable_structure_id
from chanlun.screening.center_evidence import (
    ARCHIVED_THREE_CORE_ENGINE, _causally_locked_role, _native_center_body_source_valid,
    _native_comparison_entry_id,
)
from chanlun.screening.markets import bar_session_date


CONSOLIDATION_PREVIEW_ID_NAMESPACE = "native_consolidation_early_v2"
NATIVE_CONSOLIDATION_ID_BASIS = "user_declared_native_consolidation_macd_v2"


def center_consolidation_comparison_legs(
    center,
    units,
    *,
    not_before_unit_id: str | None = None,
):
    """取得同宽且同向的进入、离开段。"""
    if center.state not in (CenterState.ONGOING, CenterState.COMPLETED):
        return None
    entry = center_entry_comparison_leg(
        center,
        units,
        not_before_unit_id=not_before_unit_id,
    )
    departure = (
        None
        if entry is None
        else center_departure_comparison_leg(center, units, width=entry.width)
    )
    if (
        entry is None
        or departure is None
        or entry.measurement_unit.direction
        != departure.measurement_unit.direction
        or entry.measurement_unit.market_end
        > departure.measurement_unit.market_start
    ):
        return None
    return entry, departure


def build_native_consolidation_alerts(units, centers, strength, *, as_of,
                                     source_membership=None):
    """比较同一中枢中已确认的同向线段，记录可知时刻和 MACD 面积。"""
    if strength is None:
        return []
    values = tuple(units)
    index = {unit.unit_id: offset for offset, unit in enumerate(values)}
    if len(index) != len(values):
        raise ValueError("consolidation source identities must be unique")
    by_id = {unit.unit_id: unit for unit in values}
    visible = tuple(center for center in centers if center.available_at <= as_of)
    output = {}
    for center_offset, center in enumerate(visible):
        if not center_sources_known(center, by_id, as_of):
            continue
        pairs = []
        try:
            pair = center_consolidation_comparison_legs(center, values)
            if pair is not None:
                previous = visible[center_offset - 1] if center_offset else None
                relation = classify_center_relation(previous, center) if previous is not None else None
                trend_direction = {CenterRelation.UP_TREND: "up", CenterRelation.DOWN_TREND: "down"}.get(relation)
                if pair[1].terminal_unit.direction != trend_direction:
                    pairs.append(("entry_departure", *pair))
        except (TypeError, ValueError):
            pass
        # 中枢内只比较同向两段，后段无需突破前段极值或中枢核心。
        owned = {unit.unit_id for unit in (*center.body_units, *center.establishment_units,
                                          *center.failed_departure_units, *center.excursion_units)}
        if center.pending_leave_unit is not None:
            owned.add(center.pending_leave_unit.unit_id)
        for offset in range(index[center.initial_units[0].unit_id], len(values) - 2):
            a, b, c = values[offset:offset + 3]
            if not {a.unit_id, b.unit_id, c.unit_id} <= owned:
                continue
            if any(not unit.locked or unit.confirmed_at is None or unit.available_at > as_of
                   for unit in (a, b, c)):
                continue
            if (a.direction != c.direction or b.direction == a.direction
                    or any(left.market_end != right.market_start or left.end_tick != right.start_tick
                           for left, right in ((a, b), (b, c)))):
                continue
            if not all(max(unit.low_tick, center.zd_tick) <= min(unit.high_tick, center.zg_tick)
                       for unit in (a, b, c)):
                continue
            pairs.append(("center_oscillation", _comparison_leg((a,)), _comparison_leg((c,))))
        for form, earlier, later in pairs:
            try:
                evidence = compare_comparison_legs(earlier, later, strength, kind="consolidation")
                area_a = strength.snapshot(earlier.measurement_unit).histogram_area
                area_c = strength.snapshot(later.measurement_unit).histogram_area
            except (FormalDivergenceUnavailable, MacdStrengthUnavailable, TypeError, ValueError):
                continue
            if not evidence.histogram_area_decayed or area_a is None or area_c is None:
                continue
            first = index[earlier.units[0].unit_id]
            end = index[later.terminal_unit.unit_id]
            chain = values[first:end + 1]
            if any(not unit.locked or unit.confirmed_at is None or unit.available_at > as_of
                   for unit in chain):
                continue
            if not _connected(chain):
                continue
            membership = None
            view_known = center.view_available_at
            if form == 'center_oscillation' and source_membership is not None:
                from chanlun.core.structure_analysis import comparison_membership_witness
                membership = comparison_membership_witness(
                    source_membership.get(center.center_id),
                    [unit.unit_id for unit in center.initial_units],
                    [unit.unit_id for unit in chain],
                )
                if membership is not None:
                    view_known = datetime.fromtimestamp(membership['known_at'], as_of.tzinfo)
            known_at = max(evidence.available_at, *(unit.available_at for unit in center.establishment_units),
                           *(unit.available_at for unit in chain),
                           *((view_known,) if view_known is not None else ()))
            if known_at > as_of:
                continue
            direction = later.terminal_unit.direction
            alert_id = stable_structure_id(NATIVE_CONSOLIDATION_ID_BASIS, center.price_basis_revision,
                                           center.center_id, form, evidence.compare_leg_unit_ids,
                                           evidence.signal_leg_unit_ids)
            signal = later.measurement_unit

            start_at = int(later.units[0].market_start.timestamp())
            breaks_core = signal.high_tick > center.zg_tick if direction == "up" else signal.low_tick < center.zd_tick
            output[alert_id] = {
                "alert_id": alert_id, "signal_type": "consolidation_divergence", "status": "confirmed",
                "hypothesis_id": hypothesis_id(center.center_id, form, evidence.compare_leg_unit_ids,
                                               start_at, direction, center.price_basis_revision),
                "signal_start_at": start_at,
                "evidence_version": CONSOLIDATION_EVIDENCE_VERSION, "member_basis": "native_locked_segment",
                "structural_level": 0, "source_kind": "segment", "direction": direction,
                "price_basis_revision": center.price_basis_revision, "center_id": center.center_id,
                "view_id": center.view_id,
                "view_available_at": None if view_known is None else int(view_known.timestamp()),
                **({'source_membership_witness': membership} if membership is not None else {}),
                "comparison_form": form, "core_position": "breakout" if breaks_core else "inside",
                "center_zd_tick": center.zd_tick, "center_zg_tick": center.zg_tick,
                "compare_leg_unit_ids": list(evidence.compare_leg_unit_ids),
                "signal_leg_unit_ids": list(evidence.signal_leg_unit_ids),
                "source_unit_ids": [unit.unit_id for unit in chain],
                "price_anchor_unit_id": evidence.price_anchor_unit_id,
                "anchor_at": int(evidence.anchor_at.timestamp()), "anchor_tick": evidence.anchor_tick,
                "confirmed_at": int(known_at.timestamp()), "available_at": int(known_at.timestamp()),
                "macd_area_a": area_a, "macd_area_c": area_c, "macd_area_ratio": area_c / area_a,
                "strength_source": evidence.strength_source,
                "strength_frequency": getattr(strength, 'frequency', None),
                "price_extreme_confirmed": evidence.price_extreme_confirmed,
            }
    return sorted(output.values(), key=lambda alert: (alert["available_at"], alert["alert_id"]))[-200:]


def hypothesis_id(center_id, form, earlier_ids, start_at, direction, basis):
    # 端点、MACD值及确认时钟刻意不拥有身份。
    return stable_structure_id(CONSOLIDATION_PREVIEW_ID_NAMESPACE, center_id, form, tuple(earlier_ids),
                               start_at, direction, basis)

def _connected(values):
    return all(a.market_end == b.market_start and a.end_tick == b.start_tick
               and a.direction != b.direction for a, b in zip(values, values[1:]))


def native_consolidation_source_valid(snapshot, alert):
    """验证一个完成的单中枢比较，独立于标志位。"""
    if alert.get("status") == "warning":
        return _native_consolidation_warning_source_valid(snapshot, alert)
    try:
        if (alert.get("signal_type") != "consolidation_divergence"
                or not consolidation_evidence_supported(alert)
                or alert.get("status") != "confirmed" or alert.get("structural_level") != 0
                or alert.get("source_kind") != "segment" or alert.get("direction") not in {"up", "down"}
                or alert.get("price_basis_revision") != snapshot["price_basis_revision"]):
            return False
        units = snapshot["screening_segments"]
        by_id = {unit["unit_id"]: unit for unit in units}
        position = {unit["unit_id"]: index for index, unit in enumerate(units)}
        if len(by_id) != len(units):
            return False
        center = next(center for center in snapshot["levels"][0]["centers"]
                      if center["center_id"] == alert["center_id"])
        known = alert["available_at"]
        scoped_members = 'source_membership_witness' in alert
        if (not all(type(alert.get(field)) is int for field in ("anchor_at", "anchor_tick", "confirmed_at", "available_at"))
                or not alert["anchor_at"] <= alert["confirmed_at"] == known <= snapshot["source_closed_at"]
                or alert.get("view_id") != center.get("view_id")
                or not scoped_members and alert.get("view_available_at") != center.get("view_available_at")
                or not _native_center_body_source_valid(snapshot, center, by_id, position, snapshot["source_closed_at"])):
            return False
        a_ids, c_ids = alert["compare_leg_unit_ids"], alert["signal_leg_unit_ids"]
        if len(a_ids) not in {1, 3} or len(a_ids) != len(c_ids):
            return False
        chain = units[position[a_ids[0]]:position[c_ids[-1]] + 1]
        seed = [by_id[role["unit_id"]] for role in center["establishment_segments"]]
        if ([unit["unit_id"] for unit in chain] != alert["source_unit_ids"]
                or position[a_ids[-1]] >= position[c_ids[0]]
                or any(not _causally_locked_role(unit, known)
                       or unit["price_basis_revision"] != alert["price_basis_revision"]
                       or unit.get("source_kind") != "segment" or unit.get("structural_level") != 0
                       for unit in (*chain, *seed))
                or any(left["end_time"] != right["start_time"] or left["end_tick"] != right["start_tick"]
                       or left["direction"] == right["direction"] for left, right in zip(chain, chain[1:]))):
            return False
        for ids in (a_ids, c_ids):
            if (by_id[ids[0]]["direction"] != alert["direction"]
                    or by_id[ids[-1]]["direction"] != alert["direction"]
                    or any(position[right] != position[left] + 1 for left, right in zip(ids, ids[1:]))):
                return False
        zd, zg = center["core"]["zd_tick"], center["core"]["zg_tick"]
        if (alert["center_zd_tick"], alert["center_zg_tick"]) != (zd, zg):
            return False
        if alert["comparison_form"] == "entry_departure":
            departures = {center.get(field) for field in (
                "establishment_leave_unit_id", "pending_leave_unit_id", "completion_leave_unit_id")}
            entry_id = _native_comparison_entry_id(center, units, by_id, position, alert["direction"])
            if a_ids[-1] != entry_id or c_ids[0] not in departures:
                return False
        elif alert["comparison_form"] == "center_oscillation":
            owned = set(center["body_unit_ids"]) | {role["unit_id"] for role in center["establishment_segments"]}
            owned.update(center.get("failed_departure_unit_ids", []))
            owned.add(center.get("pending_leave_unit_id"))
            if (len(chain) != 3 or len(a_ids) != 1 or not set(alert["source_unit_ids"]) <= owned
                    or not all(max(unit["low_tick"], zd) <= min(unit["high_tick"], zg) for unit in chain)):
                return False
        else:
            return False
        if scoped_members:
            from chanlun.core.structure_analysis import comparison_membership_witness
            witness = comparison_membership_witness(
                snapshot.get('source_causal_evidence', {}).get('pivots', {}).get(center.get('native_id')),
                center['core_unit_ids'], alert['source_unit_ids'],
            )
            if (snapshot.get('source_engine') != STRUCTURE_ENGINE
                    or alert['comparison_form'] != 'center_oscillation' or witness is None
                    or witness != alert['source_membership_witness']
                    or alert.get('view_available_at') != witness['known_at']):
                return False
        source = by_id[alert["price_anchor_unit_id"]]
        extreme = max(by_id[identity]["high_tick"] for identity in c_ids) if alert["direction"] == "up" else min(
            by_id[identity]["low_tick"] for identity in c_ids)
        area_a, area_c = alert["macd_area_a"], alert["macd_area_c"]
        from chanlun.core.types.structure import stable_structure_id
        expected_id = stable_structure_id(NATIVE_CONSOLIDATION_ID_BASIS, alert["price_basis_revision"],
                                          center["center_id"], alert["comparison_form"], a_ids, c_ids)
        if "hypothesis_id" in alert:
            start_at = by_id[c_ids[0]]["start_time"]
            if (alert.get("signal_start_at") != start_at or alert["hypothesis_id"] != hypothesis_id(
                    center["center_id"], alert["comparison_form"], a_ids, start_at,
                    alert["direction"], alert["price_basis_revision"])):
                return False
        return bool(
            alert["alert_id"] == expected_id
            and
            source["unit_id"] in c_ids and source["start_time"] <= alert["anchor_at"] <= source["end_time"]
            and alert["anchor_tick"] == extreme
            and all(type(area) in (int, float) and math.isfinite(area) for area in (area_a, area_c))
            and 0 < area_c < area_a
            and math.isclose(alert["macd_area_ratio"], area_c / area_a, rel_tol=1e-12)
            and known == max(*(unit["available_at"] for unit in (*chain, *seed)),
                             *((alert["view_available_at"],) if alert.get("view_available_at") is not None else ()))
        )
    except (KeyError, TypeError, ValueError, StopIteration, IndexError):
        return False


def _native_consolidation_warning_source_valid(snapshot, alert):
    from chanlun.core.macd_htf import contraction_source_valid
    try:
        units = snapshot["screening_segments"]
        by_id = {u["unit_id"]: u for u in units}
        position = {u["unit_id"]: i for i, u in enumerate(units)}
        center = next(c for c in snapshot["levels"][0]["centers"] if c["center_id"] == alert["center_id"])
        known = alert["available_at"]
        a_ids, c_ids = alert["compare_leg_unit_ids"], alert["signal_leg_unit_ids"]
        if (len(a_ids) not in (1, 3) or len(a_ids) != len(c_ids) or len(by_id) != len(units)
                or alert.get("rule_basis", CONSOLIDATION_PREVIEW_ID_NAMESPACE) != CONSOLIDATION_PREVIEW_ID_NAMESPACE
                or alert.get("member_basis") != "native_unlocked_segment"
                or alert.get("signal_type") != "consolidation_divergence" or alert.get("status") != "warning"
                or alert.get("source_kind") != "segment" or alert.get("structural_level") != 0
                or alert.get("confirmed_at") is not None or type(known) is not int
                or known != snapshot["source_closed_at"] or alert["measurement_end_at"] != known
                or not _native_center_body_source_valid(snapshot, center, by_id, position, known)):
            return False
        tail = by_id[c_ids[-1]]
        chain = units[position[a_ids[0]]:position[c_ids[-1]] + 1]
        if (tail is not units[-1] or tail["locked"] or tail["confirmed_at"] is not None
                or tail["available_at"] > known or not tail["start_time"] < tail["end_time"] <= known
                or position[a_ids[-1]] >= position[c_ids[0]]
                or [u["unit_id"] for u in chain] != alert["source_unit_ids"]
                or any(not _causally_locked_role(u, known) for u in chain[:-1])
                or any(u["price_basis_revision"] != snapshot["price_basis_revision"]
                       or u["source_kind"] != "segment" or u["structural_level"] != 0 for u in chain)
                or any(a["end_time"] != b["start_time"] or a["end_tick"] != b["start_tick"]
                       or a["direction"] == b["direction"] for a, b in zip(chain, chain[1:]))):
            return False
        for ids in (a_ids, c_ids):
            if (by_id[ids[0]]["direction"] != tail["direction"] or by_id[ids[-1]]["direction"] != tail["direction"]
                    or any(position[b] != position[a] + 1 for a, b in zip(ids, ids[1:]))):
                return False
        comparison_sources = set(center.get("frame_body_unit_ids", [])) | set(center["establishment_segment_ids"])
        # 上述关于中枢的证明已经确认了该参考对象的身份，并建立了相应的“因果关系”链条以及“价格基准”。只需将生成器的待比较数据与之匹配即可，
        # 无需将其添加到正式体系中。
        if center.get("pending_leave_unit_id") is not None:
            comparison_sources.add(center["pending_leave_unit_id"])
        form = alert["comparison_form"]
        if form == "center_oscillation":
            bridge = units[position[c_ids[0]] - 1]
            if (len(a_ids) != 1 or position[c_ids[0]] != position[a_ids[0]] + 2
                    or a_ids[0] not in comparison_sources or bridge["unit_id"] not in comparison_sources
                    or not all(max(u["low_tick"], center["core"]["zd_tick"])
                               <= min(u["high_tick"], center["core"]["zg_tick"])
                               for u in (by_id[a_ids[0]], bridge, tail))):
                return False
        elif form == "entry_departure":
            if a_ids[-1] != _native_comparison_entry_id(center, units, by_id, position, tail["direction"]):
                return False
            if len(c_ids) == 1:
                if units[position[c_ids[0]] - 1]["unit_id"] not in comparison_sources or not (
                        tail["end_tick"] > center["core"]["zg_tick"] if tail["direction"] == "up"
                        else tail["end_tick"] < center["core"]["zd_tick"]):
                    return False
            elif c_ids[:2] != [center["completion_leave_unit_id"], center["completion_return_unit_id"]]:
                return False
        else:
            return False
        a, c = alert["macd_area_a"], alert["macd_area_c"]
        times, momentum = alert["momentum_times"], alert["momentum_values"]
        turns, prices = alert.get("turn_times",[]), alert.get("turn_prices",[])
        start = by_id[c_ids[0]]["start_time"]
        early = alert.get('preview_trigger') == 'macd_first_contraction'
        if early:
            timing_valid = contraction_source_valid(alert,tail['start_time'],known)
        elif alert.get('preview_trigger') is None:
            timing_valid = (len(times) == len(momentum) == len(turns) == len(prices) == 3
                and all(type(t) is int for t in (*times,*turns))
                and start <= times[0] < times[1] < times[2] <= known
                and momentum[0] > momentum[1] > momentum[2] >= 0
                and turns[0] < turns[1] == alert['anchor_at'] < turns[2] <= known
                and (prices[1] > max(prices[0],prices[2]) if tail['direction']=='up'
                     else prices[1] < min(prices[0],prices[2])))
        else:
            timing_valid = False
        identity = hypothesis_id(center["center_id"], form, a_ids, start, tail["direction"], snapshot["price_basis_revision"])
        return (
            alert["alert_id"] == alert["hypothesis_id"] == identity
            and alert["price_basis_revision"] == snapshot["price_basis_revision"]
            and alert["direction"] == tail["direction"] and alert["signal_start_at"] == start
            and alert["anchor_at"] == tail["end_time"] and alert["anchor_tick"] == tail["end_tick"]
            and alert["price_anchor_unit_id"] == tail["unit_id"]
            and (alert["center_zd_tick"], alert["center_zg_tick"]) == (center["core"]["zd_tick"], center["core"]["zg_tick"])
            and all(type(v) in (int, float) and math.isfinite(v) for v in (a, c, *momentum, *prices))
            and 0 < 2 * c < a and alert["estimated_area_c"] == 2 * c and alert["estimate_factor"] == 2
            and alert["macd_area_ratio"] == c / a
            and timing_valid
        )
    except (KeyError, TypeError, ValueError, IndexError, StopIteration):
        return False


def audit_native_consolidation_alerts(snapshot, frame, context):
    """保持最近的比较，其下一个线段尚未完成。"""
    from chanlun.screening.confirmation import consolidation_lifetime_reasons
    if (snapshot.get('source_engine') == STRUCTURE_ENGINE
            and snapshot.get('signal_policy_complete') is not True):
        raise ValueError('SOURCE_SIGNAL_POLICY_UNAVAILABLE')
    if (snapshot.get("analysis_scope") != "native_centers"
            or snapshot.get("source_closed_at") != context["cutoff"]
            or snapshot.get("source_frequency") != context["frequency"]):
        raise ValueError("consolidation snapshot context mismatch")
    dates = {int(row.date.timestamp()): row for row in frame.itertuples()}
    timezone = ZoneInfo(context.get("session_timezone", "Asia/Shanghai"))
    selected = {}
    for alert in snapshot.get("native_consolidation_alerts", []):
        if alert.get("status") != "confirmed" or not native_consolidation_source_valid(snapshot, alert):
            raise ValueError("consolidation source proof mismatch")
        if consolidation_lifetime_reasons(snapshot, alert):
            continue
        known_day = bar_session_date(alert["available_at"], timezone).isoformat()
        anchor_day = bar_session_date(alert["anchor_at"], timezone).isoformat()
        candle = dates.get(alert["anchor_at"])
        quantum = Decimal(str(snapshot["structure_price_quantum"]))
        if (known_day < context["recent_from"] or anchor_day < context["anchor_from"]
                or candle is None or not _tick(candle.low, quantum) <= alert["anchor_tick"] <= _tick(candle.high, quantum)):
            continue
        # 按中枢、方向、状态和比较方式分组，各取最新一条提醒。
        key = alert["center_id"], alert["direction"], alert.get("status"), alert["comparison_form"]
        candidate = {"alert": alert, "reasons": []}
        previous = selected.get(key)
        rank = alert["available_at"], alert["comparison_form"] == "entry_departure", alert["alert_id"]
        if previous is None or rank > previous[0]:
            selected[key] = rank, candidate
    if (snapshot.get('source_engine') == ARCHIVED_THREE_CORE_ENGINE and not selected
            and (not snapshot.get('signal_policy_complete') or snapshot.get('native_consolidation_error'))):
        raise ValueError('SOURCE_SIGNAL_POLICY_UNAVAILABLE')
    return [candidate for _, candidate in selected.values()]
