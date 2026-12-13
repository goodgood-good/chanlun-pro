"""同一条行情在主图、选股和历史截止处应给出相同的结构事实。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from random import Random

import pandas as pd
import pytest

from chanlun.cl_utils.strict_chart import build_native_center_snapshot
from chanlun.cl_utils.strict_chart_runtime import build_strict_chart_cd
from chanlun.screening.runner import _snapshot_from_runtime, scan_symbol


def sample_frame(seed=0):
    random = Random(seed)
    first = datetime(2024, 1, 1, tzinfo=timezone.utc)
    level = 10000
    rows = []
    for bar in range(3200):
        level += random.randrange(-15, 16)
        price = level + 13 * abs(bar % 14 - 7) + 16 * abs(bar % 52 - 26)
        high = price + random.randrange(3, 15)
        low = price - random.randrange(3, 15)
        rows.append((first + timedelta(minutes=bar * 5), price / 100, high / 100,
                     low / 100, price / 100, 500))
    frame = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
    frame.attrs.update(structure_price_quantum="0.01", price_basis_revision="gold-v1", screening_market="currency")
    return frame


def snapshot(frame):
    runtime = build_strict_chart_cd(market="currency", code="FIXTURE", frequency="5m",
                                    frame=frame, last_bar_closed=True)
    assert runtime.cd is not None, runtime.error_message
    timestamps = tuple(int(stamp.timestamp()) for stamp in frame.date)
    chart = build_native_center_snapshot(runtime.cd, interval="5m", display_bar_closed_at=timestamps)
    return runtime, chart


def test_chart_and_screening_publish_the_same_confirmed_structure():
    frame = sample_frame()
    runtime, chart = snapshot(frame)
    screen = _snapshot_from_runtime(frame, "FIXTURE", "5m", runtime)
    assert chart["levels"] == screen["levels"]
    level = chart["levels"][0]
    assert (len(runtime.cd.get_bis()), len(runtime.cd.get_xds())) == (169, 34)
    assert [(c["native"]["start"], c["native"]["end"]) for c in level["centers"]] == [(2, 18), (19, 32)]
    assert {row["render_kind"] for row in level["centers"]} == {"segment_center"}
    assert set(level) == {"structural_level", "native_level", "label", "origin", "centers", "points"}
    raw_level, = chart["native_result"]["overlays"]["levels"]
    assert set(raw_level) == {"level", "pivots", "unprocessed_unit_ids"}
    point, = level["points"]
    assert (point["point_type"], point["anchor_tick"], point["anchor_at"],
            point["confirmed_at"], point["available_at"]) == ("3buy", 10715, 1704699000, 1704732000, 1704732000)
    at = datetime.fromtimestamp(point["confirmed_at"], timezone.utc)
    _, earlier = snapshot(frame.loc[frame.date < at])
    _, confirmed = snapshot(frame.loc[frame.date <= at])
    assert point["point_id"] not in {p["point_id"] for l in earlier["levels"] for p in l["points"]}
    assert point["point_id"] in {p["point_id"] for l in confirmed["levels"] for p in l["points"]}


def test_extending_center_keeps_all_confirmed_members():
    _, chart = snapshot(sample_frame(seed=6))
    center, = chart["levels"][0]["centers"]
    assert (center["native"]["start"], center["native"]["end"]) == (1, 23)


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("overlapping_envelopes", [False, True])
def test_first_and_second_points_use_adjacent_centers(side, overlapping_envelopes):
    from chanlun.core.macd_htf import StrengthSnapshot
    from chanlun.core.points import admit_source_points, build_source_turn_points
    from chanlun.core.structure_analysis import MarketClock, StructureAnalysis, _scan_segments
    from chanlun.core.types.structure import ConstituentUnit, SourceKind

    ticks = [0, 10, 3, 9, 4, 13, 11, 20, 14, 19, 15, 22, 20, 24, 18, 21, 19, 22]
    if overlapping_envelopes:
        # 两个主体区间 [3, 21] 与 [25, 42] 分离，但第一次失败离开把前中枢扩展到了 26。
        ticks = [0, 17, 6, 21, 3, 26, 3, 34, 29, 42, 25, 54, 49, 60]
    if side == "buy":
        ticks = [100 - tick for tick in ticks]
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    times = [base + timedelta(minutes=5 * i) for i in range(len(ticks) + 1)]
    units = tuple(
        ConstituentUnit(
            unit_id=f"s{i}", structural_level=0, source_kind=SourceKind.SEGMENT, price_basis_revision="fixture",
            direction="up" if b > a else "down", start_tick=a, end_tick=b, low_tick=min(a, b), high_tick=max(a, b),
            market_start=times[i], market_end=times[i + 1], confirmed_at=times[i + 2], available_at=times[i + 2],
            low_market_time=times[i if b > a else i + 1], high_market_time=times[i + 1 if b > a else i],
            formed_at=times[i + 2], locked=True, child_ids=(f"p{i}",),
        ) for i, (a, b) in enumerate(zip(ticks, ticks[1:]))
    )

    class Strength:
        frequency = "30m"

        def snapshot(self, unit):
            area = 10 if unit.child_ids[0] == "s4" else 2
            signed = area if unit.direction == "up" else -area
            return StrengthSnapshot(unit.unit_id, unit.direction, area, signed, signed, "macd_htf", unit.available_at)

    def points_at(end):
        source = StructureAnalysis.__new__(StructureAnalysis)
        source.units, source.quantum = units[:end], Decimal("1")
        source.clock = MarketClock.for_market("currency")
        source.price_basis_revision, source.frequency = "fixture", "5m"
        source.closed_through, source.canonical_material = units[end - 1].available_at, {}
        source.raw, clocks, scan = _scan_segments(source.units, source.clock, source.quantum, len(ticks))
        source.levels = source.raw["overlays"]["levels"]
        source.cuts = source.raw["overlays"]["segments"]
        source.pivot_known_at = clocks.pivot_availability_times()
        source.pivot_body_known_at = clocks.pivot_body_availability_times()
        source.pivot_member_known_at = clocks.pivot_member_availability_times()
        source.center_result = source._centers(scan)
        return admit_source_points(build_source_turn_points(source, Strength()), source)[0]

    assert not points_at(12)
    if overlapping_envelopes:
        assert not points_at(13)
        return
    assert [point["point_type"] for point in points_at(13)] == ["1" + side]
    first, second = points_at(len(units))
    assert (first["point_type"], first["anchor_tick"]) == ("1" + side, ticks[13])
    assert (first["divergence"]["macd_area_a"], first["divergence"]["macd_area_c"],
            first["divergence"]["macd_area_ratio"]) == (10, 2, 0.2)
    assert (second["point_type"], second["anchor_tick"]) == ("2" + side, ticks[15])
    assert second["parent_point_id"] == first["point_id"]
    assert second["source_turn_witness"]["parent_witness"] == first["source_turn_witness"]


def test_retired_combination_cannot_start_a_scan(tmp_path):
    with pytest.raises(ValueError, match="当前结构策略"):
        scan_symbol({"code": "FIXTURE"}, {"strategy": "5m_with_1m_confirmation"}, {}, tmp_path)


def test_cached_centers_recheck_changed_endpoint_price():
    from chanlun.core.center_scan import segment_center_pivots

    runtime, _ = snapshot(sample_frame())
    source = runtime.cd.structure_analysis()
    assert segment_center_pivots(source.units, source.cuts, source.quantum)[0].centers
    changed = [dict(cut) for cut in source.cuts]
    changed[0]["value"] += 1
    with pytest.raises(ValueError, match="member endpoints"):
        segment_center_pivots(source.units, changed, source.quantum)


def test_cached_locked_prefix_still_validates_unlocked_tail():
    from chanlun.core.center_scan import scan_minimum_centers

    runtime, _ = snapshot(sample_frame())
    first, second = runtime.cd.get_segment_units()[:2]
    prefix = scan_minimum_centers((first,))
    tail = replace(second, locked=False, confirmed_at=None, forming=True, formed_at=None)
    assert scan_minimum_centers((first, tail)) == prefix
    with pytest.raises(ValueError, match="unit ids must be unique"):
        scan_minimum_centers((first, replace(tail, unit_id=first.unit_id)))


def test_chart_and_screening_use_the_confirmed_segments_from_cl(monkeypatch):
    from collections import OrderedDict
    from chanlun.core import segment_evidence
    from chanlun.core.xd_calculator import XdCalculator

    calls = []
    calculate = XdCalculator.calculate

    def count_calculation(calculator, *args, **kwargs):
        calls.append(calculator)
        return calculate(calculator, *args, **kwargs)

    monkeypatch.setattr(XdCalculator, "calculate", count_calculation)
    monkeypatch.setattr(segment_evidence, "_material_units", OrderedDict())
    frame = sample_frame()
    frame["date"] = frame.date.dt.tz_convert("Asia/Shanghai")
    runtime, chart = snapshot(frame)
    screen = _snapshot_from_runtime(frame, "FIXTURE", "5m", runtime, include_consolidation=True)
    units = runtime.cd.get_segment_units()
    assert calls == [runtime.cd.xd_calculator]
    assert screen["levels"] == chart["levels"]
    assert all(unit.locked and unit.market_start.utcoffset() == timedelta(0) for unit in units)
    assert "native_consolidation_checks" not in screen
    assert screen["native_consolidation_alerts"]
    assert all(alert["status"] == "confirmed" for alert in screen["native_consolidation_alerts"])

    # 同进程复核应复用完整材料键，冷读取历史记录仍须从冻结笔独立构段。
    saved = screen["screening_segments"]
    assert segment_evidence.validated_snapshot_units(screen, saved) == units
    assert calls == [runtime.cd.xd_calculator]
    monkeypatch.setattr(segment_evidence, "_material_units", OrderedDict())
    archived = segment_evidence.validated_snapshot_units(screen, saved)
    assert len(calls) == 2 and calls[1] is not runtime.cd.xd_calculator
    assert [segment_evidence.unit_payload(u) for u in archived] == saved
    assert [u.confirmed_at.isoformat() for u in archived] == [u.confirmed_at.isoformat() for u in units]
    with pytest.raises(ValueError, match="differs from pen replay"):
        segment_evidence.validated_snapshot_units(screen, [{**saved[0], "end_tick": -1}, *saved[1:]])


def test_frozen_current_center_replays_without_retired_fields():
    from copy import deepcopy
    from chanlun.screening.center_evidence import source_center_source_valid

    frame = sample_frame()
    runtime, _ = snapshot(frame)
    screen = _snapshot_from_runtime(frame, "FIXTURE", "5m", runtime)
    by_id = {unit["unit_id"]: unit for unit in screen["screening_segments"]}
    center = deepcopy(screen["levels"][0]["centers"][0])
    certificate = center["signal_certificate"]
    assert "higher_center_member_trend_ids" not in certificate
    certificate["higher_center_member_trend_ids"] = []
    assert source_center_source_valid(screen, center, by_id, screen["source_closed_at"])
    certificate["core"]["zg_tick"] += 1
    assert not source_center_source_valid(screen, center, by_id, screen["source_closed_at"])


@pytest.mark.parametrize("frequency", ["5m", "30m"])
@pytest.mark.parametrize("kind", ["3buy", "3sell"])
def test_valid_third_points_are_symmetric_without_first_center_proof(tmp_path, frequency, kind):
    from chanlun.screening import POLICY
    from chanlun.screening.markets import market_context
    from cl_app.services.screening import ScreeningManager
    import json

    frame = sample_frame(seed=45).iloc[:3055].copy()
    frame["date"] = pd.date_range(frame.date.iat[0], periods=len(frame), freq=frequency.replace("m", "min"))
    if kind == "3sell":
        # 反射同一段价格并交换高低值，用相同的时序检验卖点。
        prices = (220 - frame.open, 220 - frame.low, 220 - frame.high, 220 - frame.close)
        for column, price in zip(("open", "high", "low", "close"), prices):
            frame[column] = price.round(2)
    cutoff = frame.date.iat[-1].to_pydatetime()
    context = market_context("currency", "FIXTURE", cutoff, frequency, 20, 60)
    settings = {"frequencies": [frequency], "point_types": [kind], "alert_mode": "native_center_signals",
                "timeframe_policy": POLICY, "strategy": "direct_structural", "structural_levels": [0]}
    stock = {"code": "FIXTURE", "name": "回放样本", "market": "currency"}
    result = scan_symbol(stock, settings, {frequency:context}, tmp_path, _frozen_frames={frequency:frame})
    row, = result["rows"]
    candidate, = row["selected"]
    assert candidate["point"]["point_type"] == kind and all(candidate["audit"].values())
    (tmp_path / "results.jsonl").write_text(json.dumps(result) + "\n", encoding="utf8")
    reader = ScreeningManager(root=tmp_path, warm_results=False)
    view = reader._read_results(tmp_path, {"run_id":"a"*32, "status":"completed", "source_current":True,
                                           "completed":1, "settings":settings, "source_revision":"fixture"})
    saved, = view["selected"]
    assert saved["point"] == candidate["point"] and saved["selection_status"] == "confirmed"
    assert saved["center_sequence"]["state"] != "first"
    assert saved["confirmation_timing"]["known_close"] == saved["exit_plan"]["known_close"] == frame.close.iat[-1]
    candidate["confirmation_timing"]["known_close"] += 1
    (tmp_path / "results.jsonl").write_text(json.dumps(result) + "\n", encoding="utf8")
    damaged = reader._read_results(tmp_path, {"run_id":"a"*32, "status":"completed", "source_current":True,
                                              "completed":1, "settings":settings, "source_revision":"fixture"})
    assert not damaged["selected"] and damaged["errors"][0]["reasons"] == ["EVIDENCE_MISSING"]
