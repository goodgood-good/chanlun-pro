"""用可核对的价格、指标和时刻验证结构证据及历史展示。"""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from chanlun.cl_utils.point_exits import display_frozen_structure
from chanlun.core import macd_htf as strength
from chanlun.core import strict_base_config
from chanlun.screening.center_evidence import is_point_preview, point_preview_id
from chanlun.core.points import retest_variant_valid, weak_retest_evidence
from chanlun.core.macd_htf import contraction_source_valid
from chanlun.core.point_evidence import (
    CONSOLIDATION_EVIDENCE_VERSION, POINT_EVIDENCE_VERSION, consolidation_evidence_supported,
    point_evidence_supported,
)
from chanlun.screening import evidence


def test_profile_contains_only_calculation_inputs():
    config = strict_base_config()
    assert set(config) == {"structure_engine", "idx_macd_fast", "idx_macd_slow", "idx_macd_signal"}
    assert (config["idx_macd_fast"], config["idx_macd_slow"], config["idx_macd_signal"]) == (12, 26, 9)
    config["idx_macd_slow"] = 1
    assert strict_base_config()["idx_macd_slow"] == 26


def test_archived_membership_and_current_signal_use_different_version_bounds():
    assert point_evidence_supported({"evidence_version": POINT_EVIDENCE_VERSION})
    previous = {"evidence_version": POINT_EVIDENCE_VERSION - 1}
    assert point_evidence_supported(previous, allow_older=True)
    assert not point_evidence_supported(previous)
    assert point_evidence_supported({"evidence_version": 7}, frozen=True)
    assert not point_evidence_supported({"evidence_version": 6}, frozen=True)
    for version in (True, 0, POINT_EVIDENCE_VERSION + 1, "7"):
        assert not point_evidence_supported({"evidence_version": version}, allow_older=True)
    assert not point_evidence_supported({"evidence_version": POINT_EVIDENCE_VERSION, "rule_basis": "other"})
    assert consolidation_evidence_supported({"evidence_version": CONSOLIDATION_EVIDENCE_VERSION})
    assert not consolidation_evidence_supported({"evidence_version": CONSOLIDATION_EVIDENCE_VERSION - 1})


@pytest.mark.parametrize(("side", "boundary"), [("buy", 99), ("sell", 101)])
def test_weak_retest_uses_three_members_and_decreasing_positive_area(monkeypatch, side, boundary):
    units = [SimpleNamespace(unit_id=k, area=area) for k, area in (("first", 16), ("bounce", 2), ("test", 6))]
    measured = []

    def snapshot(unit):
        measured.append(unit.unit_id)
        return SimpleNamespace(histogram_area=unit.area)

    def compare(earlier, later, provider, *, kind):
        assert kind == "consolidation"
        return SimpleNamespace(strength_source="macd_htf", price_extreme_confirmed=True, histogram_area_decayed=True,
                               compare_histogram_area=provider.snapshot(earlier).histogram_area,
                               signal_histogram_area=provider.snapshot(later).histogram_area)

    macd = SimpleNamespace(frequency="5m", snapshot=snapshot)
    monkeypatch.setattr(strength, "compare_divergence", compare)
    witness = weak_retest_evidence(*units, macd)
    assert measured == ["first", "test"]
    assert "rule_basis" not in witness and witness["macd_area_ratio"] == 6 / 16
    first, bounce, retest = ({"unit_id": unit.unit_id} for unit in units)
    retest["low_tick" if side == "buy" else "high_tick"] = boundary

    def valid(item):
        return retest_variant_valid({"side": side, "variant": "weak_divergence", "divergence": item},
                                    100, "5m", first, bounce, retest)

    assert valid(witness)
    assert not valid({**witness, "macd_area_ratio": 0.99})
    assert not valid({**witness, "source_unit_ids": ["first", "test", "bounce"]})
    assert not valid({**witness, "strength_frequency": "1m"})
    assert not valid({**witness, "kind": "different"})
    units[0].area = float("inf")
    assert weak_retest_evidence(*units, macd) is None


def test_momentum_requires_a_closed_decrease_without_a_recovery():
    sample = {"momentum_times": [10, 20], "momentum_values": [4, 2],
              "momentum_checked_at": 30, "momentum_latest": 1}
    assert contraction_source_valid(sample, 10, 30)
    assert not contraction_source_valid({**sample, "momentum_latest": 3}, 10, 30)
    assert not contraction_source_valid({**sample, "momentum_times": [20, 10]}, 10, 30)
    assert not contraction_source_valid({**sample, "momentum_checked_at": 31}, 10, 30)


def test_history_display_discards_only_reference_notes():
    old = {"point_exit_sources": {"manual": {"path": "old-attachment"}},
           "point_exit_plans": {"p": {"stop_loss": {"price_tick": 25, "sources": ["manual"]},
                                      "take_profit": {"price": 30, "basis": "opposite_point"}}},
           "macd_zero_axis_operational_state": {"rule_source_ref": "old-attachment", "dif": -1},
           "source_causal_evidence": {"segments": {"s": 123}}}
    original = deepcopy(old)
    view = display_frozen_structure(old)
    assert old == original
    assert "point_exit_sources" not in view
    assert view["point_exit_plans"]["p"] == {"stop_loss": {"price_tick": 25},
                                            "take_profit": {"price": 30, "basis": "opposite_point"}}
    assert view["macd_zero_axis_operational_state"] == {"dif": -1}
    assert view["source_causal_evidence"] == original["source_causal_evidence"]


def test_archived_zero_axis_filter_checks_values_clocks_and_declared_period():
    fact = {"physical_frequency": "5m", "declared_minimum_frequency": None, "indicator_state": "both_below_zero",
            "risk_filter_state": "not_applied_without_declared_minimum_period", "bar_market_at": 100,
            "known_at": 101, "dif": -1, "dea": -2, "zero_axis_boundary": False,
            "formal_structure_independent": True, "tradable": False}
    def apply(source, minimum="5m"):
        return evidence._risk_on_declared_period(source, physical_frequency="5m",
                                                minimum_frequency=minimum, source_closed_at=102)
    assert apply(fact)["risk_filter_state"] == "basic_avoid_on_selected_period"
    assert apply(fact, "1m")["risk_filter_state"] == "not_applicable_to_other_period"
    for change in ({"known_at": 103}, {"dea": 0}, {"dif": float("nan")},
                   {"zero_axis_boundary": True}, {"tradable": True}):
        with pytest.raises(ValueError):
            apply({**fact, **change})


def test_minute_witnesses_are_recovered_from_the_frozen_point(monkeypatch, tmp_path):
    snap = {"symbol": "TEST", "source_frequency": "1m", "source_closed_at": 100, "snapshot_revision": "stored",
            "price_basis_revision": "raw", "levels": [{"points": [
                {"point_id": "id", "point_type": "1buy", "side": "buy", "source_kind": "segment",
                 "structural_level": 0, "price_basis_revision": "raw", "status": "confirmed",
                 "anchor_at": 40, "anchor_tick": 25, "confirmed_at": 60, "available_at": 60}]}]}
    monkeypatch.setattr(evidence, "load_evidence", lambda *a: (None, snap, {"complete": True, "verified": True}))
    row = {"lower_buy_point_ids": ["id"], "lower_witness_known_from": 50}
    (point,) = evidence.verified_minute_buy_points(tmp_path, "TEST", row)
    assert (point["point_id"], point["known_at"], point["tradable"]) == ("id", 60, False)
    with pytest.raises(ValueError):
        evidence.verified_minute_buy_points(tmp_path, "TEST", {**row, "lower_buy_point_ids": ["other"]})


def test_preview_uses_its_structural_identity():
    key = "example-hypothesis"
    preview = {"status": "approaching", "confirmed_at": None, "formal_point_issued": False,
               "point_id": point_preview_id(key), "preview_key": key}
    assert is_point_preview(preview)
    assert not is_point_preview({**preview, "point_id": "different"})
    assert not is_point_preview({**preview, "preview_key": "different"})
    assert not is_point_preview({**preview, "rule_basis": "unknown"})
    assert not is_point_preview({**preview, "formal_point_issued": True})
def test_display_preferences_keep_only_current_center_choices():
    import json
    from cl_app.services.account_preferences import _normalize_display_config

    values = {"schema": "chanlun-chart-config-v9", "bi": True, "center_L0": True, "center_L1": True,
              "center_period_5m": False, "center_period_30m": True, "point_period_30m": True}
    normalized = json.loads(_normalize_display_config("cl_show_config_1_5", json.dumps(values)))
    assert normalized == {"schema": values["schema"], "bi": True, "center_L0": True,
                          "center_period_5m": False, "point_period_30m": True}
