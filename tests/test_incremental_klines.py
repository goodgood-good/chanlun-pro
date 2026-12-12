"""逐根回放、盘中改写与完整快照应给出相同的指标和结构。"""

from datetime import timedelta

import pandas as pd
import pytest

from chanlun.core.cl import CL
from chanlun.core.cl_kline_process import CL_Kline_Process
from chanlun.core.macd import MACD
from chanlun.core.types import Kline
from tests.test_structure_pipeline import sample_frame, snapshot


def test_macd_first_bar_replacement_and_flat_tail_match_full_calculation():
    macd = MACD()
    bars = []
    for i, price in enumerate([10, 12, 9, 9, 9, 13]):
        bar = Kline(i, None, price, price, price, price, 1)
        if i == 1:
            bars[-1] = bar
        else:
            bars.append(bar)
        macd.process_macd(bars)
        fresh = MACD()
        fresh.process_macd(bars)
        for key, expected in fresh.get_results()["macd"].items():
            assert macd.get_results()["macd"][key] == pytest.approx(expected)


def test_single_bar_updates_validate_input_and_replay_closed_corrections():
    frame = sample_frame().iloc[:240].copy()
    reference, _ = snapshot(frame)
    cd = CL("FIXTURE", "5m", reference.cd.get_config(), market="currency")
    rows = list(frame.itertuples(index=False, name=None))
    for row in rows:
        cd.process_kline_values(*row, bar_closed=True)
    assert cd.structure_analysis().request_sha256 == reference.cd.structure_analysis().request_sha256
    assert cd._strict_htf_macd_by_level == reference.cd._strict_htf_macd_by_level
    assert cd.get_idx()["macd"]["hist"] == pytest.approx(reference.cd.get_idx()["macd"]["hist"])

    stamp, o, h, low, close, v = rows[12]
    with pytest.raises(ValueError, match="timezone-aware"):
        cd.process_kline_values(stamp.tz_localize(None), o, h, low, close)
    with pytest.raises(ValueError, match="finite"):
        cd.process_kline_values(stamp + timedelta(days=1), o, h, low, float("inf"))
    cd.process_kline_values(stamp, o, h, low, h, v)
    frame.loc[12, "close"] = h
    revised, _ = snapshot(frame)
    assert cd.structure_analysis().request_sha256 == revised.cd.structure_analysis().request_sha256
    assert cd._stroke_closed_through == rows[-1][0]
    assert cd._strict_htf_macd_by_level == revised.cd._strict_htf_macd_by_level


def test_single_bar_tick_replaces_the_open_tail_and_sanitizes_volume():
    cd = CL("FIXTURE", "5m", market="currency")
    first = pd.Timestamp("2024-07-01 09:30", tz="Asia/Shanghai")
    cd.process_kline_values(first, 10, 10, 10, 10)
    cd.process_kline_values(first, 10, 11, 10, 11, float("nan"))
    assert cd._stroke_closed_through is None
    assert cd.get_idx()["macd"]["dif"] == [0.0]
    cd.process_kline_values(first + timedelta(minutes=5), 11, 11, 11, 11, "12")
    assert cd._stroke_closed_through == first
    assert [(k.index, k.c, k.a) for k in cd.get_src_klines()] == [(0, 11, 0), (1, 11, 12)]


def test_repainting_into_a_previous_inclusion_group_keeps_published_bars():
    def bar(index, high, low):
        return Kline(index, index, high, low, low, high, 1)

    processor = CL_Kline_Process()
    source = [bar(0, 10, 8), bar(1, 12, 9), bar(2, 12, 10), bar(3, 14, 11)]
    processor.process_cl_klines(source)
    published = list(processor.cl_klines)
    assert [k.n for k in published] == [1, 2, 1]
    source[3] = bar(3, 12, 10)
    source.extend(bar(i, 12, 10) for i in range(4, 300))
    processor.process_cl_klines(source)
    assert [[k.index for k in bar.klines] for bar in published] == [[0], [1, 2], [3]]
    assert published[-1].h == 14
    assert processor.cl_klines[-1].klines == source[1:]
    assert processor.cl_klines[-1].a == processor.cl_klines[-1].n == 299


@pytest.mark.parametrize("correct", [False, True])
def test_older_closed_update_never_confirms_a_newer_open_tail(correct):
    frame = sample_frame().iloc[:8].copy()
    frame.attrs["bar_time_label"] = "start"
    cd = CL("FIXTURE", "5m", market="currency")
    cd.process_klines(frame)
    correction = frame.iloc[3].copy()
    if correct:
        correction["close"] = correction["high"]
    cd.process_kline_values(*correction, bar_closed=True)
    assert cd._stroke_closed_through == frame.date.iloc[-2]
    assert frame.date.iloc[-1] not in cd._stroke_close_times
    assert cd.get_src_klines()[3].c == correction["close"]
    cd.process_kline_values(*frame.iloc[-1], bar_closed=True)
    assert cd._stroke_close_times[frame.date.iloc[-1]] == frame.date.iloc[-1] + timedelta(minutes=5)


def test_invalid_bar_label_does_not_partially_mutate_runtime():
    frame = sample_frame().iloc[:8].copy()
    cd = CL("FIXTURE", "5m", market="currency")
    cd.process_klines(frame.iloc[:-1])
    frame.attrs["bar_time_label"] = "unknown"
    with pytest.raises(ValueError, match="bar_time_label"):
        cd.process_klines(frame)
    assert len(cd.get_src_klines()) == len(cd.get_idx()["macd"]["dif"]) == 7
