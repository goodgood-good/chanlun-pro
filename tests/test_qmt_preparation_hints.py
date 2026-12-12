from datetime import datetime, timedelta

import pandas as pd
import pytest

from chanlun.screening import closing_bar, tail_preparation
from chanlun.screening.markets import CN


def sample_windows():
    start = datetime(2026, 12, 3, 9, 30, tzinfo=CN)
    code = "SH.600100"
    five = pd.DataFrame([
        (code, start + timedelta(minutes=5 * i), 10.0, 12.0, 9.0, 11.0, float(i))
        for i in range(1, 14)
    ], columns=["code", "date", "open", "high", "low", "close", "volume"])
    five.attrs.update(price_basis_provider="qmt", price_basis_revision="unchanged", structure_price_quantum="0.01",
                      source_time_contract={"provider":"qmt", "source_frequency":"5m", "time_label":"end"})
    thirty = five.iloc[[5, 11]].copy().reset_index(drop=True)
    thirty["volume"] = [21.0, 57.0]
    closes = [int(v.timestamp()) for v in thirty.date]
    ctx = {"frequency":"30m", "cutoff":closes[-1], "expected_closes":closes, "trading_days":["2026-12-03"]}
    return code, five, thirty, ctx


def test_derived_hint_is_bound_to_the_independent_native_read(monkeypatch):
    code, five, thirty, ctx = sample_windows()
    key = tail_preparation._thirty_minute_hint(five, code, ctx)
    assert key == closing_bar.prepared_content_key(thirty, code, "30m", ctx["cutoff"])
    ctx["_screening_tail_prepared"] = {"schema":closing_bar.SCHEMA, "contract":closing_bar._contract(),
        "code":code, "frequency":"30m", "cutoff":ctx["cutoff"], "checked_at":ctx["cutoff"], "input_key":key}
    monkeypatch.setattr(closing_bar, "frame_quality", lambda frame, setting: {"errors":[]})
    monkeypatch.setattr(closing_bar.time, "time", lambda: ctx["cutoff"] + 60)
    calls = []

    class Exchange:
        def download_completed_window(self, *args):
            calls.append(args)
            return False

    def check(frame):
        return closing_bar.verify_completed_input(Exchange(), frame, code, "30m", ctx, start=None, end=None)

    accepted, refreshed = check(thirty)
    assert accepted is thirty and not refreshed and not calls
    corrected = thirty.copy()
    corrected.loc[0, "volume"] += 1
    _, refreshed = check(corrected)
    assert refreshed and len(calls) == 1
    corrected = thirty.copy()
    corrected.attrs["price_basis_revision"] = "revised"
    _, refreshed = check(corrected)
    assert refreshed and len(calls) == 2


@pytest.mark.parametrize("case", ["gap", "zero", "other_day", "basis", "provider"])
def test_uncertain_five_minute_source_leaves_native_read_in_place(case):
    code, five, _, ctx = sample_windows()
    if case == "gap":
        five = five.drop(index=2)
    elif case == "zero":
        five.loc[3, "volume"] = 0.0
    elif case == "other_day":
        ctx["cutoff"] -= 86400
    elif case == "basis":
        five.attrs.pop("price_basis_revision")
    else:
        five.attrs["source_time_contract"] = {"provider":"other"}
    assert tail_preparation._thirty_minute_hint(five, code, ctx) is None



@pytest.mark.parametrize("old_day", [False, True])
def test_a_single_day_refresh_reads_only_missing_same_day_periods(tmp_path, monkeypatch, old_day):
    code, _, _, context = sample_windows()
    end = context["cutoff"]
    targets = {"5m":{"cutoff":end}, "30m":{"cutoff":end - 86400 if old_day else end}}
    cached = {"code":code,"frequency":"30m"} if not old_day else None
    monkeypatch.setattr(tail_preparation, "saved_preparation",
                        lambda root, name, period, cutoff: cached if period=="30m" else None)
    monkeypatch.setattr(tail_preparation, "preparation_needed", lambda *args: True)
    recorded = []

    class Capture:
        def start(self, batches):
            recorded.extend(batches)
            raise RuntimeError("captured native request")

    with pytest.raises(RuntimeError, match="captured native request"):
        list(tail_preparation.prepare_inputs([{"market":"a","code":code}], {"frequencies":["5m","30m"]},
             targets, tmp_path / "cache", tmp_path / "run", worker=Capture()))
    assert recorded == [([code], "5m", end, {code:{"5m":targets["5m"]}})]
