"""跟踪用户绑定的结构参考价，候选资格结束后仍可继续监控。"""

from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import re
from uuid import uuid4

import numpy as np

from chanlun.core.point_lifecycle import first_holding_break, price_ticks, reverse_order
from chanlun.core.segment_evidence import _tick
from chanlun.screening.evidence import (
    load_evidence,
    evidence_native_signal_catalog,
    evidence_exit_catalog,
)


def slot(market, code, frequency):
    return f"{market}:{code}:{frequency}"


def signal_id(market, code, frequency, point_id):
    return hashlib.sha256(
        json.dumps([market, code, frequency, point_id]).encode()
    ).hexdigest()


def source(directory, record):
    run = record.get("evidence_run_id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", run):
        raise ValueError("缺少可核验的持仓行情")
    run_dir = directory / run
    frame, snapshot, health = load_evidence(
        run_dir, record["code"], record["frequency"], record["evidence"]
    )
    if (
        not health["verified"]
        or snapshot.get("analysis_scope") != "native_centers"
        or snapshot["source_closed_at"] != record["source_closed_at"]
        or snapshot.get("source_market") != record["market"]
        or record["evidence"].get("market", "a") != record["market"]
        or not frame.date.is_monotonic_increasing or frame.date.hasnans or frame.date.duplicated().any()
    ):
        raise ValueError("持仓行情的市场、时间或结构证据不一致")
    points, centers, valid = evidence_native_signal_catalog(
        run_dir,
        record["code"],
        record["frequency"],
        record["evidence"],
        source_closed_at=record["source_closed_at"],
    )
    plans = evidence_exit_catalog(
        run_dir, record["code"], record["frequency"], record["evidence"]
    )
    return frame, snapshot, points, centers, valid, plans


def choices(directory, record):
    return _choices(record, source(directory, record))


def _choices(record, verified):
    from .notification_text import price

    frame, snapshot, points, _, valid, plans = verified
    quantum = Decimal(str(snapshot["structure_price_quantum"]))
    times = frame.date.array.as_unit("s").asi8
    lows = price_ticks(frame.low.to_numpy(), quantum)
    suffix = np.minimum.accumulate(lows[::-1])[::-1]
    output = []
    for point in points.values():
        stop = (plans.get(point["point_id"]) or {}).get("stop_loss", {})
        if (
            point.get("side") != "buy"
            or not valid.get(point["point_id"])
            or point.get("status") != "confirmed"
            or stop.get("status") != "reference"
            or stop.get("trigger") != "lt"
            or type(stop.get("price_tick")) is not int
        ):
            continue
        index = int(np.searchsorted(times, point["anchor_at"]))
        if (index == len(times) or times[index] != point["anchor_at"]
                or not lows[index] <= point["anchor_tick"] <= _tick(frame.high.iat[index], quantum)):
            continue
        if index + 1 < len(lows) and suffix[index + 1] < stop["price_tick"]:
            continue
        known = int(times.searchsorted(point["available_at"]))
        if known == len(times) or times[known] != point["available_at"]:
            continue
        known_close = float(frame.close.iat[known])
        if plans[point["point_id"]].get("known_close", known_close) != known_close:
            continue
        output.append(
            {
                "signal_id": signal_id(
                    record["market"],
                    record["code"],
                    record["frequency"],
                    point["point_id"],
                ),
                "point_id": point["point_id"],
                "point_type": point["point_type"],
                "anchor_at": point["anchor_at"],
                "available_at": point["available_at"],
                "known_close": known_close,
                "anchor_price": point["anchor_price"],
                "stop_price": stop["price"],
                "anchor_label": price(point["anchor_price"], str(quantum)),
                "stop_label": price(stop["price"], str(quantum)),
                "market": record["market"],
                "code": record["code"],
                "name": record.get("name", record["code"]),
                "frequency": record["frequency"],
                "source_closed_at": record["source_closed_at"],
            }
        )
    return sorted(output, key=lambda p: (-p["available_at"], -p["anchor_at"], p["point_id"]))[:20]


def bind(directory, record, identity, now):
    # 选项、绑定和独立回放使用同一次读取的行情与结构，避免二次读盘时混入新版本。
    verified = source(directory, record)
    choice = next(
        (row for row in _choices(record, verified) if row["signal_id"] == identity),
        None,
    )
    if choice is None:
        raise ValueError("该参考买点已不可用，请刷新后重新选择")
    frame, snapshot, points, centers, _, plans = verified
    point = points[choice["point_id"]]
    # 绑定是罕见且明确的：即使所选历史点已离开当前筛选窗口，仍独立重放该点。
    from chanlun.screening.runner import _review_native_center_signals

    selected, rejected = _review_native_center_signals(
        snapshot,
        frame,
        [{"point": point, "center": centers[point["center_id"]], "reasons": []}],
        record["code"],
        record["frequency"],
    )
    if rejected or not selected:
        raise ValueError("该参考买点未通过确认时刻复核")
    return {
        **choice,
        "binding_id": uuid4().hex,
        "active": True,
        "bound_at": now,
        "bound_cutoff": record["source_closed_at"],
        "checked_cutoff": record["source_closed_at"],
        "price_basis_revision": snapshot["price_basis_revision"],
        "structure_price_quantum": snapshot["structure_price_quantum"],
        "stop_loss": deepcopy(plans[point["point_id"]]["stop_loss"]),
        "evidence_run_id": record["evidence_run_id"],
        "evidence": deepcopy(record["evidence"]),
        "checked_input_fingerprint": record["evidence"].get("input_fingerprint"),
        "status": "active",
        "stop_triggered_at": None,
        "reverse_point_id": None,
        "window_exited_at": None,
    }


def advance(plan, frame, snapshot, points, valid, active_ids, now):
    updated = deepcopy(plan)
    events = []
    cutoff = snapshot["source_closed_at"]
    if not plan.get("active") or cutoff < plan["checked_cutoff"]:
        return updated, events
    if snapshot["price_basis_revision"] != plan["price_basis_revision"]:
        updated.update(
            status="requires_review", detail="价格基准已变化，请重新绑定参考点"
        )
        return updated, events
    from chanlun.screening.cache import input_fingerprint

    fingerprint = input_fingerprint(frame, plan["code"], plan["frequency"])
    price_checked = cutoff == plan["checked_cutoff"] and fingerprint == plan.get(
        "checked_input_fingerprint"
    )
    if int(frame.date.iloc[0].timestamp()) > plan["checked_cutoff"]:
        updated.update(
            status="requires_review", detail="缺少连续跟踪所需的历史，请复核参考点"
        )
        return updated, events
    quantum = Decimal(str(snapshot["structure_price_quantum"]))
    old_quantum = Decimal(str(plan["structure_price_quantum"]))
    stop_price = Decimal(plan["stop_loss"]["price_tick"]) * old_quantum

    def event(kind, at, **detail):
        identity = hashlib.sha256(f"{plan['binding_id']}:{kind}".encode()).hexdigest()
        return {
            **{
                k: plan[k]
                for k in (
                    "market",
                    "code",
                    "name",
                    "frequency",
                    "binding_id",
                    "signal_id",
                    "point_id",
                )
            },
            "id": identity,
            "signal_type": "holding_risk",
            "point_type": kind,
            "stage": "triggered",
            "point_status": "triggered",
            "change": "discovered",
            "recorded_at": now,
            "available_at": at,
            "source_closed_at": cutoff,
            "reference_point_type": plan["point_type"],
            "anchor_price": plan["anchor_price"],
            "stop_price": plan["stop_price"],
            "latest_close": float(frame.close.iloc[-1]),
            "structure_price_quantum": str(old_quantum),
            "current_price_quantum": str(quantum),
            "price_basis_revision": plan["price_basis_revision"],
            "bound_cutoff": plan["bound_cutoff"],
            "stop_loss": deepcopy(plan["stop_loss"]),
            "holding": True,
            "external_notifications": True,
            **detail,
        }

    # 修订同一根收盘后也要复核。只看绑定后、截止时刻以内的已收盘 K 线。
    if not price_checked and plan.get("stop_triggered_at") is None:
        crossing = first_holding_break(frame, bound_cutoff=plan["bound_cutoff"], cutoff=cutoff,
                                       quantum=quantum, stop_price=stop_price)
        if crossing is not None:
            at, price = crossing
            updated.update(stop_triggered_at=at, stop_trigger_price=price)
            events.append(event("risk_stop", at, trigger_price=price))
    if plan.get("reverse_point_id") is None:
        point = min(_opposites(plan, points, valid, cutoff), key=reverse_order, default=None)
        if point is not None:
            updated.update(reverse_point_type=point["point_type"], reverse_price=point["anchor_price"],
                           reverse_anchor_at=point["anchor_at"])
            updated["reverse_point_id"] = point["point_id"]
            updated["reverse_at"] = point["available_at"]
            events.append(
                event(
                    "risk_reverse",
                    point["available_at"],
                    reverse_point_type=point["point_type"],
                    reverse_point_id=point["point_id"],
                    reverse_price=point["anchor_price"],
                )
            )
    if plan["signal_id"] not in active_ids and not updated.get("window_exited_at"):
        updated["window_exited_at"] = cutoff
    updated.update(
        checked_cutoff=cutoff,
        checked_at=now,
        latest_close=float(frame.close.iloc[-1]),
        detail="",
        checked_input_fingerprint=fingerprint,
        status="stop_triggered"
        if updated.get("stop_triggered_at")
        else "reverse_confirmed"
        if updated.get("reverse_point_id")
        else "active",
    )
    return updated, events


def check(plan, directory, record, active_ids, now):
    """在监控锁外检查同一市场、标的和周期。反向点复核失败时仍检查价格。"""
    try:
        if any(plan[key] != record[key] for key in ("market", "code", "frequency")):
            raise ValueError("持仓参考与复核行情不匹配")
        frame, snapshot, points, centers, valid, _ = source(directory, record)
        try:
            verified, pending = verify_opposites(
                plan, frame, snapshot, points, centers, valid
            )
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            verified, pending = {}, True
        updated, events = advance(
            plan, frame, snapshot, points, verified, active_ids, now
        )
        for event in events:
            event.update(
                evidence=deepcopy(record["evidence"]),
                evidence_run_id=record["evidence_run_id"],
            )
        updated["reverse_check_pending"] = pending
        if pending and updated["status"] != "requires_review":
            updated["detail"] = "价格止损已检查；反向信号核验待重试"
        return updated, events, pending
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return (
            {**deepcopy(plan), "status": "waiting", "detail": "风险参考证据暂不可核验"},
            [],
            True,
        )


def _opposites(plan, points, valid, cutoff):
    for point in points.values():
        if (valid.get(point["point_id"]) is True and point.get("side") == "sell"
                and point.get("status") == "confirmed" and point["anchor_at"] > plan["available_at"]
                and plan["bound_cutoff"] < point["available_at"] <= cutoff):
            yield point


def verify_opposites(plan, frame, snapshot, points, centers, valid):
    if plan.get("reverse_point_id"):
        return valid, False
    candidates = [
        {"point": point, "center": centers[point["center_id"]], "reasons": []}
        for point in _opposites(plan, points, valid, snapshot["source_closed_at"])
    ]
    if not candidates:
        return valid, False
    from chanlun.screening.runner import _review_native_center_signals

    selected, rejected = _review_native_center_signals(
        snapshot, frame, candidates, plan["code"], plan["frequency"]
    )
    checked = {item["point"]["point_id"]: True for item in selected}
    return checked, bool(rejected) or len(checked) != len(candidates)
