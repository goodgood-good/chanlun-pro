"""单独限制工作进程占用的行情连接数，保留 CPU 计算池的并发能力。

仅 spawned 的筛查工作者参与。网页进程保持其共享提供者连接。一个工作者最多拥有四个进程安全槽位之一，直到其提供者上下文关闭；
空闲的可重用工作者不持有行情套接字。
"""
from contextlib import ExitStack, contextmanager
import multiprocessing
import os
from pathlib import Path
import sys
import threading
import time

from chanlun.persistence.file_lock import interprocess_file_lock, InterprocessLockTimeout

WORKER_QUOTE_SLOTS = 4
WAIT_SECONDS = 30.0
_worker_pid = None
_run_dir = None
_slot_stack = None
_lock = threading.RLock()
_request = threading.local()


class QuoteConnectionCancelled(RuntimeError):
    """所属计算已停止；另一次尝试无法重启它。"""


class QuoteConnectionBusy(TimeoutError):
    """本地行情准入待处理；无提供者请求失败。"""
    retryable = False
    code = 'quote_connection_capacity_busy'
    retry_after = 2


def is_worker_quote_process():
    return _worker_pid == os.getpid()


def worker_quote_cancelled():
    event=getattr(_request,'cancel',None)
    return bool(event is not None and event.is_set()) or (
        is_worker_quote_process() and (_run_dir is None or (_run_dir/'cancel').exists()))


def current_quote_cancel_event():
    """携带请求的取消通过提供者执行器边界。"""
    return getattr(_request,'cancel',None)


@contextmanager
def quote_request_scope(cancel):
    previous=getattr(_request,'cancel',None)
    _request.cancel=cancel
    try:
        yield
    finally:
        _request.cancel=previous


def _budget_root():
    from chanlun import config
    return config.get_data_path() / "quote_budget" / "longbridge"


def acquire_worker_quote_slot():
    """在上下文创建时调用，包括提供者执行线程。"""
    global _slot_stack
    if not is_worker_quote_process():
        return
    with _lock:
        if _slot_stack is not None:
            return
        if _run_dir is None:
            raise QuoteConnectionCancelled("Idle screening worker cannot open a quote connection")
        from chanlun import config
        budget=min(WAIT_SECONDS,.25) if str(getattr(config,'US_HISTORY_KLINE_SOURCE','')).lower()=='dual' else WAIT_SECONDS
        deadline = time.monotonic() + budget
        while True:
            if worker_quote_cancelled():
                raise QuoteConnectionCancelled("Quote connection wait cancelled")
            for index in range(WORKER_QUOTE_SLOTS):
                stack = ExitStack()
                try:
                    stack.enter_context(interprocess_file_lock(
                        _budget_root() / f"worker_{index}.lock",
                        timeout_seconds=.001, poll_seconds=.001))
                except InterprocessLockTimeout:
                    stack.close()
                    continue
                except BaseException:
                    stack.close()
                    raise
                _slot_stack = stack
                return
            if time.monotonic() >= deadline:
                raise QuoteConnectionBusy("Worker quote connection capacity is busy")
            time.sleep(.025)


def release_worker_quote_slot():
    """提供商在关闭连接后调用此方法；幂等。"""
    global _slot_stack
    if not is_worker_quote_process():
        return
    with _lock:
        if _slot_stack is not None:
            _slot_stack.close()
            _slot_stack = None


def release_worker_quote_resources():
    """不要仅为了清理一个 worker 而导入或初始化一个 provider。"""
    if not is_worker_quote_process():
        return
    provider = sys.modules.get("chanlun.exchange.exchange_cq")
    cleanup = getattr(provider, "release_worker_quote_context", None)
    if callable(cleanup):
        cleanup()
    else:
        release_worker_quote_slot()


@contextmanager
def worker_quote_scope(run_dir):
    """识别专用工作进程并清理所有任务结果。"""
    global _worker_pid, _run_dir
    if multiprocessing.current_process().name == "MainProcess":
        yield
        return
    _worker_pid = os.getpid()
    _run_dir = Path(run_dir)
    try:
        yield
    finally:
        try:
            release_worker_quote_resources()
        finally:
            # 保持空闲时的工作者身份：心跳必须不能重新连接。
            _run_dir = None
