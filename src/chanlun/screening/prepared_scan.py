"""行情准备和分析共用一个可复用的计算池，并限制在途任务数。"""
from collections import deque
from copy import deepcopy
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
import time


def pipelined_scan(stocks, settings, contexts, run_dir, workers, revision, *, request,
                   capacity_callback=None, preparation_callback=None,
                   prepare=None, scan=None, worker_pool=None):
    from .runner import bounded_scan, ScreeningCancelled, ScreeningTimeBudget, time_budget_expired
    from .tail_preparation import prepare_inputs
    prepare = prepare or prepare_inputs
    if scan is not None and worker_pool is not None:
        raise ValueError('A pipeline accepts one calculation pool')
    stream_foreground = scan is None and worker_pool is None and settings.get('scope') in {'all_a', 'all_a_watchlist'}
    scan = scan or (worker_pool.scan if worker_pool is not None else bounded_scan)
    ready = Queue(maxsize=8)
    stopped, finished = Event(), Event()
    lock = Lock()
    progress = {'state': 'starting', 'completed': 0, 'total': 0, 'failed': 0, 'reused': 0}
    errors = []
    priority_stopped = False
    pool_holder = []
    began = time.monotonic()

    def enqueue(items):
        # 已发布输入在后续批次添加证明时仍不可变。
        for offset in range(0, len(items), 100):
            batch = deepcopy(items[offset:offset + 100])
            while not stopped.is_set():
                try:
                    ready.put(batch, timeout=.1)
                    break
                except Full:
                    pass
            else:
                raise ScreeningCancelled()

    def produce():
        stream = None
        try:
            stream = prepare(stocks, settings, contexts, Path(run_dir).parent / 'analysis_cache', run_dir,
                             on_ready=enqueue, first_batch_size=min(100, max(1, workers)),
                             stop_requested=stopped.is_set,
                             **({'worker':worker_pool.get_preparation_worker()} if prepare is prepare_inputs
                                and callable(getattr(worker_pool,'get_preparation_worker',None)) else {}))
            for value in stream:
                with lock:
                    progress.update(value, elapsed_seconds=round(time.monotonic() - began, 1))
                if stopped.is_set():
                    break
        except BaseException as exc:
            if not (stopped.is_set() and isinstance(exc, ScreeningCancelled)):
                errors.append(exc)
        finally:
            try:
                if stream is not None:
                    stream.close()
            except BaseException as exc:
                errors.append(exc)
            finished.set()

    def stop_for_priority():
        nonlocal priority_stopped
        priority_stopped = True
        stopped.set()

    def publish():
        if preparation_callback:
            with lock:
                value = dict(progress)
            preparation_callback(value)

    def identity(stock):
        return stock.get('market', 'a'), stock['code'], tuple(stock.get('_monitor_periods', settings['frequencies']))
    required = {identity(stock) for stock in stocks}
    if len(required) != len(stocks):
        raise ValueError('Screening tasks must be unique before preparation')
    if stream_foreground and request.get('incremental_periods') is True:
        # 保存原始任务及顺序以便恢复。行情就绪的分组另存引用供工作进程领取。
        from .worker_transport import store_job
        store_job(stocks, settings, contexts, run_dir, revision, request)
    submitted = set()
    producer = Thread(target=produce, name='ScreeningInputPreparation', daemon=True)
    producer.start()
    deferred = deque()
    def ready_source():
        publish()
        if errors:
            raise errors[0]
        arrivals=[]
        while True:
            try:
                group=ready.get_nowait()
            except Empty:
                break
            for stock in group:
                key=identity(stock)
                if key not in required or key in submitted:
                    raise ValueError('Preparation published a foreign or duplicate task')
                submitted.add(key)
            arrivals.append(group)
        done=finished.is_set() and ready.empty()
        if done and submitted!=required:
            raise RuntimeError('Preparation finished without releasing every requested task')
        return arrivals,done
    try:
        from .worker_pool import ReusableWorkerPool
        if stream_foreground or isinstance(worker_pool, ReusableWorkerPool):
            # 两者均在新输入到达时填补空闲槽位。前景入口在池失败时恢复未提交的工作。
            stream=scan(stocks,settings,contexts,run_dir,workers,revision,
                timeout_seconds=30 if request.get('deadline_at') is not None and not request.get('intraday_discovery') else 180,
                capacity_callback=capacity_callback,request=request,ready_source=ready_source,
                **({} if stream_foreground else {'stop_source': stop_for_priority}))
            try:
                for result in stream:
                    publish()
                    if errors:
                        raise errors[0]
                    yield result
                if errors:
                    raise errors[0]
            finally:
                stream.close()
            return
        while True:
            publish()
            if (Path(run_dir) / 'cancel').exists():
                raise ScreeningCancelled()
            if time_budget_expired(request):
                raise ScreeningTimeBudget()
            if errors:
                raise errors[0]
            if not deferred:
                try:
                    deferred.extend(ready.get(timeout=.2))
                except Empty:
                    if finished.is_set():
                        if errors:
                            raise errors[0]
                        if not ready.empty():
                            continue
                        break
                    yield None, []
                    continue
            # 将准备好的批次数据合并在一起，从而避免每次处理一个本地请求时都需要重新启动 worker 或面临小批量处理的限制。内存使用量仍然受到限制。
            while len(deferred) < 512:
                try:
                    deferred.extend(ready.get_nowait())
                except Empty:
                    break
            batch = [deferred.popleft() for _ in range(min(512, len(deferred)))]
            for stock in batch:
                key = identity(stock)
                if key not in required or key in submitted:
                    raise ValueError('Preparation published a foreign or duplicate task')
                submitted.add(key)
            stream = scan(batch, settings, contexts, run_dir, workers, revision,
                          timeout_seconds=30 if request.get('deadline_at') is not None else 180,
                          capacity_callback=capacity_callback, request=request,
                          **({'pool_holder':pool_holder} if worker_pool is None else {}))
            try:
                for result in stream:
                    publish()
                    if errors:
                        raise errors[0]
                    yield result
            finally:
                stream.close()
        if submitted != required:
            raise RuntimeError('Preparation finished without releasing every requested task')
        publish()
    finally:
        stopped.set()
        producer.join(timeout=10)
        if pool_holder:
            pool_holder[0].close()
        if producer.is_alive():
            if worker_pool is not None:
                worker_pool.closed = True
            raise RuntimeError('Input preparation did not stop after cancellation')
        # 生产者可能在最后一次计算后失败。不要让停止标志或已关闭的生成器隐藏拆卸失败。
        preparation = getattr(worker_pool, 'preparation_worker', None)
        if errors and (priority_stopped or getattr(preparation, 'closed', False)):
            if worker_pool is not None:
                worker_pool.closed = True
            raise RuntimeError('Input preparation cleanup failed during handoff') from errors[0]
