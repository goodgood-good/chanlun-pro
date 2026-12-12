"""工作线程回收、图表重算与连接替换的离线并发回归。"""

import asyncio
import gc
import threading
import weakref
from concurrent.futures import wait
from types import SimpleNamespace

import pytest

from chanlun.persistence import file_db
from chanlun.tools.daemon_executor import DaemonExecutor
from cl_app.handlers import sse_stream as stream
from cl_app.services import chart_revalidate as refresh
from cl_app.services.sse_hub import SseHub


def test_idle_worker_releases_last_input_and_result():
    class Payload:
        pass

    with DaemonExecutor(1, "idle-release") as pool:
        data = Payload()
        future = pool.submit(lambda value: Payload(), data)
        freed = threading.Event()
        before, after = weakref.ref(data), weakref.ref(future.result(timeout=3), lambda _: freed.set())
        del data, future
        assert freed.wait(2)
        gc.collect()
        assert before() is None and after() is None


def test_cancelling_a_pending_task_releases_capacity_and_waiters_immediately():
    started, release = threading.Event(), threading.Event()
    with DaemonExecutor(1, "bounded", max_pending=1) as pool:
        running = pool.submit(lambda: started.set() or release.wait(5))
        try:
            assert started.wait(2)
            queued = pool.submit(lambda: pytest.fail("cancelled work executed"))
            with pytest.raises(RuntimeError, match="full"):
                pool.submit(int, 1)
            assert not running.cancel() and queued.cancel()
            assert wait([queued], timeout=0).done == {queued}
            replacement = pool.submit(int, 3)
        finally:
            release.set()
        assert replacement.result(2) == 3
    owner = weakref.ref(pool)
    del pool
    gc.collect()
    assert owner() is None and replacement.result() == 3


def test_shutdown_from_worker_or_cancel_callback_does_not_join_itself():
    with DaemonExecutor(1, "self-stop") as pool:
        pool.submit(pool.shutdown).result(2)
    pool = DaemonExecutor(1, "nested-stop")
    started, release = threading.Event(), threading.Event()
    pool.submit(lambda: started.set() or release.wait(5))
    assert started.wait(2)
    pending = pool.submit(int, 1)
    seen = []

    def on_cancel(future):
        seen.append(wait([future], timeout=0).done)
        release.set()
        pool.shutdown()

    pending.add_done_callback(on_cancel)
    closing = threading.Thread(target=lambda: pool.shutdown(cancel_futures=True), daemon=True)
    closing.start()
    closing.join(2)
    assert not closing.is_alive() and pending.cancelled()
    assert seen == [{pending}]
    with pytest.raises(RuntimeError, match="shutdown"):
        pool.submit(int)


@pytest.mark.parametrize("failure", ["worker", "watchdog", "timeout"])
def test_revalidation_tracks_only_real_workers(monkeypatch, failure):
    monkeypatch.setattr(refresh, "_active_attempts", {})
    monkeypatch.setattr(refresh, "_timed_out", set())
    monkeypatch.setattr(refresh, "_closed", False)
    monkeypatch.setattr(refresh, "_MAX_ACTIVE_REVALIDATIONS", 1)
    monkeypatch.setattr(refresh, "_REVALIDATION_TIMEOUT_SECONDS", 0)
    started, release, warned = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setattr(refresh.LogUtil, "warning", lambda msg: warned.set() if "timed out" in msg else None)
    monkeypatch.setattr(refresh, "_do_revalidate", lambda *args: started.set() or release.wait(5))
    original = threading.Thread.start

    def start(thread):
        if (failure == "watchdog" and thread.name.startswith("ChartRevalidateWatchdog-")
                or failure == "worker" and thread.name.startswith("ChartRevalidate-")):
            raise RuntimeError("start failed")
        return original(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    try:
        submitted = refresh.submit_revalidation("a", "test", "5m", {}, "key")
        if failure == "worker":
            assert not submitted and not started.is_set()
            assert refresh.revalidation_status()["active"] == 0
            return
        assert submitted and started.wait(2)
        if failure == "timeout":
            assert warned.wait(2)
        assert refresh.revalidation_status() == {
            "active": 1, "inflight": int(failure != "timeout"), "timed_out": int(failure == "timeout"), "closed": False,
        }
        assert not refresh.submit_revalidation("a", "other", "5m", {}, "other")
        assert not refresh.shutdown_revalidation(wait=False)
        with pytest.raises(RuntimeError):
            refresh.start_revalidation_runtime()
    finally:
        release.set()
        assert refresh.shutdown_revalidation(wait=True, timeout=2)
    refresh.start_revalidation_runtime()
    assert refresh.revalidation_status() == {"active": 0, "inflight": 0, "timed_out": 0, "closed": False}


@pytest.fixture
def writer(monkeypatch):
    monkeypatch.setattr(file_db, "_PICKLE_WRITE_WORKERS", 1)
    monkeypatch.setattr(file_db, "_PICKLE_WRITE_QUEUES", {})
    monkeypatch.setattr(file_db, "_PICKLE_WRITE_EXECUTOR", None)
    monkeypatch.setattr(file_db, "_PICKLE_WRITES_CLOSED", True)
    monkeypatch.setattr(file_db, "_PICKLE_WRITES_ACCEPTING", True)
    entered, release = threading.Event(), threading.Event()
    cache = object.__new__(file_db.FileCacheDB)
    writes = []

    def write(path, data):
        writes.append(data)
        if data == "first":
            entered.set()
            assert release.wait(5)

    cache._atomic_write_pickle_blocking = write
    try:
        yield cache._atomic_write_pickle, entered, release, writes
    finally:
        release.set()
        file_db.shutdown_pickle_writes(wait=True, cancel_pending=True)


def test_cancelled_path_does_not_prevent_restart(writer, tmp_path):
    submit, entered, release, writes = writer
    first = submit(tmp_path / "a", "first", suppress_errors=False)
    assert entered.wait(3)
    same = submit(tmp_path / "a", "second")
    other = submit(tmp_path / "b", "other")
    file_db.shutdown_pickle_writes(wait=False, cancel_pending=True)
    assert same.cancelled() and other.cancelled()
    with pytest.raises(RuntimeError, match="active path queues"):
        file_db.start_pickle_writes()
    release.set()
    assert file_db.shutdown_pickle_writes(wait=True) == {"paths": 0, "pending": 0}
    first.result(timeout=2)
    file_db.start_pickle_writes()
    submit(tmp_path / "b", "restarted", suppress_errors=False).result(timeout=2)
    assert writes == ["first", "restarted"]


def test_coalesced_writer_completes_callbacks_without_holding_queue_lock(writer, tmp_path, monkeypatch):
    submit, entered, release, writes = writer
    monkeypatch.setattr(file_db, "_PICKLE_WRITE_MAX_PENDING_PER_PATH", 1)
    path = tmp_path / "a"
    submit(path, "first")
    assert entered.wait(3)
    dropped = submit(path, "discard")
    unlocked = []

    def inspect_queue(_):
        lock = file_db._PICKLE_WRITE_QUEUE_LOCK
        unlocked.append(lock.acquire(blocking=False))
        if unlocked[-1]:
            lock.release()

    dropped.add_done_callback(inspect_queue)
    last = submit(path, "last", suppress_errors=False)
    assert unlocked == [True]
    with pytest.raises(BufferError):
        submit(path, "full", suppress_errors=False).result(timeout=1)
    release.set()
    last.result(timeout=3)
    assert writes == ["first", "last"]


@pytest.fixture
def isolated_stream(monkeypatch):
    monkeypatch.setattr(stream, "_hub", SseHub())
    monkeypatch.setattr(stream, "_active_connections_by_id", {})
    monkeypatch.setattr(stream, "_active_connections_by_channel", {})
    monkeypatch.setattr(stream, "_runtime_inflight", set())
    monkeypatch.setattr(stream, "_runtime_timed_out", set())
    monkeypatch.setattr(stream, "_runtime_closed", False)
    monkeypatch.setattr(stream, "_RECOMPUTE_MAX_PENDING", 1)
    return stream.get_hub()


@pytest.mark.parametrize("cancel", [True, False])
def test_inflight_recompute_keeps_capacity_until_worker_returns(monkeypatch, isolated_stream, cancel):
    async def check():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def work():
            loop.call_soon_threadsafe(started.set)
            release.wait(5)

        monkeypatch.setattr(stream, "_RECOMPUTE_TIMEOUT_SECONDS", 3 if cancel else 0.1)
        with DaemonExecutor(1, "sse-recompute") as pool:
            try:
                task = asyncio.create_task(stream._run_stream_work(pool, {}, work))
                await asyncio.wait_for(started.wait(), 3)
                if cancel:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    assert await task is None
                assert stream.sse_runtime_status() == {
                    "inflight": 1, "timed_out": int(not cancel), "closed": False,
                }
                assert await stream._run_stream_work(pool, {}, work) is None
                assert not stream.shutdown_sse_runtime()
                with pytest.raises(RuntimeError, match="active recomputes"):
                    stream.start_sse_runtime()
            finally:
                release.set()
        stream.start_sse_runtime()
        assert stream.sse_runtime_status() == {"inflight": 0, "timed_out": 0, "closed": False}

    asyncio.run(check())


def test_timed_out_queued_snapshot_never_begins_encoding(monkeypatch, isolated_stream):
    monkeypatch.setattr(stream, "_RECOMPUTE_TIMEOUT_SECONDS", 0.05)
    release, encoded = threading.Event(), threading.Event()
    with DaemonExecutor(1, "busy-snapshot") as pool:
        pool.submit(release.wait, 5)
        try:
            assert asyncio.run(stream._run_stream_work(pool, {}, encoded.set)) is None
            assert stream.sse_runtime_status() == {"inflight": 0, "timed_out": 0, "closed": False}
        finally:
            release.set()
    assert not encoded.is_set()


def test_reused_connection_ids_are_scoped_to_each_client(isolated_stream):
    stopped = []

    def connection(owner):
        return SimpleNamespace(_client_id=owner, _connection_id="same-id", _channel_id="chart",
                               _supersede=lambda: stopped.append(owner))

    a, b, replacement = connection("a"), connection("b"), connection("a")
    stream._register_active_connection(a)
    stream._register_active_connection(b)
    assert not stopped
    stream._register_active_connection(replacement)
    stream._unregister_active_connection(a)
    assert stopped == ["a"]
    assert stream._active_connections_by_id == {("a", "same-id"): replacement, ("b", "same-id"): b}


def test_duplicate_subscription_at_capacity_does_not_allocate_another_loop():
    hub = SseHub(max_connections_per_client=1)
    client, stops = object(), []
    handle = SimpleNamespace(stop=lambda: stops.append(1))
    assert hub.subscribe("k", client, lambda _: handle, "viewer")
    assert hub.subscribe("k", client, lambda _: pytest.fail("重复启动"), "viewer")
    assert not hub.subscribe("other", object(), lambda _: handle, "viewer")
    hub.unsubscribe("k", client)
    assert stops == [1] and hub.active_keys() == []


def test_retired_loop_cannot_push_to_reconnected_chart(monkeypatch, isolated_stream):
    class Client:
        async def _send(self, message):
            pytest.fail("旧循环向替代连接推送了快照")

    async def check():
        callbacks = []
        client = Client()
        make_loop = stream.SseStreamHandler._make_start_loop
        start = make_loop(SimpleNamespace(_pool=None), "a", "SH.600000", "5m", {})
        monkeypatch.setattr(stream, "IOLoop", SimpleNamespace(current=lambda: SimpleNamespace(add_callback=callbacks.append)))
        monkeypatch.setattr(stream, "PeriodicCallback", lambda *_: SimpleNamespace(start=lambda: None, stop=lambda: None))

        async def replace(*_):
            isolated_stream.unsubscribe("key", client)
            isolated_stream.subscribe("key", Client(), start)
            return True, {"t": [10]}

        monkeypatch.setattr(stream, "_run_stream_work", replace)
        assert isolated_stream.subscribe("key", client, start)
        await callbacks[0]()
        assert len(callbacks) == 2

    asyncio.run(check())
