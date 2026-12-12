"""在限定时间内缓存市场状态并用于图表缓存决策，交易权限独立判断。"""

from collections import OrderedDict
from dataclasses import dataclass, field
import threading
import time

from chanlun.tools.daemon_executor import DaemonExecutor


MARKET_STATE_WAIT_SECONDS = 0.05
MARKET_STATE_TTL_SECONDS = 30.0


@dataclass
class _Flight:
    market: str
    started: float
    observed_at: float
    finished: threading.Event = field(default_factory=threading.Event)


class ChartMarketStateCache:
    """一个未完成的市场调用，共享一个固定范围的守护线程池。

    如果某个读取操作超时了，那么原始的调用仍然会继续运行。后续的读取操作可以加入这个进程，因此，缓慢的本地调用就不会导致无限制的重试队列。
    在呼叫待处理期间，已过期的封闭市场提示将不会被发送。
    """

    def __init__(self, *, clock=time.monotonic, max_workers=2, max_pending=8):
        self._clock = clock
        self._max_workers = max(1, int(max_workers))
        self._max_pending = max(1, int(max_pending))
        self._lock = threading.Lock()
        self._cache = OrderedDict()
        self._flights = {}
        self._executor = None
        self._closed = False

    def _current(self, market, observed_at):
        entry = self._cache.get(market)
        if entry is None:
            return None
        value, completed_at = entry
        if not 0 <= observed_at - completed_at < MARKET_STATE_TTL_SECONDS:
            self._cache.pop(market, None)
            return None
        self._cache.move_to_end(market)
        return value

    def _load(self, flight, loader):
        value = True
        try:
            result = loader()
            # None 是未知状态。数值/字符串/枚举的相似项不能断言市场已收盘或赋予任何其他资格。
            if result is True or result is False:
                value = result
        except BaseException:
            pass
        finally:
            completed_at = flight.observed_at + (self._clock() - flight.started)
            with self._lock:
                if not self._closed and self._flights.get(flight.market) is flight:
                    self._cache[flight.market] = (value, completed_at)
                    self._cache.move_to_end(flight.market)
                    while len(self._cache) > 16:
                        self._cache.popitem(last=False)
                    del self._flights[flight.market]
            flight.finished.set()

    def read(self, market, loader, *, now=None):
        deadline = time.monotonic() + MARKET_STATE_WAIT_SECONDS
        started = self._clock()
        observed_at = started if now is None else float(now)
        with self._lock:
            if self._closed:
                return True
            value = self._current(market, observed_at)
            if value is not None:
                return value
            flight = self._flights.get(market)
            if flight is None:
                if len(self._flights) >= self._max_workers + self._max_pending:
                    return True
                flight = _Flight(market, started, observed_at)
                self._flights[market] = flight
                try:
                    if self._executor is None:
                        self._executor = DaemonExecutor(
                            max_workers=self._max_workers,
                            max_pending=self._max_pending,
                            thread_name_prefix="ChartMarketState",
                        )
                    self._executor.submit(self._load, flight, loader)
                except RuntimeError:
                    del self._flights[market]
                    return True

        flight.finished.wait(min(MARKET_STATE_WAIT_SECONDS, max(0.0, deadline - time.monotonic())))
        with self._lock:
            value = self._current(market, observed_at + (self._clock() - started))
            return True if value is None else value

    def shutdown(self):
        """释放队列中的工作无需等待不可中断的提供者。"""
        with self._lock:
            self._closed = True
            for flight in self._flights.values():
                flight.finished.set()
            self._flights.clear()
            self._cache.clear()
            executor = self._executor
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
