"""过期图表先展示旧快照，后台按图表键去重重算，更新经 SSE 或轮询送达。"""

import threading
import time

from chanlun.tools.log_util import LogUtil

# CPython 无法安全终止阻塞计算。每次尝试放入守护线程，限制底层尝试数量，
# 并隔离超时键，直到其原始调用真正返回。
_MAX_ACTIVE_REVALIDATIONS = 4
_REVALIDATION_TIMEOUT_SECONDS = 30.0
_active_attempts = {}
_timed_out: set = set()
_lock = threading.Lock()
_closed = False


def _do_revalidate(
    market: str, code: str, frequency: str, cl_config: dict, cache_key: str
) -> bool:
    """与历史请求和 SSE 共用图表锁，用户正在计算时不排队。"""
    from .chart_compute import chart_calc_locks, compute_and_cache_chart_data

    lock = chart_calc_locks.get(cache_key)
    if not lock.acquire(blocking=False):
        return False
    try:
        return compute_and_cache_chart_data(market, code, frequency, cl_config)
    finally:
        lock.release()


def submit_revalidation(
    market: str, code: str, frequency: str, cl_config: dict, cache_key: str
) -> bool:
    """登记和启动在同一把锁内完成。只有工作线程退出时才归还名额。"""
    def _task():
        try:
            _do_revalidate(market, code, frequency, cl_config, cache_key)
        except Exception as exc:
            LogUtil.warning(f"[chart_revalidate] 重验证失败 {market}:{code}:{frequency}: {exc}")
        finally:
            watchdog.cancel()
            with _lock:
                _active_attempts.pop(cache_key, None)
                _timed_out.discard(cache_key)

    def _timeout():
        with _lock:
            if _active_attempts.get(cache_key) is not worker:
                return
            _timed_out.add(cache_key)
        LogUtil.warning(f"[chart_revalidate] attempt timed out {market}:{code}:{frequency} after {timeout:g}s")

    with _lock:
        if _closed or cache_key in _active_attempts:
            return False
        if len(_active_attempts) >= max(1, int(_MAX_ACTIVE_REVALIDATIONS)):
            LogUtil.warning("[chart_revalidate] active attempt limit reached")
            return False
        try:
            timeout = max(0.0, float(_REVALIDATION_TIMEOUT_SECONDS))
            watchdog = threading.Timer(timeout, _timeout)
            watchdog.name = f"ChartRevalidateWatchdog-{cache_key[:32]}"
            watchdog.daemon = True
            worker = threading.Thread(target=_task, daemon=True, name=f"ChartRevalidate-{cache_key[:32]}")
            _active_attempts[cache_key] = worker
            worker.start()
        except Exception as exc:
            _active_attempts.pop(cache_key, None)
            LogUtil.warning(f"[chart_revalidate] 提交后台重验证失败 {cache_key}: {exc}")
            return False

    # 计时器仅负责告警，启动失败不影响已在执行的计算与关闭等待。
    if worker.is_alive():
        try:
            watchdog.start()
        except Exception as exc:
            LogUtil.warning(f"[chart_revalidate] 启动超时提醒失败 {cache_key}: {exc}")
    return True


def revalidation_status():
    with _lock:
        return {
            "active": len(_active_attempts),
            "inflight": len(_active_attempts) - len(_timed_out),
            "timed_out": len(_timed_out),
            "closed": _closed,
        }


def start_revalidation_runtime():
    global _closed
    with _lock:
        if _active_attempts:
            raise RuntimeError("cannot restart revalidation with active attempts")
        _timed_out.clear()
        _closed = False


def shutdown_revalidation(wait=False, timeout=1.0):
    """拒绝新请求，可限时等待已经启动的线程。"""
    global _closed
    with _lock:
        _closed = True
        threads = tuple(_active_attempts.values())
    if wait:
        deadline = time.monotonic() + max(0.0, float(timeout))
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if thread is not threading.current_thread():
                thread.join(remaining)
    return not any(thread.is_alive() for thread in threads)
