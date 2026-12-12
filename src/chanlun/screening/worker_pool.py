"""在独立监听批次之间限量复用工作进程，并支持取消。"""
from multiprocessing.connection import wait as wait_connections
from collections import OrderedDict, deque
import multiprocessing
import math
import os
from pathlib import Path
from threading import Lock
import time
from uuid import uuid4

from chanlun.screening.runner import SYMBOL_TIMEOUT_SECONDS, _scan_worker_symbol, _stop_worker, time_budget_expired
from chanlun.screening.calculation_revision import source_revision
from .worker_lifetime import WindowsWorkerJob
from .worker_transport import JobInputReader, bounded_message, store_job, store_reply, read_reply, discard_reply, TIMING_SCOPE


MAX_AFFINITY_KEYS = 192
MAX_SLOT_AFFINITY_KEYS = 12


class _Wave:
    def __init__(self, group):
        self.group = group
        self.items = OrderedDict()
        self.keys = {}

    def add(self, ordinal, stock, key, *, front=False):
        self.items[ordinal] = stock, key
        if front:
            self.items.move_to_end(ordinal, last=False)
        if key is not None:
            queue = self.keys.setdefault(key, deque())
            (queue.appendleft if front else queue.append)(ordinal)

    def pop(self, key):
        ordinal = self.keys[key][0] if key is not None else next(iter(self.items))
        stock, stored_key = self.items.pop(ordinal)
        if stored_key is not None:
            queue = self.keys[stored_key]
            first = queue.popleft()
            if first != ordinal:
                raise RuntimeError('Pending affinity index lost FIFO order')
            if not queue:
                del self.keys[stored_key]
        return ordinal, stock


class PendingTasks:
    def __init__(self, stocks, settings, *, group_key, affinity_key):
        self.settings = settings
        self.group_key = group_key
        self.affinity_key = affinity_key
        self.waves = deque()
        self.count = 0
        for ordinal, stock in enumerate(stocks):
            group = group_key(stock, settings)
            if not self.waves or self.waves[-1].group != group:
                self.waves.append(_Wave(group))
            self.waves[-1].add(ordinal, stock, affinity_key(stock, settings))
            self.count += 1

    def __bool__(self):
        return bool(self.count)

    def extend(self,tasks):
        for ordinal,stock in tasks:
            group=self.group_key(stock,self.settings)
            if not self.waves or self.waves[-1].group!=group:
                self.waves.append(_Wave(group))
            self.waves[-1].add(ordinal,stock,self.affinity_key(stock,self.settings))
            self.count+=1

    def appendleft(self, task):
        ordinal, stock = task
        group = self.group_key(stock, self.settings)
        if not self.waves or self.waves[0].group != group:
            self.waves.appendleft(_Wave(group))
        self.waves[0].add(ordinal, stock, self.affinity_key(stock, self.settings), front=True)
        self.count += 1

    def take(self, owner, affinity):
        wave = self.waves[0]
        selected, recent = None, -1
        for key, (worker, _protected, sequence) in affinity.items():
            if worker == owner and sequence > recent and key in wave.keys:
                selected, recent = key, sequence
        value = wave.pop(selected)
        self.count -= 1
        if not wave.items:
            self.waves.popleft()
        return value, recent >= 0


def _affinity_key(stock, settings):
    periods = stock.get('_monitor_periods', settings['frequencies'])
    if stock.get('_next_bar_priority') is True and '5m' in periods:
        return stock.get('market', 'a'), stock['code'], '5m'
    if len(periods) != 1:
        return None
    return stock.get('market', 'a'), stock['code'], periods[0]


def _priority_group(stock, settings):
    periods = stock.get('_monitor_periods', settings['frequencies'])
    # 调用者负责顺序（包括实时/重试波）。绝不跳过第一个不同的连续组以到达之前热的关键字。
    period_group = 'critical' if periods and all(p in {'5m', '30m'} for p in periods) else tuple(periods)
    return stock.get('holding') is True, stock.get('origin') == 'watchlist', stock.get('_next_bar_priority') is True, period_group


def _failed_result(stock, settings, reason):
    return {'code': stock['code'], 'market': stock.get('market', 'a'), 'name': stock['name'],
            'requested_frequencies':list(stock.get('_monitor_periods',settings['frequencies'])),
            'rows': [{'code': stock['code'], 'market': stock.get('market', 'a'),
                      'name': stock['name'], 'frequency': frequency, 'selected': [],
                      'recent_rejections': [], 'reason_counts': {}, 'data_errors': [reason]}
                     for frequency in stock.get('_monitor_periods', settings['frequencies'])]}


def _complete_task_timing(result, task, finished_at):
    """将扫描调用的总时长精确归因于一个物理周期。"""
    stock, settings = task['stock'], task['settings']
    periods = stock.get('_monitor_periods', settings['frequencies'])
    rows = result.get('rows', [])
    seconds = result.get('seconds')
    if (len(periods) != 1 or result.get('requested_frequencies') != list(periods)
            or len(rows) != 1 or not isinstance(rows[0], dict)
            or rows[0].get('frequency') != periods[0] or rows[0].get('code') != stock['code']
            or rows[0].get('market', 'a') != stock.get('market', 'a')
            or type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0
            or type(finished_at) not in (int, float) or not math.isfinite(finished_at) or finished_at <= 0):
        return
    row = rows[0]
    raw_timings, raw_timeline = row.get('timings_ms'), row.get('processing_timeline')
    if not isinstance(raw_timings, dict) or raw_timeline is not None and not isinstance(raw_timeline, dict):
        return
    timings = dict(raw_timings)
    primary = timings.get('total')
    if (type(primary) not in (int, float) or not math.isfinite(primary) or primary < 0
            or seconds * 1000 + 1 < primary):
        return
    # 任务持续时间四舍五入到毫秒；若仅靠四舍五入会使总时间更小，则保留更精确的原始持续时间。
    total = max(seconds * 1000, primary)
    timings.update(total=round(total, 2), primary_total=primary)
    components = [timings.get(key) for key in ('fetch', 'structure', 'validation', 'persistence')]
    if (all(type(value) in (int, float) and math.isfinite(value) and value >= 0 for value in components)
            and sum(components) <= total + 1):
        timings['coordination'] = round(max(0, total - sum(components)), 2)
    timeline = dict(raw_timeline or {})
    if 'calculation_finished_at' in timeline:
        timeline['primary_calculation_finished_at'] = timeline['calculation_finished_at']
    timeline.update(calculation_finished_at=finished_at, measurement_scope=TIMING_SCOPE)
    row.update(timings_ms=timings, processing_timeline=timeline)


def reusable_worker(connection):
    inputs = JobInputReader()
    try:
        while (message := connection.recv()) is not None:
            task = inputs.load(message)
            result = _scan_worker_symbol(task['stock'], task['settings'], task['contexts'],
                                         task['run_dir'], task['revision'], task['request'])
            _complete_task_timing(result, task, time.time())
            connection.send(store_reply(task, result, prefer_inline=True))
    except (EOFError, BrokenPipeError):
        pass
    finally:
        connection.close()


class ReusableWorkerPool:
    """顺序批次，独立任务参数，有限过程年龄。"""
    def __init__(self, revision, *, max_tasks=256, worker_target=reusable_worker, revision_reader=source_revision):
        if type(max_tasks) is not int or max_tasks < 1:
            raise ValueError('worker task limit must be positive')
        self.revision = revision
        self.max_tasks = max_tasks
        self.worker_target = worker_target
        self.revision_reader = revision_reader
        self.slots = []
        self.busy = False
        self.closed = False
        self._batch_lock = Lock()
        self.job = WindowsWorkerJob() if os.name == 'nt' else None
        self.started_processes = 0
        self.completed_tasks = 0
        self._affinity = OrderedDict()
        self._affinity_sequence = 0
        self.affinity_hits = 0
        self.preparation_worker = None

    def get_preparation_worker(self):
        if self.preparation_worker is None:
            from chanlun.screening.tail_preparation import PreparationWorker
            self.preparation_worker=PreparationWorker()
        return self.preparation_worker

    def _start(self):
        if self.revision_reader() != self.revision:
            raise RuntimeError('Screening source changed before worker initialization')
        context = multiprocessing.get_context('spawn')
        parent, child = context.Pipe()
        process = context.Process(target=self.worker_target, args=(child,))
        slot = {'process': process, 'connection': parent, 'stock': None,
                'started': 0.0, 'stopped': False, 'tasks': 0, 'affinity_id': uuid4().hex}
        try:
            process.start()
            child.close()
            if self.job is not None:
                slot['power_policy'] = self.job.assign(process)
        except BaseException:
            child.close()
            if process.pid is not None:
                try:
                    _stop_worker(slot)
                except BaseException:
                    self.closed = True
                    self.slots.append(slot)
                    raise
            else:
                parent.close()
            raise
        self.started_processes += 1
        return slot

    def _discard(self, slot):
        try:
            _stop_worker(slot)
        except BaseException:
            # 未知子进程存活状态无效化整个可重用的池。
            # 其 Windows 工作在任何替代方案启动前已停用。
            self.closed = True
            raise
        self._forget(slot)

    def _forget(self, slot):
        self.slots.remove(slot)
        for key, value in list(self._affinity.items()):
            if value[0] == slot['affinity_id']:
                del self._affinity[key]

    def release_one_idle(self, keep):
        """内存承压时每次释放一个闲置进程，最近服务过持仓的进程最后释放。"""
        if not self._batch_lock.acquire(blocking=False):
            return
        try:
            if (self.closed or self.busy or len(self.slots) <= keep
                    or any(slot['stock'] is not None for slot in self.slots)):
                return
            holdings = {owner: sequence for owner, held, sequence in self._affinity.values() if held}
            victim = min(self.slots, key=lambda slot: holdings.get(slot['affinity_id'], -1))
            self._discard(victim)
        finally:
            self._batch_lock.release()

    def _remember(self, slot, stock, settings):
        key = _affinity_key(stock, settings)
        if key is None or slot not in self.slots:
            return
        self._affinity_sequence += 1
        protected = (stock.get('holding') is True and key[2] in {'5m', '30m'}
                     or stock.get('_next_bar_priority') is True and key[2] == '5m')
        self._affinity.pop(key, None)
        self._affinity[key] = (slot['affinity_id'], protected, self._affinity_sequence)
        local = [k for k, value in self._affinity.items() if value[0] == slot['affinity_id']]
        while len(local) > MAX_SLOT_AFFINITY_KEYS:
            victim = next((k for k in local if not self._affinity[k][1]), local[0])
            del self._affinity[victim]
            local.remove(victim)
        while len(self._affinity) > MAX_AFFINITY_KEYS:
            victim = next((k for k, value in self._affinity.items() if not value[1]), next(iter(self._affinity)))
            del self._affinity[victim]

    def _take_pending(self, pending, slot, settings):
        value, reused = pending.take(slot['affinity_id'], self._affinity)
        if reused:
            self.affinity_hits += 1
        return value

    def snapshot(self):
        return {'started_processes': self.started_processes, 'completed_tasks': self.completed_tasks,
                'pool_closed': self.closed, 'pool_busy': self.busy,
                'affinity_hits': self.affinity_hits, 'affinity_keys': len(self._affinity),
                'worker_power_policies': {str(s['process'].pid):s.get('power_policy')
                                          for s in self.slots if s['process'].is_alive()},
                'worker_pids': [s['process'].pid for s in self.slots if s['process'].is_alive()]}

    def scan(self, stocks, settings, contexts, run_dir, workers, revision, *, request,
             timeout_seconds=SYMBOL_TIMEOUT_SECONDS, capacity_callback=None, ready_source=None, stop_source=None):
        if not self._batch_lock.acquire(blocking=False):
            raise RuntimeError('Worker pool is already serving a batch')
        try:
            if self.closed:
                raise RuntimeError('Worker pool is closed')
            self.busy = True
            yield from self._scan(stocks, settings, contexts, run_dir, workers, revision,
                                 request=request, timeout_seconds=timeout_seconds,
                                 capacity_callback=capacity_callback,ready_source=ready_source,stop_source=stop_source)
        finally:
            try:
                if self.closed:
                    self._close_pool()
            finally:
                self.busy = False
                self._batch_lock.release()

    def _scan(self, stocks, settings, contexts, run_dir, workers, revision, *, request,
              timeout_seconds, capacity_callback,ready_source=None,stop_source=None):
        if revision != self.revision or self.revision_reader() != self.revision:
            raise RuntimeError('Worker pool source revision is stale')
        if type(workers) is not int or workers < 1:
            raise ValueError('worker count must be positive')
        run_dir = Path(run_dir)
        if (run_dir / 'cancel').exists() or time_budget_expired(request) or not stocks:
            return
        inputs = None if ready_source is not None else store_job(stocks, settings, contexts, run_dir, revision, request)
        pending = PendingTasks([] if ready_source is not None else stocks, settings, group_key=_priority_group, affinity_key=_affinity_key)
        from .markets import expired_foreign_symbols
        older, deadline = (expired_foreign_symbols(stocks, settings, contexts, request, time.time())
                           if ready_source is not None else (set(), 0))
        closed_market = PendingTasks([], settings, group_key=_priority_group, affinity_key=_affinity_key)
        closing_rechecks = PendingTasks([], settings, group_key=_priority_group, affinity_key=_affinity_key)
        scheduled = request.get('scheduled_cutoff') if ready_source is not None else None

        def queue_for(stock):
            if older and (stock.get('market', 'a'), stock['code'],
                          tuple(stock.get('_monitor_periods', settings['frequencies']))) in older:
                return closed_market
            if scheduled is not None and stock.get('_screened_close_5m') == scheduled:
                return closing_rechecks
            return pending

        references={}
        published=0
        source_done=ready_source is None
        cleanup_pending = []
        priority_draining = False
        try:
            for slot in list(self.slots):
                if not slot['process'].is_alive() or slot['tasks'] >= self.max_tasks:
                    self._discard(slot)
            while len(self.slots) > workers:
                self._discard(self.slots[-1])
            while True:
                if (run_dir.parent / 'worker_stop.json').exists():
                    (run_dir / 'cancel').touch()
                    return
                if (run_dir / 'cancel').exists() or time_budget_expired(request):
                    return
                from chanlun.screening.worker_transport import read_handoff
                try:
                    handoff = read_handoff(run_dir, request, revision)
                except (OSError, ValueError, TypeError, KeyError):
                    (run_dir / 'cancel').touch()
                    return
                if handoff is not None:
                    priority_draining = True
                    if stop_source is not None:
                        stop_source()
                    yield from self._drain_priority(handoff, settings, contexts, run_dir,
                                                    request, cleanup_pending)
                    return
                if ready_source is not None and not source_done:
                    arrivals,source_done=ready_source()
                    for group in arrivals:
                        reference=store_job(group,settings,contexts,run_dir,revision,request)
                        additions = {}
                        for offset,stock in enumerate(group):
                            references[published]=(reference,offset)
                            additions.setdefault(queue_for(stock), []).append((published, stock))
                            published += 1
                        for queue, items in additions.items():
                            queue.extend(items)
                if self.revision_reader() != self.revision:
                    raise RuntimeError('Screening source changed during a reusable batch')
                if (run_dir / 'cancel').exists() or time_budget_expired(request):
                    return
                target = workers
                pressure = {'limit': workers}
                maintenance_paused = False
                if request.get('compute_budget'):
                    from .compute_capacity import update_resource_budget,task_capacity,is_monitor_work
                    monitor=is_monitor_work(request)
                    maintenance = request.get('background_maintenance') is True
                    discovery = request.get('intraday_discovery') is True
                    pressure=update_resource_budget(request['compute_budget'], monitor=monitor or maintenance or discovery,
                        screening_run=request.get('run_id'), discovery_for=request.get('concurrent_screening_run') if discovery else None)
                    target=min(workers,task_capacity(request,pressure))
                    maintenance_paused = maintenance and pressure['limit'] > 0 and pressure.get('background_until',0) > time.time()
                    if maintenance_paused:
                        target = 0
                    elif discovery and pressure['limit'] > 0 and target == 0:
                        maintenance_paused = True
                if target==0 and not maintenance_paused:
                    # 等待中的子进程仍占用 RAM。在停用它们之前重新排队未发布的任务，以便零预算可以恢复。
                    for slot in list(reversed(self.slots)):
                        if slot['stock'] is not None:
                            queue_for(slot['stock']).appendleft((slot['ordinal'],slot['stock']))
                        self._discard(slot)
                # 一个短期监控预留更改准入，而非内存压力。在有空余时，保持已启动的空闲子进程，因此每分钟边界不会丢弃它们的导入、提供者连接设置和有上限的CL缓存。
                available,reserve=pressure.get('available_mb'),pressure.get('reserve_mb')
                memory_safe=(type(available) in (int,float) and type(reserve) in (int,float)
                             and available>=reserve+512)
                idle_limit=(min(workers,pressure['limit']) if memory_safe and target
                            and not request.get('concurrent_screening_run') else target)
                # 独立轮巡只因监听租约暂让时，留下少量空闲进程；空闲进程不持有计算名额。
                if (memory_safe and not target and request.get('intraday_discovery') and pressure['limit'] > 0
                        and not request.get('concurrent_screening_run')
                        and pressure.get('background_until', 0) <= time.time()):
                    idle_limit = min(2, workers, pressure['limit'])
                for slot in list(reversed(self.slots)):
                    if slot['stock'] is None and len(self.slots)>idle_limit:
                        self._discard(slot)
                busy=sum(slot['stock'] is not None for slot in self.slots)
                older_busy = bool(older) and any(slot['stock'] is not None and queue_for(slot['stock']) is closed_market
                                                  for slot in self.slots)
                if capacity_callback:
                    capacity_callback(max(target,busy),{**pressure,'waiting':target==0})
                for index in range(target):
                    # 已经就绪的同收盘复查可以用空闲名额，新到的未覆盖股票优先。
                    queue = pending or closing_rechecks
                    if closed_market and (time.time() >= deadline
                            or not queue and (source_done or not older_busy and busy + 1 < target)):
                        # 可以保留一条备用通道，以便为旧版本的用户提供服务。同时，当新的输入数据到来时，仍可以使用剩余的容量。
                        queue = closed_market
                    if (busy>=target or not queue or (run_dir / 'priority_handoff.json').exists()
                            or (run_dir / 'cancel').exists() or (run_dir.parent / 'worker_stop.json').exists()
                            or time_budget_expired(request)):
                        break
                    slot = self.slots[index] if index < len(self.slots) else None
                    if slot is not None and slot['stock'] is not None:
                        continue
                    if slot is not None and (not slot['process'].is_alive() or slot['tasks'] >= self.max_tasks):
                        self._discard(slot)
                        slot = self._start()
                        self.slots.insert(index, slot)
                    if slot is None:
                        slot = self._start()
                        self.slots.append(slot)
                    if ((run_dir / 'priority_handoff.json').exists() or (run_dir / 'cancel').exists()
                            or (run_dir.parent / 'worker_stop.json').exists() or time_budget_expired(request)):
                        break
                    ordinal, stock = self._take_pending(queue, slot, settings)
                    task_inputs,task_index=references[ordinal] if ready_source is not None else (inputs,ordinal)
                    ticket = f'{uuid4().hex}_{ordinal}'
                    task = bounded_message({'ticket': ticket, 'index': task_index,
                                            'inputs': task_inputs, 'revision': revision})
                    slot.update(stock=stock, ordinal=ordinal, ticket=ticket, started=time.monotonic())
                    older_busy |= queue is closed_market
                    busy+=1
                    try:
                        slot['connection'].send(task)
                    except (OSError, EOFError, ValueError):
                        self._discard(slot)
                        self.completed_tasks += 1
                        yield _failed_result(stock, settings, 'ENGINE_ERROR'), [
                            s['stock']['code'] for s in self.slots if s['stock'] is not None]
                        continue
                if ((run_dir / 'priority_handoff.json').exists() or (run_dir / 'cancel').exists()
                        or (run_dir.parent / 'worker_stop.json').exists() or time_budget_expired(request)):
                    continue
                active = [slot for slot in self.slots if slot['stock'] is not None]
                if not active:
                    if not pending and not closing_rechecks and not closed_market and source_done:
                        return
                    time.sleep(1 if maintenance_paused else .2)
                    yield None, []
                    continue
                ready = wait_connections([slot['connection'] for slot in active],
                    timeout=min(.2 if request.get('compute_budget') else 2, timeout_seconds))
                if self.revision_reader() != self.revision:
                    raise RuntimeError('Screening source changed before committing a worker result')
                if (run_dir / 'priority_handoff.json').exists():
                    # 意图可能在普通IPC等待期间到达。重新进入严格交接路径并在接受回复或填充槽位前完成；失败的回复将被标记为停用。
                    continue
                now = time.monotonic()
                for slot in active:
                    result, failed = None, False
                    accepted_reply = None
                    stock = slot['stock']
                    if slot['connection'] in ready:
                        try:
                            result, accepted_reply = self._read_slot_reply(slot, settings, run_dir)
                        except (EOFError, OSError, KeyError, TypeError, ValueError, AttributeError):
                            result, failed = None, True
                    timed_out = now - slot['started'] >= timeout_seconds
                    if result is None and (failed or timed_out or not slot['process'].is_alive()):
                        reason = 'WORKER_TIMEOUT' if timed_out else 'ENGINE_ERROR'
                        result = _failed_result(stock, settings, reason)
                        self._discard(slot)
                    if result is not None:
                        slot['stock'] = None
                        slot['tasks'] += 1
                        if accepted_reply is not None:
                            self._remember(slot, stock, settings)
                        self.completed_tasks += 1
                        yield result, [s['stock']['code'] for s in self.slots if s['stock'] is not None]
                        if accepted_reply is not None and not discard_reply(*accepted_reply, run_dir):
                            cleanup_pending.append(accepted_reply)
                yield None, [s['stock']['code'] for s in self.slots if s['stock'] is not None]
        finally:
            # 被取消或遗弃的生成器可能仍有一些正在进行的本地调用。只有completed/idle进程能够进入下一阶段操作。
            if priority_draining:
                (run_dir / 'cancel').touch()
                self._retire_parallel([slot for slot in self.slots if slot['stock'] is not None])
            else:
                for slot in list(self.slots):
                    if slot['stock'] is not None:
                        self._discard(slot)
            for reference in cleanup_pending:
                discard_reply(*reference, run_dir)

    @staticmethod
    def _read_slot_reply(slot, settings, run_dir):
        stock = slot['stock']
        message = slot['connection'].recv()
        result = read_reply(message, slot['ticket'], run_dir)
        if result.get('code') != stock['code'] or result.get('market', 'a') != stock.get('market', 'a'):
            raise ValueError('Worker response belongs to another symbol')
        if not isinstance(result.get('rows'), list):
            raise ValueError('Worker response has no period records')
        periods = stock.get('_monitor_periods', settings['frequencies'])
        if any(row.get('code') != stock['code']
               or row.get('market', 'a') != stock.get('market', 'a')
               or row.get('frequency') not in periods for row in result['rows']):
            raise ValueError('Worker period record belongs to another request')
        return result, (message, slot['ticket'])

    def _drain_priority(self, handoff, settings, contexts, run_dir, request, cleanup_pending):
        from chanlun.screening.worker_transport import MAX_GRACE_SECONDS, read_handoff
        deadline = time.monotonic() + max(0, min(MAX_GRACE_SECONDS,
            handoff['requested_at'] + MAX_GRACE_SECONDS - time.time()))

        def allowed():
            if ((run_dir / 'cancel').exists() or (run_dir.parent / 'worker_stop.json').exists()
                    or time_budget_expired(request)):
                return False
            if self.revision_reader() != self.revision:
                raise RuntimeError('Screening source changed during priority handoff')
            try:
                return read_handoff(run_dir, request, self.revision) == handoff
            except (OSError, ValueError, TypeError, KeyError):
                return False

        active = [slot for slot in self.slots if slot['stock'] is not None]
        if not active:
            return
        ready = []
        while allowed():
            remaining = max(0, deadline - time.monotonic())
            ready = wait_connections([slot['connection'] for slot in active], timeout=min(.025, remaining))
            if ready or remaining <= 0:
                break
        # 此路径中没有新的任务或准备工作需要处理。
        for slot in active:
            if slot['connection'] not in ready or not allowed():
                continue
            stock = slot['stock']
            try:
                result, accepted = self._read_slot_reply(slot, settings, run_dir)
            except (EOFError, OSError, KeyError, TypeError, ValueError, AttributeError):
                continue  # 无效/不完整的任务保持未提交并被停用。
            rows = result['rows']
            periods = stock.get('_monitor_periods', settings['frequencies'])
            complete = (not result.get('error') and len(rows) == len(periods)
                and {row['frequency'] for row in rows} == set(periods)
                and all(not row.get('error') and not row.get('data_errors')
                    and not row.get('consolidation_error') and not row.get('consolidation_rejections')
                    and type(row.get('source_closed_at')) is int
                    and (stock.get('market', 'a') != 'a'
                         or row['source_closed_at'] == contexts.get(row['frequency'], {}).get('cutoff'))
                    for row in rows))
            if not complete or not allowed():
                continue
            slot['stock'] = None
            slot['tasks'] += 1
            self._remember(slot, stock, settings)
            self.completed_tasks += 1
            yield result, [s['stock']['code'] for s in self.slots if s['stock'] is not None]
            if not discard_reply(*accepted, run_dir):
                cleanup_pending.append(accepted)

    def _retire_parallel(self, slots):
        """终止仅属于自己的忙碌子进程，带有共享的有界退出检查。"""
        failure = None
        try:
            for slot in slots:
                try:
                    slot['connection'].close()
                    if slot['process'].is_alive():
                        slot['process'].terminate()
                except (OSError, ValueError) as exc:
                    failure = exc
            deadline = time.monotonic() + 2
            for slot in slots:
                slot['process'].join(timeout=max(0, deadline - time.monotonic()))
            remaining = [slot for slot in slots if slot['process'].is_alive()]
            for slot in remaining:
                try:
                    slot['process'].kill()
                except (OSError, ValueError) as exc:
                    failure = exc
            deadline = time.monotonic() + 1
            for slot in remaining:
                slot['process'].join(timeout=max(0, deadline - time.monotonic()))
            for slot in slots:
                if slot['process'].is_alive():
                    raise RuntimeError('Priority handoff could not confirm child exit') from failure
                slot['process'].close()
                self._forget(slot)
            if failure is not None:
                raise RuntimeError('Priority handoff child cleanup failed') from failure
        except BaseException:
            self.closed = True
            raise

    def close(self):
        if not self._batch_lock.acquire(blocking=False):
            raise RuntimeError('Worker pool is already serving a batch')
        try:
            self._close_pool()
        finally:
            self._batch_lock.release()

    def _close_pool(self):
        self.closed = True
        if self.preparation_worker is not None:
            self.preparation_worker.close()
        # 关闭这个未被子进程继承的作业句柄，可终止无法通过单独进程句柄结束的子进程。允许宿主新建进程池前，还须逐一回收并核验所有子进程。
        if self.job is not None:
            self.job.close()
        failure = None
        for slot in list(self.slots):
            try:
                _stop_worker(slot)
            except Exception as exc:
                failure = exc
            else:
                self._forget(slot)
        if self.slots:
            raise RuntimeError('Worker pool shutdown could not confirm every child exited') from failure
