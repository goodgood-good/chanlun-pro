"""按持仓优先级、等待时间和各自的收盘时刻分配 5m 与 30m 监听任务。"""
from collections import defaultdict, deque
import math


from chanlun.screening import SCREENING_PERIODS


SERVICE_SECONDS = 60


def live_batch_waves(plan, maximum=4):
    """持续向工作进程派发任务，同时把排队的计算量限制在当前实时执行窗口内。

    那些已经逾期处理的任务队列，需要的是处理能力，而不是每次都有新的工作线程来运行。
    “持仓”优先权以及现有的实时切片仍然影响着紧急任务的执行。
    """
    costs = plan.get('period_costs', {})
    live = [(key, frequency) for key, frequencies in plan['periods'].items()
            if key in plan.get('recent', ()) for frequency in frequencies]
    measured = [costs.get(frequency, {}).get('seconds', 0) for _, frequency in live]
    measured = [value for value in measured
                if type(value) in (int, float) and math.isfinite(value) and value > 0]
    return min(maximum, max(1, int(30 / max(measured)))) if measured else maximum




def task_deadline(state, key, frequency, target, now):
    """保持逾期工作不变，即使新的市场K线替代了其目标。"""
    interval = int(frequency[:-1]) * 60
    period_key = f'{key}:{frequency}'
    saved = state.get('monitor_pending_deadlines', {}).get(period_key, {})
    if type(saved.get('deadline')) in (int, float):
        return saved['deadline']
    check = state.get('selection_checks', {}).get(period_key, {})
    due = target if type(target) is int else now
    previous = check.get('cutoff')
    if type(previous) is int and previous < due:
        due = min(due, previous + interval)
    # 一根长蜡烛并不能成为延迟其新信号持续时间的理由。所有车道都应在一分钟之内完成服务。
    return due + SERVICE_SECONDS


def remember_pending(state, periods, targets, revision, now):
    """首先，要维持最初的录取年龄，而不考虑market/proof内容的影响。"""
    seed = state.get('seed') or {}
    saved = state.setdefault('monitor_pending_deadlines', {})
    changed = False
    pool = set(seed.get('codes', []))
    enabled = set(seed.get('settings', {}).get('frequencies', []))
    bound_periods = {f"{plan['market']}:{plan['code']}:{plan['frequency']}"
                     for plan in state.get('holding_risk_plans', {}).values() if plan.get('active')}
    for period_key, record in list(saved.items()):
        key, frequency = period_key.rsplit(':', 1)
        bound = period_key in bound_periods
        check = state.get('selection_checks', {}).get(period_key, {})
        completed = (check.get('revision') == revision and check.get('error') is False
                     and type(check.get('cutoff')) is int and type(record.get('target')) is int
                     and check['cutoff'] >= record['target'])
        if (key not in pool or frequency not in enabled and not bound
                or record.get('seed') != seed.get('run_id') or record.get('revision') != revision or completed):
            del saved[period_key]
            changed = True
    for key, frequencies in periods.items():
        for frequency in frequencies:
            period_key = f'{key}:{frequency}'
            if period_key not in saved:
                target = targets.get(period_key)
                deadline = task_deadline(state, key, frequency, target, now)
                saved[period_key] = {'seed': seed.get('run_id'), 'revision': revision,
                                     'target': target, 'first_pending_at': now, 'deadline': deadline}
                changed = True
    return changed


def record_costs(state, periods):
    """仅使用成功提交的工作进程实测耗时，不能按 K 线数量推算。"""
    from chanlun.screening.worker_transport import TIMING_SCOPE
    costs = state.setdefault('monitor_period_costs', {})
    for period in periods:
        timeline = period.get('processing_timeline', {})
        if not isinstance(timeline, dict):
            continue
        if timeline.get('measurement_scope') not in (None, TIMING_SCOPE):
            continue
        complete = timeline.get('measurement_scope') == TIMING_SCOPE
        if complete:
            timings = period.get('timings_ms')
            if not isinstance(timings, dict):
                continue
            total = timings.get('total')
            if type(total) not in (int, float) or not math.isfinite(total) or not 0 < total <= 180000:
                continue
            sample = total / 1000
        else:
            start, finish = timeline.get('calculation_started_at'), timeline.get('calculation_finished_at')
            if (type(start) not in (int, float) or type(finish) not in (int, float)
                    or not math.isfinite(start) or not math.isfinite(finish) or not 0 < finish-start <= 180):
                continue
            sample = finish - start
        frequency = period.get('frequency')
        if frequency not in SCREENING_PERIODS:
            continue
        previous = costs.get(frequency, {})
        if previous.get('measurement_scope') == TIMING_SCOPE and not complete:
            continue
        if complete and previous.get('measurement_scope') != TIMING_SCOPE:
            previous = {}
        costs[frequency] = {'seconds': round(.8*previous['seconds']+.2*sample, 6)
                           if previous.get('samples') else sample,
                           'samples': min(100000, previous.get('samples', 0)+1),
                           **({'measurement_scope': TIMING_SCOPE} if complete else {})}


def service_pressure(state, periods, targets, recent, now, capacity, *, recurring_keys=None):
    """估算重复需求与未到期的收盘工作分开处理。"""
    costs = state.get('monitor_period_costs', {})
    recurring_keys = recent if recurring_keys is None else recurring_keys
    recurring, due_work, oldest = 0., 0., 0.
    from .monitor_scope import MonitorPeriods
    schedule = MonitorPeriods(state)
    for key in recent:
        for frequency in schedule.enabled(key) if key in recurring_keys else ():
            seconds = costs.get(frequency, {}).get('seconds', .25)
            cadence = int(frequency[:-1]) * 60
            recurring += seconds / cadence
        for frequency in periods.get(key, []):
            deadline = task_deadline(state, key, frequency, targets.get(f'{key}:{frequency}'), now)
            remaining = max(15., deadline-now)
            due_work += costs.get(frequency, {}).get('seconds', .25) / remaining
            queued_at = state.get('monitor_pending_deadlines', {}).get(f'{key}:{frequency}', {}).get('first_pending_at', now)
            oldest = max(oldest, now-queued_at)
    required = math.ceil(max(recurring*1.1, due_work))
    normal = min((3*capacity+3)//4, max(0, capacity-1))
    # 测量或展示的等待必须在扩展租约之前。
    measured = any(value.get('samples', 0) for value in costs.values())
    ready = bool(recent and (measured or oldest >= SERVICE_SECONDS/2))
    boost = ready and required > normal
    return {'overdue_pressure': boost, 'boost_ready': ready, 'required_workers': required,
            'recurring_worker_seconds': round(recurring, 3),
            'deadline_worker_seconds': round(due_work, 3), 'oldest_wait_seconds': round(max(0, oldest), 3)}


def _critical_period(queues, cursor):
    available = [frequency for frequency in SCREENING_PERIODS if queues.get(frequency)]
    return min(available, key=lambda frequency: (
        queues[frequency][0]['priority'][:4],
        frequency != SCREENING_PERIODS[cursor % len(SCREENING_PERIODS)],
        queues[frequency][0]['priority'][4:])) if available else None


def _holding_task(tasks, state, cursor):
    def order(task):
        key = f"{task['key']}:{task['frequency']}"
        pending = state.get('monitor_pending_deadlines', {}).get(key, {})
        attempt = state.get('attempted_monitor_periods', {}).get(key, {})
        attempted = attempt.get('scheduled_at', 0) if attempt.get('revision') == pending.get('revision') else 0
        return (task['priority'][:4], attempted, task['frequency'] != SCREENING_PERIODS[cursor % 2], task['priority'][4:])
    return min(tasks, key=order)


def plan_batch(symbols, periods, *, state, targets, urgent, urgent_periods=None,
               limit, cursor, now, excluded=(), critical_cursor=None):
    """每个标的每轮派一个周期，按截止时刻与轮转顺序照顾两个周期。"""
    queues = defaultdict(list)
    holding_tasks = defaultdict(list)
    held = set(state.get('holding_symbols', []))
    notification_periods = set(state.get('notification_priority_periods', ()))
    for symbol in symbols:
        key = f"{symbol.get('market', 'a')}:{symbol['code']}"
        requested = (urgent_periods or {}).get(key)
        for frequency in periods.get(key, []):
            deadline = task_deadline(state, key, frequency, targets.get(f'{key}:{frequency}'), now)
            urgent_task = key in urgent and (not requested or frequency in requested)
            priority = (key not in held, not urgent_task, symbol.get('origin') != 'watchlist',
                        deadline, f'{key}:{frequency}' not in notification_periods,
                        state.get('attempted_cutoffs', {}).get(key, 0), key, frequency)
            task = {'symbol': symbol, 'key': key, 'frequency': frequency,
                    'lane': 'critical', 'deadline': deadline, 'priority': priority}
            if key in held:
                holding_tasks[key].append(task)
            else:
                queues[frequency].append(task)
    queues = {lane: deque(sorted(rows, key=lambda row: row['priority'])) for lane, rows in queues.items()}
    selected, used = [], set(excluded)
    critical_cursor = state.get('monitor_critical_cursor', 0) if critical_cursor is None else critical_cursor
    holdings = [_holding_task(tasks, state, critical_cursor)
                for key, tasks in holding_tasks.items() if key not in used]
    for task in sorted(holdings, key=lambda task: task['priority'])[:max(0, limit)]:
        selected.append(task)
        used.add(task['key'])
        critical_cursor += task['lane'] == 'critical'
    remaining = max(0, limit-len(selected))
    for _ in range(remaining):
        for queue in queues.values():
            while queue and queue[0]['key'] in used:
                queue.popleft()
        frequency = _critical_period(queues, critical_cursor)
        if frequency is None:
            break
        task = queues[frequency].popleft()
        selected.append(task)
        used.add(task['key'])
        critical_cursor += 1
        cursor = (cursor + 1) % len(SCREENING_PERIODS)
    return selected, cursor
