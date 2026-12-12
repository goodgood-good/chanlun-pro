"""用固定样本测量图表、选股、监听和临时数据库。每个场景预热一次后计时。"""

from __future__ import annotations

import argparse
import gc
import json
import logging
import os
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


def measure(run, count):
    run()
    gc.collect()
    samples = []
    for _ in range(count):
        start = perf_counter()
        run()
        samples.append(1000 * (perf_counter() - start))
    return {"samples": count, "median_ms": round(median(samples), 3)}


def transport_benchmarks(root, chart, frame):
    """在独立临时目录里测量 HTTP 编码、目录查询、已提交结果分页和进程间传输。"""
    from unittest.mock import patch

    from flask import Flask
    from chanlun.persistence.state_snapshot import decode_json, json_bytes
    from chanlun.screening.markets import frame_quality, market_context
    from chanlun.screening.worker_transport import discard_reply, read_reply, store_reply
    from cl_app.blueprints.tv import _history_json
    from cl_app.services import stock_list
    from cl_app.services.screening_progress import record_lines

    catalog = [dict(code=f"SH.{600000 + i}", name=f"样本{i:05}科技", type="stock_cn") for i in range(10000)]
    rows = stock_list._process_stock_list(catalog)
    context = market_context("currency", "FIXTURE", frame.date.iloc[-1].to_pydatetime(), "5m")
    if frame_quality(frame, context)["errors"]:
        raise ValueError("基准样本未通过行情质量校验")
    task = {"ticket": "a" * 32 + "_0", "run_dir": root}
    points = [dict(id=i, price=123.45, depth=i * 2) for i in range(25)]
    reply = {"rows": [dict(row, frequency="5m", points=points) for row in catalog[:1200]]}
    with (root / "results.jsonl").open("wb") as output:
        for row in catalog[:3200]:
            output.write(json_bytes(dict(row, rows=[], sample="x" * 2000)) + b"\n")

    def batches():
        cursor = {}
        for after in range(0, 3200, 16):
            chunk = [decode_json(line) for _, line in record_lines(root, after + 16, after, cursor=cursor)]
            assert len(chunk) == 16 and chunk[-1]["code"] == catalog[after + 15]["code"]

    def round_trip():
        ref = store_reply(task, reply, prefer_inline=True)
        decoded = read_reply(ref, task["ticket"], root)
        removed = discard_reply(ref, task["ticket"], root)
        assert removed and decoded == reply

    with Flask(__name__).app_context(), patch.object(stock_list, "stock_cache", {"a": rows}):
        return {
            "chart_http_encode_16000": measure(lambda: _history_json(chart), 9),
            "quality_3200": measure(lambda: frame_quality(frame, context), 9),
            "catalog_10000": measure(lambda: stock_list._process_stock_list(catalog), 7),
            "symbol_lookup_200": measure(lambda: [stock_list.get_cached_processed_stock("a", row["code"])
                                                  for row in catalog[::50]], 11),
            "committed_3200_batch_16": measure(batches, 5),
            "worker_reply_1200": measure(round_trip, 5),
        }


def benchmark(directory, *, core_only=False):
    # 在载入配置和构造服务实例前指定独立数据及日志目录。
    os.environ.update(CHANLUN_TESTING="1", CHANLUN_TEST_DATA_PATH=directory, CHANLUN_LOG_DIR=directory)
    import pandas as pd
    from chanlun import config

    config.DATA_PATH = directory
    config.DB_TYPE = "sqlite"
    config.DB_DATABASE = "benchmark"

    from chanlun.cl_utils.strict_chart_runtime import StrictChartRuntimeResult, build_strict_chart_cd
    from chanlun.cl_utils.tv_chart import cl_data_to_tv_chart
    from chanlun.core.cl import CL
    from chanlun.core.cl_kline_process import CL_Kline_Process
    from chanlun.core.types import Kline
    from chanlun.persistence.db import DB
    from chanlun.persistence.kline_precision_schema import KLINE_BINARY64_REVISION
    from chanlun.screening.runner import _snapshot_from_runtime
    from cl_app.services.chart_compute import slice_chart_data_to_countback
    from cl_app.services.monitor_view import paged_state
    from tests.test_structure_pipeline import sample_frame

    frames = [sample_frame(seed) for seed in range(5)]
    frame = frames[0]
    for index, part in enumerate(frames):
        part["date"] += pd.Timedelta(minutes=5 * len(frame) * index)
    large = pd.concat(frames, ignore_index=True)
    rows = list(frame.head(120).itertuples(index=False, name=None))
    flat = [Kline(i, i, 100, 100, 100, 100, 100) for i in range(len(large))]
    times = [946684800 + i * 86400 for i in range(len(large))]
    chart = dict(t=times, c=list(range(len(times))), v=[100] * len(times), macd_hist=list(range(len(times))))
    symbols = [dict(code=f"SH.{600000 + i}", market="a", name=str(i)) for i in range(2000)]
    keys = ["a:" + row["code"] for row in symbols]
    plans = {i: dict(row, frequency="5m", active=True, status="active") for i, row in enumerate(symbols[:300])}
    state = dict(enabled=True, seed=dict(symbols=symbols, codes=keys, settings={"frequencies": ["30m"]},
                                        run_id="seed"), signals={}, events=[], holding_risk_plans=plans,
                 holding_symbols=keys[:300])
    context = dict(market="currency", code="FIXTURE", frequency="5m")
    settings = build_strict_chart_cd(frame=frame, last_bar_closed=True, **context).cd.get_config()
    database = DB.__wrapped__()

    def compute(source):
        runtime = build_strict_chart_cd(frame=source, last_bar_closed=True, **context)
        return _snapshot_from_runtime(source, "FIXTURE", "5m", runtime, include_consolidation=True)

    def replay():
        cd = CL(config=settings, **context)
        for row in rows:
            cd.process_kline_values(*row, bar_closed=True)

    def preview():
        pending = StrictChartRuntimeResult.unavailable("pending", "")
        return cl_data_to_tv_chart(large, {}, strict_runtime=pending, **context)

    def write():
        database.klines_insert("currency", "BTC/USDT:USDT", "5m", frame,
                               precision_revision=KLINE_BINARY64_REVISION)

    try:
        timings = {
            "compute_3200": measure(lambda: compute(frame), 9),
            "compute_16000": measure(lambda: compute(large), 4),
            "replay_120": measure(replay, 4),
            "preview_16000": measure(preview, 9),
            "daily_window_350": measure(lambda: slice_chart_data_to_countback(chart, 350, "d"), 11),
            "monitor_2000": measure(lambda: paged_state(state, {}, "revision", True, stamp=1790000000), 7),
            "sqlite_3200": measure(write, 5),
            "flat_16000": measure(lambda: CL_Kline_Process().process_cl_klines(flat), 3),
        }
        if not core_only:
            timings.update(transport_benchmarks(Path(directory), preview(), frame))
        return timings
    finally:
        database.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-only", action="store_true", help="只测最初的八个场景，便于与旧版本对照")
    options = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "src"), str(root / "web/chanlun_chart")]
    with TemporaryDirectory(prefix="chanlun-bench-") as folder:
        try:
            result = benchmark(folder, core_only=options.core_only)
        finally:
            # Windows 需要先释放日志句柄才能清理临时目录。
            logging.shutdown()
    print(json.dumps(result, indent=2))
