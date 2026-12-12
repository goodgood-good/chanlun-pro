"""修复监听记录的状态，不据此生成交易结论。"""


def prune_diagnostics(state):
    seed = state.get('seed')
    if not seed or 'codes' not in seed:
        return False
    pool = set(seed['codes'])
    changed = False
    waiting=state.get('source_waiting_periods',{})
    current={key:value for key,value in waiting.items() if key.rsplit(':',1)[0] in pool}
    if current!=waiting:
        state['source_waiting_periods']=current
        changed=True
    previous=state.get('priority_slice_yields',{})
    current={key:value for key,value in previous.items() if key.rsplit(':',1)[0] in pool}
    if current!=previous:
        state['priority_slice_yields']=current
        changed=True
    previous=state.get('live_priority_rescues',{})
    current={key:value for key,value in previous.items() if key in pool}
    if current!=previous:
        state['live_priority_rescues']=current
        changed=True
    for field in ('errors', 'schedule_errors'):
        previous = state.get(field, [])
        current = [row for row in previous
                   if f"{row.get('market', 'a')}:{row.get('code')}" in pool]
        if current != previous:
            state[field] = current
            changed = True
    if (not state.get('errors') and state.get('last_error') == '部分标的行情或计算异常，请查看问题列表'):
        state['last_error'] = ''
        changed = True
    return changed


def recover_warning_rechecks(state, clear_retries):
    """给遗留的停用项一个检查，使用修复后的生命周期。

    这是一个具有版本控制的、有针对性的请求。它无法在每个轮询时重置失败时钟的重试次数，也无法强制对整个选择池进行“重新排序”。
    """
    if state.get('warning_recovery_version', 0) >= 1:
        return False
    state['warning_recovery_version'] = 1
    pool = set((state.get('seed') or {}).get('codes', []))
    requested = False
    for item in state.get('unverified_signals', {}).values():
        key = f"{item.get('market', 'a')}:{item.get('code')}"
        if key not in pool or item.get('signal_type') not in {'native_point_preview', 'consolidation_divergence'}:
            continue
        frequency = item.get('frequency')
        if frequency not in {'5m', '30m'}:
            continue
        clear_retries(state, key, {frequency})
        periods = state.setdefault('deferred_monitor_periods', {}).setdefault(key, [])
        if frequency not in periods:
            periods.append(frequency)
        requested = True
    if requested:
        state['next_check_at'] = 0
    return True


def basis_change_exit(previous, assessment, run_id, stamp):
    """结束跟踪一个过时的价格基础；保留其原始证据。

    仅经验证的生命周期评估方可走此路径。此记录为数据修订，而非市场无效，且 never 授权交付。
    """
    if assessment.get('state') != 'pending' or assessment.get('reason_code') != 'PRICE_BASIS_CHANGED':
        return None
    return {**previous, 'stage': 'left', 'change': 'left',
            'exit_reasons': ['PRICE_BASIS_CHANGED'], 'warning_assessment': assessment,
            'recorded_at': stamp, 'state_changed_at': stamp, 'run_id': run_id,
            'external_notifications': False, 'notification_suppressed_reason': 'PRICE_BASIS_CHANGED'}


def notification_priority_periods(state, *, now=None):
    """按当前启用的信号排序相同截止时间的任务；从不跳过任务。"""
    from .notification_policy import point_notification_decision, trade_notification_rejection
    from chanlun.screening import enabled
    if state.get('dingtalk_enabled') is False:
        return []
    holdings = set(state.get('holding_symbols', [])) if state.get('holding_source_current') is True else None
    policy = enabled((state.get('seed') or {}).get('settings', {}))
    periods = set()
    for item in state.get('signals', {}).values():
        # 将一个新的检查任务排在调度时钟的合适位置。后续的交付将基于记录的事件以及实际的偏好窗口来进行。
        notice = item if now is None else {**item, 'recorded_at': now}
        if (item.get('stage') not in {'approaching', 'warning', 'confirmed'} or not item.get('point_type')
                or point_notification_decision(state, notice, holdings) != 'allow'):
            continue
        if not trade_notification_rejection(item, policy_enabled=policy):
            periods.add(f"{item.get('market', 'a')}:{item['code']}:{item['frequency']}")
    return sorted(periods)


def warning_recheck_symbols(state):
    deferred = state.get('deferred_monitor_periods', {})
    urgent = {f"{item.get('market', 'a')}:{item['code']}"
            for item in state.get('unverified_signals', {}).values()
            if item.get('frequency') in deferred.get(f"{item.get('market', 'a')}:{item['code']}", ())}
    pool = set((state.get('seed') or {}).get('codes', []))
    for item in state.get('unverified_signals', {}).values():
        key, frequency = f"{item.get('market', 'a')}:{item.get('code')}", item.get('frequency')
        retry = state.get('retry_symbols', {}).get(key, {})
        if retry.get('by_period'):
            retry = retry['by_period'].get(frequency, {})
        elif frequency not in retry.get('periods', [frequency]):
            continue
        failures = retry.get('failures', 0)
        if key in pool and type(failures) is int and failures > 0:
            # Scheduling 仍保留重试截止时间和上限。仅优先恢复已未验证的证据，不重置它们。
            urgent.add(key)
    return urgent
