"""图表切片、收盘边界与增量缓存的一致性。"""

from bisect import bisect_left, bisect_right
import gzip
import json
import time
from types import SimpleNamespace

import pandas as pd
import pytest
from cachetools import LRUCache
from flask import Flask

from chanlun.cl_utils.strict_chart_runtime import StrictChartRuntimeResult
from chanlun.core.structure_analysis import MarketClock
from chanlun.exchange.kline_completion import bar_epoch_seconds, drop_unclosed_last_bar
from chanlun.exchange.price_basis import PriceBasisMismatchError
from chanlun.exchange.qmt_time_contract import attach_qmt_source_time_metadata
from cl_app.services import chart_cache, chart_compute, kline_recompute, sse_refresh
from tests.test_structure_pipeline import sample_frame


def test_history_wire_formats_and_range_cache_use_the_same_chart(monkeypatch):
    from cl_app.blueprints import tv

    times = [1700000000 + 300 * i for i in range(2400)]
    data = {"t": times, **{field: list(range(len(times))) for field in "ohlcv"}}
    entry = chart_cache._build_chart_cache_entry(data, True)
    monkeypatch.setattr(chart_cache, "chart_data_cache", {"key": entry})
    monkeypatch.setattr(tv, "_build_cache_key", lambda *args: "key")
    monkeypatch.setattr(tv, "query_cl_chart_config", lambda *args: {})
    monkeypatch.setattr(tv, "market_frequencys", SimpleNamespace(cached_snapshot=lambda keys: {"currency": ["5m"]}))
    monkeypatch.setattr(tv, "_mark_user_request", lambda *args: None)
    monkeypatch.setattr(tv, "market_now_trading", lambda market: True)
    monkeypatch.setattr(tv, "_tv_history_gzip_cache", LRUCache(maxsize=1024 * 1024, getsizeof=len))
    monkeypatch.setattr(tv, "fetch_klines_and_compute_cl_data", lambda *a, **kw: pytest.fail("unexpected download"))
    app = Flask(__name__)
    app.config.update(TESTING=True, LOGIN_DISABLED=True)
    app.register_blueprint(tv.tv_bp)
    client = app.test_client()

    def request(encoding, **query):
        params = {"symbol": "currency:FIXTURE", "resolution": "5", "firstDataRequest": "true",
                  "to": times[-1] + 1, **query}
        return client.get("/tv/history", query_string=params, headers={"Accept-Encoding": encoding})

    expected = request("identity").get_json()
    assert expected["t"] == times and expected["c"] == data["c"]
    codecs = {"gzip": gzip.decompress}
    if tv._brotli is not None:
        codecs["br"] = tv._brotli.decompress
    for name, decompress in codecs.items():
        for hit in ("miss", "hit"):
            response = request(name)
            assert response.headers["Content-Encoding"] == name and response.headers["X-Chart-Compression"] == hit
            assert json.loads(decompress(response.data)) == expected
    tiny = LRUCache(maxsize=10, getsizeof=len)
    monkeypatch.setattr(tv, "_tv_history_gzip_cache", tiny)
    assert json.loads(gzip.decompress(request("gzip").data)) == expected and not tiny
    monkeypatch.setattr(tv, "market_now_trading", lambda market: pytest.fail("range lookup queried the market"))
    window = request("identity", firstDataRequest="false", **{"from": times[125], "to": times[135]})
    assert window.get_json()["t"] == times[125:135]
    assert request("identity", firstDataRequest="false",
                   **{"from": times[0] - 60, "to": times[0]}).get_json() == {"s": "no_data"}


@pytest.mark.parametrize("frequency", ["5m", "D", "1W", "M", "3M", "12M"])
def test_slices_keep_original_times_at_calendar_boundaries(frequency):
    times = [int(t.timestamp()) for t in pd.date_range("2022-12-29 15:00", periods=805, tz="UTC")]
    coordinates = [chart_compute.chart_bar_time_coordinate(t, frequency) for t in times]
    first, end = coordinates[30], coordinates[375]
    chart = dict(t=times, c=times.copy(), higher_macd_raw_hist=times.copy(), bar_time_label="end")
    window = chart_compute.slice_chart_data_to_window(chart, first, end, frequency)
    assert window["t"] == window["c"] == window["higher_macd_raw_hist"] == times[
        bisect_left(coordinates, first):bisect_left(coordinates, end)
    ]
    assert chart_compute.trim_future_bars(chart, end, frequency)["t"] == times[:bisect_right(coordinates, end)]
    assert chart_compute.slice_chart_data_to_countback(chart, 31, frequency)["t"] == times[
        bisect_left(coordinates, coordinates[-31]):
    ]
    assert chart["t"] == times and window["bar_time_label"] == "end"


def test_close_time_includes_exact_boundary_and_rejects_invalid_cutoff():
    dates = pd.date_range("2024-01-02 09:30", periods=9, freq="5min", tz="Asia/Shanghai")
    frame = pd.DataFrame(dict(date=dates))
    frame.attrs["price_basis_revision"] = "fixture"
    for label, count in (("start", 2), ("end", 3)):
        closed = drop_unclosed_last_bar(frame, "5m", time_label=label, as_of=dates[2].tz_convert("UTC"))
        assert closed.date.tolist() == list(dates[:count])
        assert closed.attrs == frame.attrs
    with pytest.raises(ValueError, match="as_of"):
        drop_unclosed_last_bar(frame, "5m", as_of=pd.NaT)


def test_epoch_conversion_preserves_dst_folds_and_fractional_seconds():
    times = pd.to_datetime(["2024-11-03 05:30", "2024-11-03 06:30"], utc=True)
    assert bar_epoch_seconds(times.tz_convert("America/New_York")) == [int(t.timestamp()) for t in times]
    with pytest.raises(ValueError, match="distinct instants"):
        MarketClock.for_market("us", times)
    fractional = pd.to_datetime([-500, 1500], unit="ms", utc=True)
    assert bar_epoch_seconds(fractional) == [0, 1]


@pytest.mark.parametrize("market,first", [
    ("us", "2024-11-03 06:00"), ("us", "2024-03-10 05:30"),
    ("a", "1969-12-31 23:30"), ("hk", "2026-05-20 00:00"), ("currency", "2026-05-20 00:00"),
])
def test_market_clock_batch_preserves_the_scalar_instant_and_local_coordinate(market, first):
    times = pd.date_range(first, periods=180, freq="min", tz="UTC").tz_convert("Asia/Shanghai")
    clocks = [MarketClock.for_market(market, [times[0]]) for _ in range(2)]
    expected = [clocks[0].observe(t) for t in times]
    bars = [SimpleNamespace(date=t) for t in times]
    assert [key for _, key in clocks[1].observe_bars(bars)] == expected
    for key in expected:
        assert clocks[1].decode(key).isoformat() == clocks[0].decode(key).isoformat()
        assert clocks[1].epoch(key) == clocks[0].epoch(key)


def test_market_clock_batch_rejects_dst_collision_and_keeps_fractional_semantics():
    repeated = pd.date_range("2024-11-03 04:30", periods=180, freq="min", tz="UTC")
    with pytest.raises(ValueError, match="distinct instants"):
        list(MarketClock.for_market("us").observe_bars([SimpleNamespace(date=t) for t in repeated]))
    dates = pd.date_range("1969-12-31 23:58:00.500", periods=160, freq="s", tz="UTC")
    scalar = MarketClock.for_market("a")
    rows = [SimpleNamespace(date=t) for t in dates]
    assert [key for _, key in MarketClock.for_market("a").observe_bars(rows)] == [scalar.observe(t) for t in dates]
    rows[-1].date = dates[-1].tz_localize(None)
    with pytest.raises(ValueError, match="timezone-aware"):
        list(MarketClock.for_market("a").observe_bars(rows))


def test_volume_revision_refreshes_input_digest_and_preserves_published_snapshot(monkeypatch):
    frame = sample_frame().iloc[:240].copy()
    args = ("currency", "FIXTURE", "5m", {})
    cached = kline_recompute.recompute_chart_data_from_klines(*args, frame)
    stored = []
    monkeypatch.setattr(chart_cache, "_get_chart_cache_entry", lambda _: {"data": cached})
    monkeypatch.setattr(chart_cache, "_set_chart_cache_entry", lambda key, data, **kw: stored.append(data))
    monkeypatch.setattr(kline_recompute, "_cl_pool", kline_recompute.OrderedDict())
    frame.loc[frame.index[-1], "volume"] += 1
    updated = kline_recompute.prepend_klines_and_replace_cache(*args, frame.tail(1), "volume")
    fresh = kline_recompute.recompute_chart_data_from_klines(*args, frame)
    assert stored == [updated] and cached["v"][-1] == 500 and updated["v"][-1] == 501
    assert updated["strict_structure"] == fresh["strict_structure"]
    assert updated["strict_structure"]["source_input_sha256"] != cached["strict_structure"]["source_input_sha256"]


def test_chart_merge_keeps_only_events_attached_to_the_winning_bars(monkeypatch):
    monkeypatch.setattr(kline_recompute, "_cl_pool", kline_recompute.OrderedDict())
    frame = sample_frame().iloc[:120].copy()
    frame["date"] = pd.date_range("2026-06-12 09:20", periods=len(frame), freq="min", tz="Asia/Shanghai")
    frame.attrs["screening_market"] = "a"
    attach_qmt_source_time_metadata(frame, "1m")
    args = ("a", "SH.600000", "1m", {})
    render = kline_recompute.recompute_chart_data_from_klines
    published = render(*args, frame, cache_key="auction")
    first, second = frame.attrs["source_auxiliary_events"]
    cached = kline_recompute.extract_klines_df_from_chart_data(published)
    tail = frame.iloc[10:].copy()
    tail.attrs["source_auxiliary_events"] = []
    merged = kline_recompute.merge_klines_df(cached, tail)
    assert merged.attrs["source_time_contract"] == frame.attrs["source_time_contract"]
    assert merged.attrs["source_auxiliary_events"] == [first]
    updated = render(*args, merged, cache_key="auction")
    assert updated["strict_structure"]["source_auxiliary_events"] == [first]
    assert published["strict_structure"]["source_auxiliary_events"] == [first, second]
    assert updated["strict_structure"] == render(*args, merged)["strict_structure"]


def test_pending_preview_keeps_time_contract_and_same_macd_as_finished_chart():
    frame = sample_frame().iloc[:300].copy()
    frame["date"] = pd.date_range("2026-06-12 09:20", periods=len(frame), freq="min", tz="Asia/Shanghai")
    attach_qmt_source_time_metadata(frame, "1m")
    args = dict(market="a", code="SH.600000", display_frequency="1m", display_klines=frame, chart_config={})
    preview = chart_compute.serialize_chart_data_with_strict_runtime(
        **args, strict_runtime=StrictChartRuntimeResult.unavailable("pending", ""),
    )
    ready = chart_compute.serialize_chart_data_with_strict_runtime(**args)
    assert ready["strict_structure_mode"] == "replace"
    for key in ("t", "macd_dif", "macd_dea", "macd_hist", "macd_area"):
        assert preview[key] == ready[key]
    cached = kline_recompute.extract_klines_df_from_chart_data(preview)
    assert cached.attrs["source_auxiliary_events"] == frame.attrs["source_auxiliary_events"]
    tail = frame.tail(1).copy()
    tail.attrs.pop("source_time_contract")
    with pytest.raises(PriceBasisMismatchError, match="time contract"):
        kline_recompute.merge_klines_df(cached, tail)


def test_unchanged_bars_cannot_extend_an_earlier_source_deadline(monkeypatch):
    frame = sample_frame().iloc[:200].copy()
    args = ("currency", "FIXTURE", "5m", {})
    field = "_history_source_valid_until"
    frame.attrs[field] = 200
    cached = kline_recompute.recompute_chart_data_from_klines(*args, frame)
    monkeypatch.setattr(chart_cache, "_get_chart_cache_entry", lambda _: {"data": cached})
    saved = []
    monkeypatch.setattr(chart_cache, "_set_chart_cache_entry", lambda key, data, **kw: saved.append(data))
    tail = frame.tail(1).copy()
    tail.attrs[field] = 100
    updated = kline_recompute.prepend_klines_and_replace_cache(*args, tail, "deadline")
    assert updated[field] == 100 and saved == [updated] and cached[field] == 200


@pytest.fixture
def cache_key(monkeypatch):
    monkeypatch.setattr(chart_cache, "chart_data_cache", {})
    monkeypatch.setattr(chart_cache, "_persist_chart_cache_async", lambda *_: None)
    key = chart_cache._build_cache_key("a", "SH.600000", "5m", {})
    chart_cache.chart_data_cache[key] = chart_cache._build_chart_cache_entry(
        {"t": [1], "v": [1]}, True, time.time() - 7200,
    )
    try:
        yield key
    finally:
        chart_cache._negative_cache.pop(key, None)


@pytest.mark.parametrize("empty", [False, True])
def test_slow_push_fetch_never_overwrites_newer_manual_result(monkeypatch, cache_key, empty):
    latest = {"t": [2], "v": [9], "strict_structure_mode": "replace"}

    def fetch(*args):
        chart_cache._set_chart_cache_entry(cache_key, latest, True)
        return pd.DataFrame() if empty else pd.DataFrame({"close": [5]})

    monkeypatch.setattr(sse_refresh, "get_exchange", lambda _: SimpleNamespace(klines=fetch))
    monkeypatch.setattr(kline_recompute, "prepend_klines_and_replace_cache",
                        lambda *_: pytest.fail("迟到的请求试图覆盖更新的行情"))
    assert sse_refresh.recompute_chart_data("a", "SH.600000", "5m", {}, cache_key) is latest
    assert not chart_cache._is_negatively_cached(cache_key)


def test_unsuccessful_fetch_never_renews_snapshot_and_success_clears_backoff(monkeypatch, cache_key):
    future = pd.DataFrame({"date": [pd.Timestamp.now(tz="UTC") + pd.Timedelta(days=1)]})
    exchange = SimpleNamespace(klines=lambda *a, **kw: future)
    monkeypatch.setattr(chart_compute, "get_exchange", lambda _: exchange)
    assert not chart_compute.compute_and_cache_chart_data("a", "SH.600000", "5m", {})
    assert not chart_cache._cache_entry_recently_validated(chart_cache.chart_data_cache[cache_key])
    assert chart_cache._is_negatively_cached(cache_key)
    chart_cache._set_chart_cache_entry(cache_key, {"t": [2]}, True)
    assert not chart_cache._is_negatively_cached(cache_key)
