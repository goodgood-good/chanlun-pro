"""工作线程不阻止解释器退出的小型定长执行器。"""

from collections import OrderedDict
from concurrent.futures import Executor, Future
from functools import partial
import threading
import weakref


class DaemonExecutor(Executor):
    """支持显式关闭的守护工作线程池。"""

    def __init__(self, max_workers: int, thread_name_prefix: str, max_pending=None):
        workers = max(1, int(max_workers))
        self._max_pending = workers * 4 if max_pending is None else max(1, int(max_pending))
        self._pending = OrderedDict()
        self._ready = threading.Condition()
        # Future 会保留已经运行的回调。外部长期保留结果时不应连带保留整个线程池。
        self._on_done = partial(self._discard_cancelled, weakref.ref(self))
        self._closed = False
        self._cancel_pending = False
        self._threads = []
        try:
            for index in range(workers):
                thread = threading.Thread(target=self._worker, daemon=True, name=f"{thread_name_prefix}-{index}")
                thread.start()
                self._threads.append(thread)
        except BaseException:
            self.shutdown()
            raise

    def _worker(self):
        while True:
            with self._ready:
                while not self._pending and not self._closed:
                    self._ready.wait()
                if self._cancel_pending or not self._pending:
                    return
                future, call = self._pending.popitem(last=False)
            try:
                self._run(future, *call)
            finally:
                # 空闲期间不保留上一次请求的参数和结果。
                del future, call

    @staticmethod
    def _run(future, fn, args, kwargs):
        if not future.set_running_or_notify_cancel():
            return
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:
            future.set_exception(exc)
        else:
            future.set_result(result)

    @staticmethod
    def _discard_cancelled(owner, future):
        if future.cancelled() and (pool := owner()) is not None:
            with pool._ready:
                call = pool._pending.pop(future, None)
            if call is not None:
                # 已从队列移除，不会再由工作线程唤醒 wait / as_completed。
                future.set_running_or_notify_cancel()

    def submit(self, fn, *args, **kwargs):
        with self._ready:
            if self._closed:
                raise RuntimeError("cannot schedule new futures after shutdown")
            if len(self._pending) >= self._max_pending:
                raise RuntimeError("executor pending queue is full")
            future = Future()
            future.add_done_callback(self._on_done)
            self._pending[future] = (fn, args, kwargs)
            self._ready.notify()
            return future

    def shutdown(self, wait=True, cancel_futures=False):
        queued = ()
        with self._ready:
            self._closed = True
            if cancel_futures and not self._cancel_pending:
                self._cancel_pending = True
                queued = tuple(self._pending)
            self._ready.notify_all()
        # 取消回调可能再次调用 shutdown，必须先唤醒工作线程并释放队列锁。
        for future in queued:
            future.cancel()
        if wait and threading.current_thread() not in self._threads:
            for thread in self._threads:
                thread.join()
