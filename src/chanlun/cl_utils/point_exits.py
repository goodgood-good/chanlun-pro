"""根据已确认的结构推导止损、反向退出和持仓观察参考价。"""
from __future__ import annotations

from bisect import bisect_right
from decimal import Decimal, InvalidOperation

from chanlun.core.point_evidence import first_class_comparison_basis_valid


EXIT_PRICE_VERSION = "structural-exit-references-v3"


def _group(point):
    return (point.get("structural_level"), point.get("source_kind"), point.get("price_basis_revision"))


def _price_reference(tick, quantum, **fields):
    valid = type(tick) is int and tick > 0 and quantum is not None
    return {"price_tick": tick if valid else None,
            "price": float(tick * quantum) if valid else None, **fields}


def _reverse_index(points, centers):
    """按锚定时刻建立索引，在后续反向点中找出最早可知的点。"""
    groups = {}
    for point in points:
        if (point.get("point_type") in {"1buy", "1sell"}
                and not first_class_comparison_basis_valid(
                    point, centers.get(point.get("center_id"))
                )):
            continue
        if (point.get("status") == "confirmed" and type(point.get("confirmed_at")) is int
                and point["confirmed_at"] <= point["available_at"]):
            groups.setdefault((*_group(point), point["side"]), []).append(point)
    index = {}
    for key, values in groups.items():
        values.sort(key=lambda p: (p["anchor_at"], p["available_at"], p["point_id"]))
        earliest = [None] * len(values)
        best = None
        for i in range(len(values) - 1, -1, -1):
            item = values[i]
            if best is None or (item["available_at"], item["anchor_at"], item["point_id"]) < (
                    best["available_at"], best["anchor_at"], best["point_id"]):
                best = item
            earliest[i] = best
        index[key] = ([p["anchor_at"] for p in values], earliest)
    return index


def _first_observation(point, center):
    """冻结终端-中枢包络线以证明当前点的可用性。

    新快照携带单位可用性。旧快照可能仅在点可用性时整个中枢已知的情况下使用保存的包络线。
    永远不要用后续的中枢延伸来覆盖先前的目标。
    """
    if (not first_class_comparison_basis_valid(point, center)
            or center.get("established_at", float("inf")) > point["available_at"]):
        return None
    units = {u["unit_id"]: u for u in [*center.get("establishment_segments", ()),
                                       *center.get("overlap_components", ())]}
    body_ids = center.get("body_unit_ids", ())
    if body_ids and all(uid in units and type(units[uid].get("available_at")) is int for uid in body_ids):
        known = [units[uid] for uid in body_ids
                 if units[uid]["available_at"] <= point["available_at"]
                 and units[uid]["end_time"] <= point["anchor_at"] and units[uid].get("locked") is True]
        if not set(center.get("core_unit_ids", ())) <= {u["unit_id"] for u in known}:
            return None
        ticks = [u.get("low_tick" if point["side"] == "buy" else "high_tick") for u in known]
        if not ticks or any(type(t) is not int for t in ticks):
            return None
        return min(ticks) if point["side"] == "buy" else max(ticks)
    if center.get("available_at", float("inf")) <= point["available_at"]:
        return center.get("envelope", {}).get("dd_tick" if point["side"] == "buy" else "gg_tick")
    return None


def native_point_exit_plans(points, source_valid, base_plans, *, source_closed_at, quantum):
    """从已核验的本周期反向点中选取最早可知的退出参考价。"""
    usable = {
        key: point for key, point in points.items()
        if point.get("point_id") == key and source_valid.get(key) is True
        and point.get("evidence_scope") == "native_center_signal"
        and point.get("status") == "confirmed" and point.get("formal_point_issued") is True
        and not point.get("missing_conditions")
        and all(type(point.get(field)) is int for field in ("anchor_at", "confirmed_at", "available_at"))
        and point["anchor_at"] <= point["confirmed_at"] <= point["available_at"] <= source_closed_at
        and point.get("side") in {"buy", "sell"}
    }
    grouped = {}
    for point in usable.values():
        grouped.setdefault((*_group(point), point["side"]), []).append(point)
    index = {}
    for key, values in grouped.items():
        values.sort(key=lambda p: (p["anchor_at"], p["available_at"], p["point_id"]))
        earliest = [None] * len(values)
        best = None
        for position in range(len(values) - 1, -1, -1):
            point = values[position]
            if best is None or (point["available_at"], point["anchor_at"], point["point_id"]) < (
                best["available_at"], best["anchor_at"], best["point_id"]
            ):
                best = point
            earliest[position] = best
        index[key] = [p["anchor_at"] for p in values], earliest

    plans = {key: value for key,value in base_plans.items()
             if points.get(key,{}).get('status') != 'confirmed' and source_valid.get(key) is True}
    for identity, point in usable.items():
        base = base_plans.get(identity)
        if base is None:
            continue
        target = _price_reference(None, quantum, status="waiting", basis="opposite_point")
        times, earliest = index.get((*_group(point), "sell" if point["side"] == "buy" else "buy"), ([], []))
        position = bisect_right(times, point["available_at"])
        if position < len(times):
            other = earliest[position]
            target = _price_reference(
                other.get("anchor_tick"), quantum, status="exit_confirmed", basis="opposite_point",
                point_id=other["point_id"], point_type=other["point_type"],
                anchor_at=other["anchor_at"], available_at=other["available_at"],
            )
        plans[identity] = {**base, "version": "native-period-exits-v1", "evidence_scope": "native_center_signal",
                           "take_profit": target, "profit_observation": None}
    return plans


def build_point_exit_plans(snapshot, *, native_source_valid=None):
    """按点位可知时刻计算止损参考价和之后首个已确认的反向退出点。"""
    cutoff = snapshot.get("source_closed_at")
    if type(cutoff) is not int:
        return {}
    try:
        quantum = Decimal(str(snapshot["structure_price_quantum"]))
        if not quantum.is_finite() or quantum <= 0:
            quantum = None
    except (KeyError, ValueError, InvalidOperation):
        quantum = None
    points = [p for level in snapshot.get("levels", ()) for p in level.get("points", ())
              if p.get("point_type") in {"1buy", "2buy", "3buy", "1sell", "2sell", "3sell"}
              and p.get("side") == ("buy" if p["point_type"].endswith("buy") else "sell")
              and type(p.get("anchor_at")) is int and type(p.get("available_at")) is int
              and p["anchor_at"] <= p["available_at"] <= cutoff
              and p.get("price_basis_revision") == snapshot.get("price_basis_revision")]
    centers = {c["center_id"]: c for level in snapshot.get("levels", ()) for c in level.get("centers", ())}
    native = snapshot.get("analysis_scope") == "native_centers"
    reverse_index = {} if native else _reverse_index(points, centers)
    plans = {}
    for point in points:
        buy = point["side"] == "buy"
        kind = point["point_type"][0]
        confirmed = point.get("status") == "confirmed"
        anchor = point.get("anchor_tick")
        stop = point.get("invalidation_tick")
        valid_stop = type(stop) is int and type(anchor) is int and (stop <= anchor if buy else stop >= anchor)
        stop_kind = "center_edge" if kind == "3" else (
            "parent_extreme" if kind == "2" and point.get("variant") == "strict" else "turn_extreme")
        # 买点跌破失效价、卖点突破失效价时触发。触及等价边界时继续观察。
        comparator = "lt" if buy else "gt"
        stop_loss = _price_reference(stop if valid_stop else None, quantum,
            status="reference" if confirmed else "provisional", basis=stop_kind, trigger=comparator,
            derivation="system_structural_invalidation")
        if stop_loss["price"] is None:
            stop_loss["status"] = "unavailable"
        take_profit = _price_reference(None, quantum, status="waiting", basis="opposite_point")
        observation = None
        if kind == "1" and not native:
            tick = _first_observation(point, centers.get(point.get("center_id")))
            if type(tick) is int and type(anchor) is int and (tick > anchor if buy else tick < anchor):
                observation = _price_reference(tick, quantum,
                    status="reference" if confirmed else "provisional", basis="terminal_dd" if buy else "terminal_gg",
                    available_at=point["available_at"], derivation="structural_observation",
                    comparison_center_id=point["center_id"],
                    comparison_center_known_at=point["divergence"]["comparison_center_known_at"])
                take_profit = dict(observation)
        exit_point = None
        if confirmed and not native:
            times, earliest = reverse_index.get((*_group(point), "sell" if buy else "buy"), ([], []))
            # 反向点的锚定时刻须晚于入场点首次可知的时刻。
            i = bisect_right(times, point["available_at"])
            if i < len(times):
                other = earliest[i]
                exit_point = {"point_id": other["point_id"], "point_type": other["point_type"],
                              "anchor_at": other["anchor_at"], "available_at": other["available_at"],
                              "comparison_center_id": (
                                  other["divergence"]["comparison_center_id"]
                                  if other["point_type"] in {"1buy", "1sell"} else None
                              )}
                take_profit = _price_reference(other.get("anchor_tick"), quantum, status="exit_confirmed",
                    basis="opposite_point", **exit_point)
        plans[point["point_id"]] = {
            "version": EXIT_PRICE_VERSION, "point_id": point["point_id"],
            "source_frequency": snapshot.get("source_frequency"), "structural_level": point.get("structural_level"),
            "side": point["side"], "point_status": point.get("status"),
            "as_of": cutoff, "known_at": point["available_at"],
            "stop_loss": stop_loss, "take_profit": take_profit, "profit_observation": observation,
        }
    if native:
        if native_source_valid is None:
            # 读取旧快照时，用冻结线段复核点位。实时计算已传入核验结果。
            units = snapshot.get("screening_segments")
            if not isinstance(units, list):
                return {}
            from chanlun.screening.rules import PointSourceValidator
            check = PointSourceValidator(snapshot, centers, units).valid
            native_source_valid = {point["point_id"]: check(point) for point in points}
        return native_point_exit_plans(
            {point["point_id"]: point for point in points}, native_source_valid, plans,
            source_closed_at=cutoff, quantum=quantum,
        )
    return plans


def display_exit_plan(plan):
    """展示旧退出计划时去掉资料索引，保留原价格、依据和时间。"""
    if not isinstance(plan, dict):
        return plan
    clean = plan
    for field in ("stop_loss", "take_profit", "profit_observation"):
        value = plan.get(field)
        if isinstance(value, dict) and "sources" in value:
            if clean is plan:
                clean = dict(plan)
            clean[field] = {k: v for k, v in value.items() if k != "sources"}
    return clean


def display_frozen_structure(snapshot):
    """从已核验的历史快照生成浏览器副本，原始证据仍可按摘要复核。"""
    clean = dict(snapshot)
    clean.pop("point_exit_sources", None)
    if isinstance(clean.get("point_exit_plans"), dict):
        clean["point_exit_plans"] = {key: display_exit_plan(plan) for key, plan in clean["point_exit_plans"].items()}
    risk = clean.get("macd_zero_axis_operational_state")
    if isinstance(risk, dict):
        clean["macd_zero_axis_operational_state"] = {
            key: value for key, value in risk.items()
            if key not in ("rule_id", "rule_source_ref", "higher_skill_divergence_path_independent")
        }
    return clean


def with_point_exit_plans(snapshot, *, native_source_valid=None):
    """用已核验的结构计算退出参考价，在副本中展示结果。"""
    result = {**snapshot, "point_exit_version": EXIT_PRICE_VERSION,
              "point_exit_plans": build_point_exit_plans(snapshot, native_source_valid=native_source_valid)}
    if "point_exit_sources" in snapshot or "macd_zero_axis_operational_state" in snapshot:
        return display_frozen_structure(result)
    return result
