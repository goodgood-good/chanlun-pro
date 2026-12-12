"""监听的可用周期和收盘时钟不得因缓存、其他标的或未发布日历而改变。"""

from datetime import date, datetime
import json
import os

import pandas as pd
import pytest

from chanlun.exchange.trading_session import (
    DEFAULT_OFFICIAL_TRADING_CALENDAR_PATH,
    official_trading_session_evidence,
)
from chanlun.screening.markets import (
    CN, expected_closes_between, frame_quality, market_context, trading_context, validate_frame, validation_scope,
)
from cl_app.services.monitor_exclusions import ENVIRONMENT_KEY
from cl_app.services.monitor_scope import MonitorPeriods


def test_monitor_periods_keep_bindings_exclusions_and_live_contract_blocks(monkeypatch):
    monkeypatch.setenv(ENVIRONMENT_KEY, "us:EXCLUDED")
    state = {
        "seed": {"settings": {"frequencies": ["30m"]}},
        "holding_risk_plans": {
            "one": dict(code="SH.600000", active=True, frequency="5m"),
            "two": dict(code="SH.600001", active=False, frequency="5m"),
            "three": dict(market="us", code="EXCLUDED", active=True, frequency="5m"),
        },
    }
    periods = MonitorPeriods(state)
    assert periods.enabled("a:SH.600000") == {"5m", "30m"}
    assert periods.enabled("a:SH.600001") == {"30m"}
    assert not periods.enabled("us:EXCLUDED")
    state["suspended_periods"] = {"a:SH.600000": {"30m": {}}}
    state["contract_blocks"] = {"a:SH.600000:5m": {"revision": "same"}}
    assert not periods.available("a:SH.600000", "same")
    assert periods.available("a:SH.600000", "changed") == {"5m"}


def test_calendar_cache_is_private_and_content_checked(tmp_path):
    source = DEFAULT_OFFICIAL_TRADING_CALENDAR_PATH
    path = tmp_path / source.name
    path.write_bytes(source.read_bytes())
    path.with_suffix(".source.json").write_bytes(source.with_suffix(".source.json").read_bytes())
    args = dict(session=date(2026, 12, 11), observed_at=datetime(2026, 12, 11, 16, tzinfo=CN), calendar_path=path)
    original = official_trading_session_evidence(**args)
    original["calendar_document"]["trading_days"].clear()
    original["source_document"]["closure_ranges"].clear()
    again = official_trading_session_evidence(**args)
    assert again["calendar_document"]["trading_days"] and again["source_document"]["closure_ranges"]
    assert again["content_sha256"] == original["content_sha256"]
    modified = path.stat().st_mtime_ns
    text = path.read_text(encoding="utf-8")
    fingerprint = json.loads(text)["calendar_fingerprint"]
    path.write_bytes(text.replace(fingerprint, "0" * len(fingerprint)).encode())
    os.utime(path, ns=(modified, modified))
    with pytest.raises(ValueError, match="calendar hash"):
        official_trading_session_evidence(**args)


def test_lunch_and_midnight_use_the_same_close_grid_as_history():
    observed = datetime(2026, 12, 11, 13, 4, 59, tzinfo=CN)
    context = trading_context(observed, "5m")
    assert datetime.fromtimestamp(context["cutoff"], CN) == observed.replace(hour=11, minute=30, second=0)
    first = context["expected_closes"][-10]
    assert sorted(expected_closes_between(context, first)) == context["expected_closes"][-10:]
    context["expected_closes"].clear()
    assert trading_context(observed, "5m")["expected_closes"]
    midnight = observed.replace(hour=8, minute=0, second=0)
    assert market_context("currency", "FIXTURE", midnight, "5m")["cutoff"] == int(midnight.timestamp())


def test_cached_frame_validation_rechecks_changes_and_hashes_only_once(monkeypatch):
    from tests.test_structure_pipeline import sample_frame

    frame = sample_frame().iloc[:300].copy()
    context = market_context("currency", "FIXTURE", frame.date.iloc[-1].to_pydatetime(), "5m")
    digest = pd.util.hash_pandas_object
    calls = []
    monkeypatch.setattr(pd.util, "hash_pandas_object", lambda *a, **kw: calls.append(1) or digest(*a, **kw))
    with validation_scope():
        result = frame_quality(frame, context)
        assert result["errors"] == [] and len(calls) == 1
        result["errors"].append("modified")
        assert not validate_frame(frame, context) and not frame_quality(frame, context)["errors"]
        frame.loc[17, "volume"] = -1
        assert frame_quality(frame, context)["errors"] == ["INVALID_BARS"]
        frame.loc[17, "volume"] = 3
        frame.attrs["_screening_closing_refresh_error"] = True
        assert validate_frame(frame, context) == ["CLOSING_BAR_UNVERIFIED"]
        del frame.attrs["_screening_closing_refresh_error"]
        missing = frame_quality(frame.drop(17), context)
        assert missing["missing_bars"] == 1 and missing["first_missing_at"] == int(frame.date.iloc[17].timestamp())
        context["cutoff"] += 300
        assert "STALE_DATA" in validate_frame(frame, context)


@pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
def test_quality_keeps_subminute_precision_and_exact_price_bounds(unit):
    from tests.test_structure_pipeline import sample_frame

    frame = sample_frame().iloc[:250].copy()
    context = market_context("currency", "FIXTURE", frame.date.iloc[-1].to_pydatetime(), "5m")
    frame["date"] = frame.date.dt.as_unit(unit)
    assert not validate_frame(frame, context)
    frame.loc[5, "date"] += pd.Timedelta(1, unit=unit)
    assert validate_frame(frame, context) == ["INVALID_SESSION"]
    frame.loc[5, "date"] -= pd.Timedelta(1, unit=unit)
    for field in ("open", "high", "low", "close"):
        frame[field] = 2**55
    frame.loc[5, "close"] += 1
    assert validate_frame(frame, context) == ["INVALID_BARS"]


def test_session_bounds_preserve_shared_midnight_and_non_aligned_start():
    periods = [(0, 600), (600, 1200), (1900, 3100)]
    context = {"session_periods": periods, "frequency": "5m"}
    assert expected_closes_between(context, 600) == {600, 900, 1200, 2200, 2500, 2800, 3100}
    assert expected_closes_between(context, 601) == {900, 1200, 2200, 2500, 2800, 3100}
    assert not expected_closes_between(context, 3101)
    with pytest.raises(ValueError, match="calendar"):
        expected_closes_between(context, -1)
