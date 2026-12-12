"""图表内存、异步磁盘副本和推送之间的版本所有权。"""

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest
from cachetools import TTLCache

from chanlun.persistence import file_db
from chanlun.tools.daemon_executor import DaemonExecutor
from cl_app.handlers import sse_stream
from cl_app.services import chart_cache, sse_refresh


@pytest.fixture
def disk(tmp_path, monkeypatch):
    monkeypatch.setattr(file_db, "get_data_path", lambda: tmp_path)
    monkeypatch.setattr(file_db, "_PICKLE_WRITE_EXECUTOR", None)
    monkeypatch.setattr(file_db, "_PICKLE_WRITE_QUEUES", {})
    monkeypatch.setattr(file_db, "_PICKLE_WRITES_CLOSED", True)
    monkeypatch.setattr(file_db, "_PICKLE_WRITES_ACCEPTING", True)
    store = file_db.FileCacheDB()
    monkeypatch.setattr(chart_cache, "fdb", store)
    try:
        yield store
    finally:
        file_db.shutdown_pickle_writes(wait=True, cancel_pending=True)


def test_disk_keys_are_distinct_and_windows_safe(disk):
    keys = ("hk_A.B", "hk_A_B", "hk_a.b", "hk_A/B", "currency_BTC/USDT:USDT", "A" * 400)
    paths = [disk._chart_cache_path_for(key) for key in keys]
    assert len(set(paths)) == len(keys)
    assert all(p.parent == disk.chart_cache_path and len(p.name) < 100 and ":" not in p.name for p in paths)
    for key in keys:
        disk.set_chart_cache(key, {"data": {"name": key}}).result(timeout=3)
    disk.delete_chart_cache(keys[0])
    assert disk.get_chart_cache(keys[0]) is None
    assert [disk.get_chart_cache(key)["data"]["name"] for key in keys[1:]] == list(keys[1:])
    disk.set_chart_cache(keys[0], {"data": {"t": [2]}}).result(timeout=3)
    assert disk.get_chart_cache(keys[0]) == {"data": {"t": [2]}}


def test_disk_snapshot_is_isolated_before_worker_writes(disk, monkeypatch):
    started, release = threading.Event(), threading.Event()
    write = disk._atomic_write_pickle_blocking

    def paused(*args, **opts):
        started.set()
        assert release.wait(5)
        write(*args, **opts)

    monkeypatch.setattr(disk, "_atomic_write_pickle_blocking", paused)
    entry = {"data": {"t": [10], "v": [7], "pair": ("样本", 1)}}
    try:
        result = disk.set_chart_cache("key", entry)
        assert started.wait(2)
        entry["data"]["v"][0] = 999
    finally:
        release.set()
    result.result(timeout=3)
    assert disk.get_chart_cache("key") == {"data": {"t": [10], "v": [7], "pair": ("样本", 1)}}


def test_oversized_replacement_never_returns_previous_ram_or_disk_snapshot(disk, monkeypatch):
    ram = TTLCache(maxsize=50, ttl=300, getsizeof=lambda entry: entry["resident_weight"])
    monkeypatch.setattr(chart_cache, "chart_data_cache", ram)
    monkeypatch.setattr(chart_cache, "_chart_cache_entry_weight", lambda entry: len(entry["data"]["t"]))
    pending = []
    monkeypatch.setattr(chart_cache, "_persist_chart_cache_async", lambda *args: pending.append(args))
    old = chart_cache._set_chart_cache_entry("large", {"t": [1]}, True)
    disk.set_chart_cache("large", old).result(timeout=3)
    new = chart_cache._set_chart_cache_entry("large", {"t": list(range(100))}, True)
    assert chart_cache._get_chart_cache_entry("large") is None
    key, snapshot, owner = pending[-1]
    chart_cache._write_chart_cache_until_complete(key, snapshot, *owner)
    assert chart_cache._get_chart_cache_entry("large") == new


def test_chart_validation_does_not_block_other_keys_or_revive_replaced_data(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    old, new, other = [chart_cache._build_chart_cache_entry({"t": [i]}, True, i) for i in range(3)]
    ram = {"key": old, "other": other}
    monkeypatch.setattr(chart_cache, "chart_data_cache", ram)

    def validate(data):
        if data is old["data"]:
            entered.set()
            assert release.wait(5)
        return True

    monkeypatch.setattr(chart_cache, "chart_core_contract_valid", validate)
    with DaemonExecutor(1, "verify-chart") as pool:
        pending = pool.submit(chart_cache._get_chart_cache_entry, "key")
        try:
            assert entered.wait(2)
            assert chart_cache.cache_lock.acquire(timeout=1)
            try:
                assert chart_cache._get_chart_cache_entry("other") is other
                ram["key"] = new
            finally:
                chart_cache.cache_lock.release()
        finally:
            release.set()
        assert pending.result(timeout=2) is new
    assert chart_cache._mark_chart_cache_validated("key", old) is None
    assert ram["key"] is new and new["validated_at"] == 1


def test_stream_serializes_utf8_once_and_ignores_duplicate_payloads(monkeypatch):
    frame = {"t": [1, 2], "v": [10, 20], "name": "样本", "_chart_payload_token": "v1"}
    monkeypatch.setattr(sse_stream, "recompute_chart_data", lambda: frame)
    signature, encoded = sse_stream._prepare_update(None)
    assert json.loads(encoded) == {**frame, "s": "ok", "update": True, "full_snapshot": True}
    assert sse_stream._prepare_update(signature) is None
    frame["v"][0] = 9
    frame["_chart_payload_token"] = "v2"
    assert sse_refresh.decide_push(signature, frame)[0]


def test_joining_stream_skips_partial_or_expired_snapshots(monkeypatch):
    async def check():
        sent = []

        async def send(value):
            sent.append(json.loads(value))

        with DaemonExecutor(1, "snapshot-join") as pool:
            handler = SimpleNamespace(_pool=pool, _cache_key="key", _closed=asyncio.Event(), _send=send)
            entry = chart_cache._build_chart_cache_entry({"t": [1]}, False)
            monkeypatch.setattr(chart_cache, "chart_data_cache", {"key": entry})
            await sse_stream.SseStreamHandler._send_current_snapshot(handler)
            entry.update(is_full_snapshot=True, validated_at=time.time() - 3600)
            await sse_stream.SseStreamHandler._send_current_snapshot(handler)
            assert sent == []
            entry.update(validated_at=time.time())
            await sse_stream.SseStreamHandler._send_current_snapshot(handler)
            assert len(sent) == 1 and sent[0]["t"] == [1]
            main = threading.get_ident()

            def replace_while_encoding(data):
                assert threading.get_ident() != main
                chart_cache.chart_data_cache["key"] = chart_cache._build_chart_cache_entry({"t": [2]}, True)
                return b'{"t":[1]}'

            monkeypatch.setattr(sse_stream, "_encode_snapshot", replace_while_encoding)
            await sse_stream.SseStreamHandler._send_current_snapshot(handler)
            assert len(sent) == 1

    asyncio.run(check())
