"""离线验证美股盘中选股的已收盘窗口和跨请求 Parquet 缓存。"""

import pandas as pd
import pytest

from chanlun.exchange import screening_history_cache as history
from chanlun.persistence import file_db


@pytest.fixture
def series(tmp_path, monkeypatch):
    monkeypatch.setattr(file_db, "get_data_path", lambda: tmp_path)
    store = file_db.FileCacheDB()
    times = pd.date_range("2025-05-06 09:30", periods=100, freq="min", tz="America/New_York")
    frame = pd.DataFrame(dict(date=times, open=10, high=13, low=9, close=11, volume=range(len(times))))
    frame.attrs.update(price_basis_provider="longbridge", price_basis_adjustment="forward")
    calls = []

    def fetch(overlap):
        calls.append(overlap)
        return frame if overlap is None else frame[frame.date >= overlap]

    def read(stop=80, start=0, delay=0, **options):
        return history.load_screening_history(
            code="TEST.US", frequency="1m", start=times[start], end=times[stop],
            observed=times[stop] + pd.Timedelta(seconds=delay), loader=fetch, storage=store, **options,
        )

    return read, calls, frame, store


def test_shared_window_then_append_and_correct_an_older_bar(series):
    read, calls, source, _ = series
    first = read()
    assert len(first) == 80 and first.date.iloc[-1] == source.date.iloc[79]
    assert str(first.date.dt.tz) == "Asia/Shanghai" and str(source.date.dt.tz) == "America/New_York"
    first.iloc[-1, first.columns.get_loc("volume")] = 999
    assert read(start=78).volume.tolist() == [78, 79] and calls == [None]
    updated = read(81)
    assert updated.attrs[history.META]["mode"] == "tail" and len(updated) == 81
    assert calls[-1] == source.date.iloc[16]
    source.loc[60, "volume"] = 999
    revised = read(82)
    assert calls[-2:] == [source.date.iloc[17], None] and revised.volume.iloc[60] == 999
    assert revised.attrs[history.META]["mode"] == "full"
    assert history.META not in source.attrs
    assert len(read(80)) == 80
    calls.clear()
    pd.testing.assert_frame_equal(read(82), revised)
    assert not calls


def test_incomplete_download_does_not_publish_or_reuse_the_wrong_cutoff(series):
    read, calls, source, _ = series
    read()
    source.attrs["fetch_incomplete"] = True
    with pytest.raises(history.SourcePreparationPending):
        read(81)
    del source.attrs["fetch_incomplete"]
    calls.clear()
    assert len(read()) == 80 and not calls
    read(force=True)
    read(delay=history.FULL_RECHECK_SECONDS)
    assert calls == [None, None]


@pytest.mark.parametrize("damage", ["time", "volume", "cutoff"])
def test_damaged_disk_history_requires_fresh_data(series, damage):
    read, calls, _, store = series
    expected = read()
    path, = store.klines_path.rglob("*.parquet")
    cached = pd.read_parquet(path)
    if damage == "time":
        del cached.attrs[history.META]["checked_at"]
    elif damage == "volume":
        cached.loc[0, "volume"] += 1
    else:
        cached.attrs[history.META]["through"] += 60
    cached.to_parquet(path, index=False)
    for _ in range(2):
        pd.testing.assert_frame_equal(read(), expected)
    assert calls == [None, None]
