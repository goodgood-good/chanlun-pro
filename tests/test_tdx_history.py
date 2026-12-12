"""模拟行情服务，验证各市场的目录、分页、缓存和时间标签。"""

from contextlib import nullcontext
from types import SimpleNamespace

import pandas as pd
import pytest
from pytdx.errors import TdxConnectionError

from chanlun.exchange import exchange_tdx, tdx_extended
from chanlun.exchange.exchange_tdx_futures import ExchangeTDXFutures
from chanlun.exchange.exchange_tdx_fx import ExchangeTDXFX
from chanlun.exchange.exchange_tdx_hk import ExchangeTDXHK
from chanlun.exchange.exchange_tdx_ny_futures import ExchangeTDXNYFutures
from chanlun.exchange.tdx_history import load_tdx_history
from chanlun.persistence import file_db


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(file_db, "get_data_path", lambda: tmp_path)
    return file_db.FileCacheDB()


def page(*times):
    return pd.DataFrame(dict(datetime=list(times), open=10, high=13, low=9, close=11,
                             trade=3, amount=4, vol=5))


def test_empty_page_never_publishes_shortened_history(cache):
    key = ("a", "SH.600000", "5m")
    initial = page("2024-05-08 10:00", "2024-05-08 10:05", "2024-05-08 10:10")
    load_tdx_history(cache, *key, 1, lambda *_: initial.copy())
    for _ in range(3):
        result = load_tdx_history(cache, *key, 8, lambda *_: pd.DataFrame())
        assert len(result) == 2
        assert len(cache.load_klines_parquet(*key)) == 3


def test_invalid_page_keeps_previous_file_and_accepts_mixed_date_formats(cache):
    key = ("futures", "QS.RBL8", "5m")
    fresh = page("2024-05-08", "2024-05-08 10:05", "2024-05-08 10:10:00")
    loaded = load_tdx_history(cache, *key, 1, lambda *_: fresh.copy())
    assert len(loaded) == 3
    for invalid in (fresh.drop(columns="trade"), fresh.assign(datetime=None)):
        with pytest.raises(ValueError, match="通达信行情页"):
            load_tdx_history(cache, *key, 1, lambda *_: invalid)
        pd.testing.assert_frame_equal(cache.load_klines_parquet(*key), loaded)


def test_fx_ten_minute_output_keeps_five_minute_source_in_cache(monkeypatch, cache):
    cls = ExchangeTDXFX.__wrapped__
    bars = page("2024-05-08 10:05", "2024-05-08 10:10", "2024-05-08 10:15", "2024-05-08 10:20")
    calls = []

    def fetch(*args):
        calls.append(args)
        return bars.copy()

    client = SimpleNamespace(
        connect=lambda *a, **kw: nullcontext(),
        get_markets=lambda: [dict(market=32, category=4, name="外汇", short_name="FX")],
        get_instrument_bars=fetch, to_df=lambda data: data,
    )
    monkeypatch.setattr(tdx_extended, "db", SimpleNamespace(cache_get=lambda _: dict(ip="localhost", port=1)))
    monkeypatch.setattr(cls, "_client", staticmethod(lambda **kw: client))
    exchange = cls()
    for _ in range(2):
        result = exchange.klines("FX.USDEUR", "10m", args={"pages": 1})
        assert result.date.dt.strftime("%H:%M").tolist() == ["10:00", "10:10"]
        assert result.volume.tolist() == [6.0, 6.0]
    assert calls == [(0, 32, "USDEUR", 0, 700)] * 2
    assert len(cache.load_klines_parquet("fx", "FX.USDEUR", "10m")) == 4


def test_incremental_pages_overlap_or_discard_disconnected_cache(cache):
    key = ("a", "SH.600000", "5m")
    old = page("2024-05-08 11:25", "2024-05-08 11:30", "2024-05-08 13:05")
    load_tdx_history(cache, *key, 1, lambda *_: old.copy())
    calls = []

    def read(offset, size):
        calls.append((offset, size))
        if not offset:
            return page("2024-05-08 13:10", "2024-05-08 13:05")
        return page("2024-05-08 13:00").assign(close=12)

    merged = load_tdx_history(cache, *key, 8, read)
    assert calls == [(0, 700), (700, 700)]
    assert merged.date.dt.strftime("%H:%M").tolist() == ["11:25", "11:30", "13:05", "13:10"]
    assert merged.close.tolist() == [11, 12, 11, 11]
    latest = load_tdx_history(cache, *key, 1, lambda *_: page("2024-06-10 10:00"))
    assert latest.date.tolist() == [pd.Timestamp("2024-06-10 10:00")]
    assert len(cache.load_klines_parquet(*key)) == 1


@pytest.mark.parametrize(("factory", "prefix", "market", "stamp", "expected", "volume"), [
    (ExchangeTDXFutures, "QS", 30, "2024-07-02 21:00", "2024-07-01 21:00", 3),
    (ExchangeTDXFutures, "PR", 23, "2024-07-02 17:00", "2024-07-01 17:00", 3),
    (ExchangeTDXNYFutures, "CO", 16, "2024-07-02 05:55", "2024-07-03 05:55", 3),
    (ExchangeTDXHK, "KH", 31, "2024-07-02 10:05", "2024-07-02 10:05", 4),
    (ExchangeTDXFX, "FX", 32, "2024-07-02 10:05", "2024-07-02 10:05", 3),
])
def test_extended_markets_keep_their_own_catalog_and_clock(
    monkeypatch, cache, factory, prefix, market, stamp, expected, volume,
):
    cls = factory.__wrapped__
    code = f"{prefix}.ABC"
    row = dict(market=market, category=cls._CATEGORY, name="example", short_name=prefix, code="ABC")
    client = SimpleNamespace(
        connect=lambda *a, **kw: nullcontext(),
        get_markets=lambda: [row],
        get_instrument_info=lambda *_: [row, {**row, "market": 999}],
        get_instrument_bars=lambda *a: page(stamp),
        to_df=lambda frame: frame,
    )
    monkeypatch.setattr(tdx_extended, "db", SimpleNamespace(cache_get=lambda _: dict(ip="localhost", port=1)))
    monkeypatch.setattr(cls, "_client", staticmethod(lambda **kw: client))
    ex = cls()
    if factory is ExchangeTDXNYFutures:
        monkeypatch.setattr(ex, "all_ticks", lambda: {code: object()})
    if factory is ExchangeTDXHK:
        monkeypatch.setattr(ex, "klines_qfq", lambda code, frame: frame.assign(close=12))
    assert ex.all_stocks() == [{"code": code, "name": "example"}]
    assert ex.stock_info(code) == ex.all_stocks()[0]
    args = {"pages": "1"}
    result = ex.klines(code, "5m", end_date="2024-07-03", args=args)
    assert args["pages"] == "1"
    assert result.volume.tolist() == [volume]
    assert result.date.tolist() == [pd.Timestamp(expected, tz="Asia/Shanghai")]
    saved = cache.load_klines_parquet(cls._MARKET.value, code, "5m")
    assert saved.date.dt.tz is None and saved.close.tolist() == [11]
    assert result.close.tolist() == ([12] if factory is ExchangeTDXHK else [11])


def test_mainland_catalog_bounds_retries_and_keeps_quote_market(monkeypatch):
    ex = object.__new__(exchange_tdx.ExchangeTDX.__wrapped__)
    ex.g_all_stocks = []
    ex.connect_info = dict(ip="localhost", port=1)
    attempts = []

    def failed():
        attempts.append(1)
        raise TdxConnectionError("offline")

    monkeypatch.setattr(ex, "reset_tdx_ip", lambda: None)
    monkeypatch.setattr(ex, "_load_stocks", failed)
    with pytest.raises(TdxConnectionError):
        ex.all_stocks()
    assert len(attempts) == 2
    ex.to_tdx_code = lambda code: (int(code.startswith("SH")), code[-6:],
                                  "etf_cn" if code.startswith("SZ") else "stock_cn")
    quote = dict(code="123456", price=110, bid1=109, ask1=111, high=112, low=90,
                 open=101, last_close=100, vol=50)
    client = SimpleNamespace(connect=lambda *_: nullcontext(), get_security_quotes=lambda keys: [
        dict(quote, market=market) for market, _ in keys
    ])
    monkeypatch.setattr(exchange_tdx, "TdxHq_API", lambda **_: client)
    ticks = ex.ticks(["SZ.123456", "SH.123456"])
    assert ticks["SZ.123456"].last == 11 and ticks["SZ.123456"].reference_price == 10
    assert ticks["SH.123456"].last == 110 and ticks["SH.123456"].reference_price == 100
