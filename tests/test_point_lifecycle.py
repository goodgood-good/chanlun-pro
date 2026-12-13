"""按已收盘行情复核确认、边界和持仓参考，覆盖买卖镜像与跨精度价格。"""

from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from chanlun.cl_utils.point_exits import attach_point_reviews, build_point_exit_plans
from chanlun.core.point_lifecycle import first_break, price_ticks
from chanlun.core.segment_evidence import _tick
from chanlun.screening import rules, runner
from chanlun.screening.evidence import save_evidence
from chanlun.screening.markets import market_context
from cl_app.services import holding_risk
from cl_app.services.notification_charts import _load_chart_evidence
from cl_app.services.screening import ScreeningManager
from tests.test_structure_pipeline import sample_frame


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("seed,count,weak", [(22, 2656, False), (37, 2882, True)])
def test_real_clock_first_and_second_points_replay_with_matching_macd_evidence(side, seed, count, weak):
    """固定行情经过完整 CL 和高周期 MACD，逐根核验父子关系及弱二类开关。"""
    frame = sample_frame(seed).iloc[:count].copy()
    index = frame.index.to_numpy()
    for field in ("open", "high", "low", "close"):
        frame[field] = (frame[field] + index * .005 + (index >= 1420) * 3).round(2)
    if side == "buy":
        frame[["open", "high", "low", "close"]] = (300 - frame[["open", "low", "high", "close"]].to_numpy()).round(2)
    snapshot = runner.snapshot_for(frame, "FIXTURE", "5m")
    level, = snapshot["levels"]
    first, second = [p for p in level["points"] if p["point_type"] in ("1" + side, "2" + side)]
    assert second["parent_point_id"] == first["point_id"]
    assert (second.get("variant") == "weak_divergence") == weak
    assert second["available_at"] == int(frame.date.iat[-1].timestamp())
    for point in (first, second):
        position = int(frame.date.searchsorted(pd.Timestamp(point["available_at"], unit="s", tz="UTC")))
        prefix = runner.snapshot_for(frame.iloc[:position + 1], "FIXTURE", "5m")
        earlier = runner.snapshot_for(frame.iloc[:position], "FIXTURE", "5m")
        assert point in prefix["levels"][0]["points"]
        assert not any(p["point_id"] == point["point_id"] for p in earlier["levels"][0]["points"])
    macd = first["divergence"]
    assert macd["strength_frequency"] == "30m"
    assert 0 < macd["macd_area_c"] < macd["macd_area_a"]
    assert macd["macd_area_ratio"] == pytest.approx(macd["macd_area_c"] / macd["macd_area_a"])
    context = market_context("currency", "FIXTURE", frame.date.iat[-1].to_pydatetime(), "5m", 40, 70)
    for enabled in (True, False):
        result = rules.audit_native_center_signals(snapshot, frame, context, include_weak_second=enabled)
        assert [c["point"] for c in result["selected"]] == ([] if weak and not enabled else [second])
        if weak and not enabled:
            assert any(c["point"] == second and c["reasons"] == ["VARIANT_EXCLUDED"] for c in result["rejected"])
    centers = {c["center_id"]: c for c in level["centers"]}
    macd["macd_area_ratio"] += 0.08
    checks = rules.PointSourceValidator(snapshot, centers, snapshot["screening_segments"]).validate_all(level["points"])
    assert not checks[first["point_id"]] and not checks[second["point_id"]]
    for key in ("macd_area_a", "macd_area_c", "macd_area_ratio"):
        del macd[key]
    checks = rules.PointSourceValidator(snapshot, centers, snapshot["screening_segments"]).validate_all(level["points"])
    assert not checks[first["point_id"]] and not checks[second["point_id"]]


@pytest.mark.parametrize("unit", ["1", "0.01", "0.05", "0.00000001"])
def test_price_grid_matches_segment_rounding_including_half_ticks(unit):
    quantum = Decimal(unit)
    prices = [float(quantum * Decimal(value)) for value in ("0", "0.5", "2.5", "100.499999", "100.5", "100.500001")]
    prices.extend([1.005, 2.675, 11.125, 100.000000005])
    assert price_ticks(prices, quantum).tolist() == [_tick(p, quantum) for p in prices]


@pytest.mark.parametrize("prices,unit", [
    (np.array([1.005, 2.675, 11.125], dtype=np.float32), "0.01"),
    (np.array([2**55, 2**55 + 1], dtype=np.int64), "0.00000001"),
    (np.array([9.999, 10.001]), "1e-18"),
])
def test_price_grid_preserves_small_float_ties_and_unbounded_tick_counts(prices, unit):
    quantum = Decimal(unit)
    ticks = price_ticks(prices, quantum)
    expected = [_tick(value, quantum) for value in prices]
    assert ticks.tolist() == expected
    assert first_break(ticks, 0, expected[0], "gt") == 1
    assert np.minimum.accumulate(ticks[::-1])[-1] == expected[0]


def test_chart_orders_opposite_points_by_availability_then_anchor_and_ignores_past_extremes():
    def point(key, side, anchor, known):
        return dict(point_id=key, point_type="3" + side, side=side, anchor_at=anchor, confirmed_at=known,
                    available_at=known, price_basis_revision="unit", status="confirmed", anchor_tick=1200,
                    invalidation_tick=1000 if side == "buy" else 1300, evidence_scope="native_center_signal",
                    source_kind="segment", structural_level=0, formal_point_issued=True)

    points = [point("buy", "buy", 100, 200), point("past", "sell", 200, 300),
              point("a", "sell", 400, 500), point("z", "sell", 300, 500)]
    snapshot = dict(analysis_scope="native_centers", price_basis_revision="unit", source_closed_at=500,
                    structure_price_quantum="0.01", levels=[{"points": points}])
    snapshot["point_exit_plans"] = build_point_exit_plans(snapshot, native_source_valid={p["point_id"]: True for p in points})
    plan = snapshot["point_exit_plans"]["buy"]
    assert plan["take_profit"]["point_id"] == "z"
    attach_point_reviews(snapshot, [100, 200, 300, 400, 500], [10.5, 10.0, 9.995, 9.99, 8.0], [12.0] * 5, [11.0] * 5)
    assert plan["review"]["first_break_at"] == 400
    assert plan["review"]["first_break_price"] == 9.99
    assert plan["review"]["known_close"] == 11.0


def test_window_end_and_distance_are_independent_rejections():
    frame = sample_frame()
    snapshot = runner.snapshot_for(frame, "FIXTURE", "5m")
    ctx = market_context("currency", "FIXTURE", frame.date.iloc[-1].to_pydatetime(), "5m", 20, 60)
    result = rules.audit_native_center_signals(snapshot, frame, ctx, max_anchor_gain_pct=0)
    item, = result["rejected"]
    assert item["reasons"] == ["CONFIRMING_SEGMENT_COMPLETED", "ANCHOR_DISTANCE_EXCEEDED"]
    assert not result["selected"]
    for changed in (dict(symbol="OTHER"), dict(market="hk")):
        with pytest.raises(ValueError, match="context"):
            rules.audit_native_center_signals(snapshot, frame, {**ctx, **changed})
    frame.attrs["structure_price_quantum"] = "0.1"
    with pytest.raises(ValueError, match="quantum"):
        rules.audit_native_center_signals(snapshot, frame, ctx)


def test_batch_validates_segments_once_and_never_reuses_a_mutated_proof(monkeypatch):
    from chanlun.core import segment_evidence

    snapshot = runner.snapshot_for(sample_frame(45), "FIXTURE", "5m")
    level, = snapshot["levels"]
    points = level["points"]
    assert len(points) == 2
    centers = {c["center_id"]: c for c in level["centers"]}
    validator = rules.PointSourceValidator(snapshot, centers, snapshot["screening_segments"])
    standalone = {p["point_id"]: validator.valid(p) for p in points}
    assert all(standalone.values())
    calls = []
    original = segment_evidence.validated_snapshot_units
    monkeypatch.setattr(segment_evidence, "validated_snapshot_units",
                        lambda *args: calls.append(1) or original(*args))
    assert validator.validate_all(points) == standalone and len(calls) == 1
    assert not validator.validate_all([points[0], points[0]])[points[0]["point_id"]]
    cut = snapshot["native_result"]["overlays"]["segments"][-1]
    unit = snapshot["screening_segments"][0]
    for item, key in ((unit, "end_tick"), (unit, "confirmed_at"), (cut, "time")):
        previous = item[key]
        item[key] += 1
        assert not any(validator.validate_all(points).values())
        item[key] = previous
        assert validator.validate_all(points) == standalone
    center = centers[points[0]["center_id"]]
    center["core"]["zg_tick"] += 1
    assert not validator.validate_all(points)[points[0]["point_id"]]
    assert center["core"]["zg_tick"] != center["signal_certificate"]["core"]["zg_tick"]


def test_source_cross_checks_prices_identity_and_replaced_members():
    from copy import deepcopy
    from chanlun.screening.evidence import _current_level_catalog

    snapshot = runner.snapshot_for(sample_frame(45), "FIXTURE", "5m")
    catalog, centers = _current_level_catalog(snapshot)
    points = snapshot["levels"][0]["points"]
    validator = rules.PointSourceValidator(snapshot, centers, snapshot["screening_segments"])
    original = points[0]
    key = original["point_id"]
    assert all(validator.validate_all(points).values())
    for field in ("anchor_price", "invalidation_price", "center_zd_price", "center_zg_price",
                  "center_zg_tick", "center_ordinal"):
        points[0] = {**original, field: original[field] + 1}
        assert not validator.validate_all(points)[key]
    points[0] = deepcopy(original)
    points[0]["points"][0]["time"] += 300
    assert not validator.valid(points[0])
    points[0] = {**original, "point_id": "other"}
    assert not validator.validate_all(points)["other"]
    points[0] = points[1]
    with pytest.raises(ValueError, match="重复"):
        _current_level_catalog(snapshot)
    points[0] = catalog[key]
    assert validator.validate_all(points)[key]
    owner = original["center_id"]
    centers[owner] = {**centers[owner], "processing_complete": False}
    assert not validator.validate_all(points)[key] and not validator.valid(original)


@pytest.mark.parametrize("precision", [2, 3, 9])
def test_confirmation_price_is_recorded_at_the_actual_close_not_the_last_trade(precision):
    frame = sample_frame(45)
    quantum = Decimal(1).scaleb(-precision)
    if precision != 2:
        frame.attrs["structure_price_quantum"] = str(quantum)
        for field in ("open", "high", "low", "close"):
            frame[field] = (frame[field] / 10 ** (precision - 2)).round(precision)
    full = runner.snapshot_for(frame, "FIXTURE", "5m")
    point = next(p for p in full["levels"][0]["points"] if p["point_type"] == "3buy")
    review = full["point_exit_plans"][point["point_id"]]["review"]
    assert (point["anchor_tick"], point["invalidation_tick"]) == (10180, 10094)
    assert review["confirmation_delay_bars"] == 64
    assert review["known_close"] == frame.close.iloc[3054] == float(10350 * quantum)
    assert review["known_close"] != frame.close.iloc[-1]
    assert review["known_bar_at"] == point["available_at"]


@pytest.mark.parametrize("label", ["start", "end"])
def test_only_closed_bars_advance_the_boundary_and_use_the_provider_coordinate(label):
    from chanlun.cl_utils.strict_chart_runtime import build_strict_chart_cd
    from chanlun.cl_utils.tv_chart import cl_data_to_tv_chart

    frame = sample_frame(45).iloc[:3199].copy()
    expected = int(frame.date.iloc[-1].timestamp())
    frame.attrs["bar_time_label"] = label
    if label == "start":
        frame["date"] -= pd.Timedelta(minutes=5)
    context = dict(market="currency", code="FIXTURE", frequency="5m")
    for closed in (False, True):
        runtime = build_strict_chart_cd(frame=frame, last_bar_closed=closed, **context)
        chart = cl_data_to_tv_chart(frame, {}, strict_runtime=runtime, **context)
        plans = chart["strict_structure"]["point_exit_plans"]
        review, = (p["review"] for p in plans.values() if p["side"] == "buy")
        assert review["known_bar_at"] == int(frame.date.iloc[3054].timestamp())
        assert review["known_close"] == 103.5
        assert review["first_break_at"] == (expected if closed else None)
        assert review["first_break_bar_at"] == (int(frame.date.iat[-1].timestamp()) if closed else None)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_live_and_frozen_charts_agree_with_screening_on_the_first_break(monkeypatch, side):
    frame = sample_frame(45)
    if side == "sell":
        frame[["open", "high", "low", "close"]] = (220 - frame[["open", "low", "high", "close"]].to_numpy()).round(2)
    snapshot = runner.snapshot_for(frame, "FIXTURE", "5m")
    ctx = market_context("currency", "FIXTURE", frame.date.iloc[-1].to_pydatetime(), "5m", 20, 60)
    result = rules.audit_native_center_signals(snapshot, frame, ctx, point_types=["3" + side])
    rejected, = result["rejected"]
    point = rejected["point"]
    plan = snapshot["point_exit_plans"][point["point_id"]]
    assert rejected["reasons"] == ["STRUCTURAL_STOP_TRIGGERED"]
    assert rejected["invalidated_at"] == plan["review"]["first_break_at"] == int(frame.date.iloc[-2].timestamp())
    assert rejected["trigger_price"] == plan["review"]["first_break_price"]
    bars = [[int(row.date.timestamp()), row.open, row.high, row.low, row.close, row.volume]
            for row in frame.itertuples()]
    manager = ScreeningManager(warm_results=False)
    monkeypatch.setattr(manager, "evidence", lambda *args, **kw: {
        "snapshot": snapshot, "bars": bars, "candidate": {}, "focus_point": point})
    history = manager.evidence_history("fixture", "FIXTURE", "5m", point["point_id"],
                                       first=True, start=0, end=0, market="currency")
    assert history["strict_structure"]["point_exit_plans"][point["point_id"]] == plan
    assert history["strict_structure"]["screening_focus_point_id"] == point["point_id"]
    assert "screening_focus_point_id" not in snapshot


def test_binding_replays_once_and_uses_only_post_binding_candles(tmp_path, monkeypatch):
    frame = sample_frame(45)
    prefix = frame.iloc[:3055].copy()
    snapshot = runner.snapshot_for(prefix, "FIXTURE", "5m")
    run = "a" * 32
    manifest = save_evidence(tmp_path / run, "FIXTURE", "5m", prefix, snapshot)
    record = dict(evidence_run_id=run, code="FIXTURE", market="currency", frequency="5m",
                  source_closed_at=snapshot["source_closed_at"], evidence=manifest)
    choice, = holding_risk.choices(tmp_path, record)
    reads = []
    original = holding_risk.load_evidence
    monkeypatch.setattr(holding_risk, "load_evidence", lambda *args: reads.append(1) or original(*args))
    plan = holding_risk.bind(tmp_path, record, choice["signal_id"], snapshot["source_closed_at"] + 1)
    assert len(reads) == 1 and plan["active"]
    for wrong in ({"market": "us"}, {"frequency": "30m"}, {"code": "OTHER"}):
        pending, messages, retry = holding_risk.check({**plan, **wrong}, tmp_path, record, set(), 1800000000)
        assert retry and not messages and pending["status"] == "waiting"
    assert len(reads) == 1
    full = runner.snapshot_for(frame, "FIXTURE", "5m")
    updated, events = holding_risk.advance(plan, frame, full, {}, {}, set(), 1800000000)
    event, = events
    assert event["available_at"] == updated["stop_triggered_at"] == int(frame.date.iloc[-2].timestamp())
    assert event["trigger_price"] == updated["stop_trigger_price"] == frame.low.iloc[-2]
    assert holding_risk.advance(updated, frame, full, {}, {}, set(), 1800000001)[1] == []
    follow = "b" * 32
    event.update(evidence_run_id=follow, evidence=save_evidence(tmp_path / follow, "FIXTURE", "5m", frame, full))
    assert _load_chart_evidence(event, tmp_path)[2]["anchor_at"] == updated["stop_triggered_at"]
    with pytest.raises(ValueError, match="risk chart stop"):
        _load_chart_evidence({**event, "available_at": full["source_closed_at"]}, tmp_path)
    with pytest.raises(ValueError, match="different markets"):
        _load_chart_evidence({**event, "market": "hk"}, tmp_path)


def test_binding_requires_anchor_in_candle_and_matching_known_close(tmp_path):
    frame = sample_frame(45).iloc[:3055].copy()
    snapshot = runner.snapshot_for(frame, "FIXTURE", "5m")
    run = "b" * 32
    manifest = save_evidence(tmp_path / run, "FIXTURE", "5m", frame, snapshot)
    record = dict(evidence_run_id=run, code="FIXTURE", market="currency", frequency="5m",
                  source_closed_at=snapshot["source_closed_at"], evidence=manifest)
    source = holding_risk.source(tmp_path, record)
    choice, = holding_risk._choices(record, source)
    anchor = source[0].date.searchsorted(pd.Timestamp(choice["anchor_at"], unit="s", tz="UTC"))
    changed = source[0].copy()
    changed.loc[changed.index[anchor], "high"] = choice["anchor_price"] - .01
    assert not holding_risk._choices(record, (changed, *source[1:]))
    changed = source[0].copy()
    changed.loc[changed.index[-1], "close"] += .01
    assert not holding_risk._choices(record, (changed, *source[1:]))


def test_risk_evidence_requires_first_break_on_current_tick_grid(tmp_path, monkeypatch):
    from chanlun.screening import evidence

    frame = pd.DataFrame({"date": pd.to_datetime([100, 200, 300, 400, 500], unit="s", utc=True),
                          "low": [9.50, 10.01, 10.003, 9.97, 9.96]})
    snapshot = dict(source_closed_at=400, analysis_scope="native_centers", structure_price_quantum="0.01",
                    price_basis_revision="same")
    monkeypatch.setattr(evidence, "load_evidence", lambda *args: (frame, snapshot, {"verified": True}))
    item = dict(evidence_run_id="a"*32, code="TEST", frequency="5m", source_closed_at=400,
                evidence={}, signal_type="holding_risk", point_type="risk_stop", price_basis_revision="same",
                structure_price_quantum="0.001", current_price_quantum="0.01", stop_price=10.002,
                stop_loss={"price_tick":10002}, trigger_price=10.003, available_at=300, bound_cutoff=100)
    assert _load_chart_evidence(item, tmp_path)[2]["anchor_at"] == 300
    with pytest.raises(ValueError, match="risk chart stop"):
        _load_chart_evidence({**item, "available_at": 400, "trigger_price": 9.97}, tmp_path)
    with pytest.raises(ValueError, match="outside"):
        _load_chart_evidence({**item, "available_at": 500, "trigger_price": 9.96}, tmp_path)


def test_reverse_ranking_and_stop_rounding_stay_consistent_on_recheck():
    frame = pd.DataFrame({"date": pd.to_datetime([100, 200, 300, 400], unit="s", utc=True),
                          "low": [1.0, 10.001, 9.999, 10.003], "close": [11.0] * 4})
    snap = dict(source_closed_at=400, structure_price_quantum="0.001", price_basis_revision="same")
    plan = dict(market="a", code="TEST", name="样本", frequency="5m", point_type="3buy", active=True,
                binding_id="a", signal_id="b", point_id="entry", anchor_price=11, available_at=100,
                stop_price=10, bound_cutoff=100, checked_cutoff=100, stop_loss={"price_tick": 1000},
                price_basis_revision="same", structure_price_quantum="0.01")
    points = {k: dict(point_id=k, point_type="3sell", anchor_at=anchor, anchor_price=12,
                      available_at=400, status="confirmed", side="sell") for k, anchor in (("a", 300), ("z", 200))}
    valid = dict(a=True, z=True)
    unchanged = frame.assign(low=[1, 10.001, 10, 10.003])
    updated, events = holding_risk.advance(plan, unchanged, snap, points, valid, {"b"}, 401)
    assert [e["point_type"] for e in events] == ["risk_reverse"]
    assert updated["reverse_point_id"] == "z" and updated["reverse_anchor_at"] == 200
    revised, events = holding_risk.advance(updated, frame, snap, points, valid, set(), 402)
    assert [e["point_type"] for e in events] == ["risk_stop"]
    assert revised["stop_triggered_at"] == 300 and revised["window_exited_at"] == 400
