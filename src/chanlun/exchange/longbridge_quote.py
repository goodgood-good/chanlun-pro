"""将长桥异步行情 SDK 封装为同步行情接口。

SDK的阻塞Python绑定在连接时可以保留GIL。将该绑定移动到工作者进程中不会保护Web请求或其超时计时器。
一个私有事件循环运行异步绑定；调用者等待普通 Python 未来对象，独立的历史页面实际上可以重叠。
"""

import asyncio
from concurrent.futures import TimeoutError as FuturesTimeoutError, CancelledError as FuturesCancelledError
import inspect
import math
import threading
import time

from longbridge.openapi import AsyncQuoteContext


class QuoteContextBridge:
    """懒加载行情连接，有限次调用并显式释放连接。"""

    def __init__(self, config, *, factory=None, request_timeout=30.0):
        self._config = config
        self._factory = factory or AsyncQuoteContext.create
        self._request_timeout = request_timeout
        self._context = None
        self._created_at = time.monotonic()
        self._connected = threading.Event()
        self._started = threading.Event()
        self._lock = threading.Lock()
        self._closed = False
        self._pending = set()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="lb-quote-async",
        )
        self._thread.start()
        if not self._started.wait(5.0):
            raise TimeoutError("Longbridge quote event loop did not start")

    @property
    def connection_wait_seconds(self):
        # 短行情/状态截止时间不得反复丢弃一个本应健康的首次握手。调用者仍保留自己的截止时间。
        if self._closed or self._connected.is_set():
            return 0.0
        return max(0.0, 20.0 - (time.monotonic() - self._created_at))

    @property
    def connecting(self):
        return self.connection_wait_seconds > 0

    def _run(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._started.set()
        try:
            self._loop.run_forever()
        finally:
            tasks = asyncio.all_tasks(self._loop)
            for task in tasks:
                task.cancel()
            if tasks:
                self._loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            self._context = None
            self._loop.close()

    async def _invoke(self, name, args, kwargs):
        if self._context is None:
            self._context = self._factory(self._config)
        result = getattr(self._context, name)(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
            self._connected.set()
        return result

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args, **kwargs):
            return self.call_with_timeout(name, args, kwargs, timeout=self._request_timeout)

        return call

    def call_with_timeout(self, name, args, kwargs, *, timeout):
        """绑定一次读取，不重置共享的认证上下文。"""
        if not math.isfinite(timeout) or timeout <= 0:
            raise TimeoutError('Longbridge request deadline')
        if threading.current_thread() is self._thread:
            raise RuntimeError("cannot block the quote event loop from its callback")
        with self._lock:
            if self._closed:
                raise RuntimeError("Longbridge quote connection is closed")
            future = asyncio.run_coroutine_threadsafe(self._invoke(name, args, kwargs), self._loop)
            self._pending.add(future)
        try:
            from .quote_capacity import worker_quote_cancelled,QuoteConnectionCancelled
            deadline=time.monotonic()+timeout
            while True:
                if worker_quote_cancelled():
                    future.cancel()
                    raise QuoteConnectionCancelled('Longbridge owning request cancelled')
                left=deadline-time.monotonic()
                if left<=0:
                    raise FuturesTimeoutError()
                try:
                    return future.result(timeout=min(.1,left))
                except FuturesTimeoutError:
                    if future.done():
                        raise
        except (FuturesCancelledError, asyncio.CancelledError) as exc:
            from .quote_capacity import QuoteConnectionCancelled
            raise QuoteConnectionCancelled('Longbridge quote request was cancelled before completion') from exc
        except (FuturesTimeoutError, TimeoutError):
            future.cancel()
            raise
        finally:
            with self._lock:
                self._pending.discard(future)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pending = tuple(self._pending)
        for future in pending:
            future.cancel()
        self._loop.call_soon_threadsafe(self._loop.stop)
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)
