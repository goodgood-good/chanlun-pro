"""针对共享市场数据适配器进行的离线回归分析。"""

from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from chanlun.exchange import exchange_tdx_futures, exchange_tdx_ny_futures
from chanlun.exchange.exchange import convert_currency_kline_frequency
from chanlun.exchange.exchange_binance import ExchangeBinance
from chanlun.exchange.exchange_binance_spot import ExchangeBinanceSpot
from chanlun.exchange.errors import USmartAPIError
from chanlun.exchange.trading_session import a_share_quote_session_open, futures_quote_session_open
from chanlun.exchange.us_dual_history import DualUSHistory, US_30M_HISTORY_UNAVAILABLE
from cl_app.services.us_source_rejection_diagnostics import install_source_rejection_diagnostics


@pytest.fixture
def worker_diagnostics():
    original = DualUSHistory._read
    try:
        assert install_source_rejection_diagnostics()
        yield
    finally:
        DualUSHistory._read = original


@pytest.mark.parametrize(
    ("earlier_daily_history", "longbridge_available", "expected_provider"),
    [(True, True, "longbridge"), (True, False, None), (False, True, "usmart")],
)
def test_us_30m_default_history_uses_completed_window_and_verifies_short_results(
    tmp_path, earlier_daily_history, longbridge_available, expected_provider, worker_diagnostics,
):
    ny = "America/New_York"
    code = "QQQ.US"
    close = pd.Timestamp("2025-11-25 11:00", tz=ny)
    first_close = pd.Timestamp("2023-11-27 10:00", tz=ny)
    native_first = pd.Timestamp("2025-08-18 10:00", tz=ny)
    calls = []

    def priced_frame(provider, dates):
        frame = pd.DataFrame({
            "date": dates, "frequency": "30m", "code": code,
            "open": 100, "high": 101, "low": 99, "close": 100, "volume": 10,
        })
        frame.attrs["price_basis_provider"] = provider
        return frame

    def native_klines(code, frequency, start_date, end_date, args=None):
        calls.append(("usmart", frequency, pd.Timestamp(start_date), pd.Timestamp(end_date)))
        if frequency == "d":
            dates = [first_close] if earlier_daily_history else []
            return pd.DataFrame({"date": dates})
        return priced_frame("usmart", [native_first, close])

    def longbridge_klines(code, frequency, start_date, end_date, args):
        calls.append(("longbridge", frequency, pd.Timestamp(start_date), pd.Timestamp(end_date)))
        assert args["allow_long_history"] and args["_screening_completed"]
        if longbridge_available:
            return priced_frame("longbridge", [first_close - pd.Timedelta(minutes=30), close - pd.Timedelta(minutes=30)])
        return pd.DataFrame()

    router = DualUSHistory(
        SimpleNamespace(klines=native_klines, kline_time_label="end"),
        lambda: SimpleNamespace(klines=longbridge_klines, kline_time_label="start"),
        primary="usmart", root=tmp_path,
    )
    if expected_provider is None:
        with pytest.raises(USmartAPIError) as failure:
            router.klines(code, "30m", end_date="2025-11-26 00:17:00")
        assert failure.value.code == US_30M_HISTORY_UNAVAILABLE
    else:
        result = router.klines(code, "30m", end_date="2025-11-26 00:17:00")
        assert result.attrs["price_basis_provider"] == expected_provider
        assert list(result.date) == [first_close if expected_provider == "longbridge" else native_first, close]

    start = close - pd.Timedelta(days=730)
    assert calls[0] == ("usmart", "30m", start, close)
    assert calls[1][:2] == ("usmart", "d")
    if earlier_daily_history:
        assert calls[2] == ("longbridge", "30m", start - pd.Timedelta(minutes=30), close)
    else:
        assert len(calls) == 2


def test_worker_reads_completed_us_monitor_bar(tmp_path, worker_diagnostics):
    code = "QQQ.US"
    close = pd.Timestamp("2025-11-25 11:05", tz="America/New_York")

    def klines(code, frequency, **kwargs):
        assert kwargs["args"]["_screening_completed"]
        frame = pd.DataFrame([dict(code=code, frequency=frequency, date=close,
                                   open=100, high=101, low=99, close=100, volume=10)])
        frame.attrs["price_basis_provider"] = "usmart"
        return frame

    source = SimpleNamespace(klines=klines, kline_time_label="end")
    router = DualUSHistory(source, lambda: None, primary="usmart", root=tmp_path)
    result = router.klines(code, "5m", end_date=close, args={"_screening_completed": True})
    assert list(result.date) == [close]
    assert result.attrs["_screening_us_route"]["provider"] == "usmart"


@pytest.mark.parametrize(
    ("stamp", "stocks", "futures"),
    [
        ("2024-01-05 09:29:59", False, True),
        ("2024-01-05 09:30:00", True, True),
        ("2024-01-05 11:30:00", False, False),
        ("2024-01-05 13:00:00", True, False),
        ("2024-01-05 13:30:00", True, True),
        ("2024-01-05 15:00:00", False, False),
        ("2024-01-05 21:00:00", False, True),
        ("2024-01-06 02:30:59", False, True),
        ("2024-01-06 02:31:00", False, False),
        ("2024-01-06 10:00:00", False, True),
    ],
)
def test_provider_session_boundaries(stamp, stocks, futures):
    now = datetime.fromisoformat(stamp)
    assert a_share_quote_session_open(now) is stocks
    assert futures_quote_session_open(now) is futures


def binance(adapter, fetch):
    exchange = object.__new__(adapter.__wrapped__)
    exchange.exchange = SimpleNamespace(fetch_ohlcv=fetch)
    exchange.tz = "UTC"
    return exchange


def bar(stamp):
    return [stamp, 10.0, 12.0, 9.0, 11.0, 2.0]


@pytest.mark.parametrize("adapter", [ExchangeBinance, ExchangeBinanceSpot])
def test_incremental_pages_keep_each_open_once(adapter):
    since = "2024-01-01 09:00:00"
    start = int(datetime.fromisoformat(since).timestamp()) * 1000
    rows = [bar(start + minute * 60_000) for minute in range(1001)]
    cursors = []

    def fetch(*, symbol, timeframe, limit, params):
        assert (symbol, timeframe, limit) == ("BTC/USDT", "1m", 1000)
        cursors.append(params["startTime"])
        return [row for row in rows if row[0] >= cursors[-1]][:limit]

    frame = binance(adapter, fetch).increment_klines_by_online("BTC/USDT", "1m", since)
    assert cursors == [start, rows[999][0] + 1]
    assert len(frame) == len(rows)
    assert frame.date.is_unique and frame.date.is_monotonic_increasing


@pytest.mark.parametrize(
    ("since", "error"), [(None, "earlier page"), ("2024-01-01 00:00:00", "later page")]
)
def test_a_full_repeated_page_cannot_loop_forever(since, error):
    start = int(datetime(2024, 1, 1).timestamp()) * 1000
    same_page = [bar(start + n * 60_000) for n in range(1000)]
    pages = iter([same_page, same_page])
    exchange = binance(ExchangeBinanceSpot, lambda **params: next(pages))
    with pytest.raises(ValueError, match=error):
        exchange.increment_klines_by_online("BTC/USDT", "1m", since)


def test_spot_and_futures_preserve_independent_price_bases():
    def fetch(**params):
        return [bar(1_700_000_000_000)]

    spot, futures = [
        binance(adapter, fetch).klines("BTC/USDT", "1m", args={"use_online": True})
        for adapter in (ExchangeBinanceSpot, ExchangeBinance)
    ]
    assert spot.equals(futures)
    assert spot.attrs["bar_time_label"] == futures.attrs["bar_time_label"] == "start"
    assert spot.attrs["price_basis_revision"] != futures.attrs["price_basis_revision"]


@pytest.mark.parametrize(
    ("frequency", "base", "step", "count"),
    [
        ("2m", "1m", 60_000, 2),
        ("10m", "5m", 300_000, 2),
        ("3h", "1h", 3_600_000, 3),
    ],
)
def test_synthetic_binance_bars_use_the_opening_and_sum_volume(
    frequency, base, step, count
):
    start = 1_704_067_200_000  # 对应 UTC 时间 2024-01-01 00:00。

    def fetch(*, timeframe, **_):
        assert timeframe == base
        return [bar(start + i * step) for i in range(count + 1)]

    result = binance(ExchangeBinanceSpot, fetch).online_klines("BTC/USDT", frequency)
    assert result.volume.tolist() == [2.0 * count, 2.0]
    assert result.date.tolist() == list(
        pd.to_datetime([start, start + step * count], unit="ms", utc=True)
    )


@pytest.mark.parametrize("zone", ["UTC", "Asia/Shanghai", "America/New_York", None])
def test_daily_crypto_boundary_is_the_same_in_every_source_timezone(zone):
    dates = pd.to_datetime(["2024-01-01 23:59Z", "2024-01-02 00:00Z"])
    dates = (
        dates.tz_convert(zone)
        if zone
        else dates.tz_convert("Asia/Shanghai").tz_localize(None)
    )
    frame = pd.DataFrame(
        dict(
            date=dates,
            code="BTC/USDT",
            open=10.0,
            close=11.0,
            high=12.0,
            low=9.0,
            volume=[0.0, 2.0],
        )
    )
    daily = convert_currency_kline_frequency(frame, "d")
    assert daily.date.tolist() == list(
        pd.date_range("2024-01-01 08:00", periods=2, tz="Asia/Shanghai")
    )
    assert daily.volume.tolist() == [0.0, 2.0]


@pytest.mark.parametrize(
    ("module", "adapter", "keep_zero_volume"),
    [
        (exchange_tdx_futures, exchange_tdx_futures.ExchangeTDXFutures, True),
        (exchange_tdx_ny_futures, exchange_tdx_ny_futures.ExchangeTDXNYFutures, False),
    ],
)
def test_futures_catalog_keeps_market_specific_volume_filter(
    monkeypatch, module, adapter, keep_zero_volume
):
    row = dict(
        code="ABC",
        MaiChu=110.0,
        MaiRuJia=109.0,
        MaiChuJia=111.0,
        ZuiDi=98.0,
        ZuiGao=112.0,
        ZongLiang=0.0,
        JinKai=100.0,
        ZuoJie=100.0,
    )
    client = SimpleNamespace(
        connect=lambda *_: nullcontext(),
        get_instrument_quote_list=lambda *_, **__: [
            row,
            {**row, "code": "DEF", "ZongLiang": 1.0},
        ],
    )
    monkeypatch.setattr(module, "TdxExHq_API", lambda **_: client)
    exchange = object.__new__(adapter.__wrapped__)
    exchange.connect_info = {"ip": "127.0.0.1", "port": 1}
    exchange.market_maps = {"F": {"market": 1, "category": 3}}
    ticks = exchange.all_ticks()
    assert ("F.ABC" in ticks) == keep_zero_volume
    assert ticks["F.DEF"].reference_price == 100.0
    assert ticks["F.DEF"].rate == 10.0
