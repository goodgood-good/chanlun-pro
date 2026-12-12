"""核验后将选股结果增量交接给监听，正式成员范围以已完成批次为准。"""
from concurrent.futures import ThreadPoolExecutor
import math
import threading


class CommittedReader:
    """一个有上限的飞行中证明读取；轮询从未等待文件/回放I/O。"""
    def __init__(self, wake):
        self._wake = wake
        self._lock = threading.Lock()
        self._executor = None
        self._future = None
        self._key = None
        self._closed = False

    def read(self, key, callback):
        with self._lock:
            if self._closed:
                return None
            if self._future is not None:
                if not self._future.done():
                    return None
                # 最后一个关键字段是已分配的使用次数。连续使用次数增加的情况下，仍有可能消耗掉较旧且仍未被使用的前缀；此时，
                # 只有该前缀的run/revision/cursor/control代需要匹配。
                if self._key is not None and self._key[:-1] == key[:-1]:
                    try:
                        return self._future.result()
                    finally:
                        # 即使“游标”尚未移动，空读操作以及异常情况仍然可以被重试。
                        self._key = None
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='monitor-screening-proof')
            self._key = key
            self._future = self._executor.submit(callback)
            self._future.add_done_callback(lambda _: self._wake())
            return None

    def invalidate(self):
        with self._lock:
            self._key = None

    def close(self):
        with self._lock:
            self._closed = True
            self._key = None
            if self._future is not None:
                self._future.cancel()
            if self._executor is not None:
                self._executor.shutdown(wait=False, cancel_futures=True)
                self._executor = None

    def resume(self):
        with self._lock:
            self._closed = False


def audited_rows(result, *, match_cutoff=False):
    """只交接行情、截止时刻和回放证据均通过核验的候选。"""
    processed = {(s.get('market', 'a'), s['code']) for s in result.get('processed_symbols', [])}
    failed = {(e.get('market', 'a'), e['code'], e.get('frequency')) for e in result.get('errors', [])}
    verified = {(p.get('market', 'a'), p['code'], p.get('frequency')): p['source_closed_at']
                for p in result.get('verified_periods', [])
                if type(p.get('source_closed_at')) is int}
    from chanlun.screening.center_evidence import is_point_preview, PREVIEW_AUDIT
    from chanlun.screening import POLICY, SCREENING_PERIODS
    from chanlun.screening.interval_evidence import ARCHIVED_POLICY, PENDING
    for row in [*result.get('selected', []), *result.get('observations', [])]:
        identity = (row.get('market', 'a'), row['code'])
        period = (*identity, row.get('frequency'))
        point = row.get('point') or {}
        preview = is_point_preview(point)
        expected_reasons = ['NOT_CONFIRMED'] if preview else []
        if result.get('settings', {}).get('timeframe_policy') == POLICY and row.get('timeframe_policy') != POLICY:
            continue
        if row.get('timeframe_policy') == ARCHIVED_POLICY and (row.get('nested_confirmation') or {}).get('state') == 'waiting':
            expected_reasons.append(PENDING)
        if row.get('timeframe_policy') == POLICY and (
                row.get('frequency') not in SCREENING_PERIODS or row.get('operating_role') != 'independent'
                or row.get('selection_status') != 'confirmed' or row.get('nested_confirmation') is not None
                or row.get('selection_available_at') != point.get('available_at')):
            continue
        if (identity not in processed or period not in verified
                or match_cutoff and row.get('source_closed_at') != verified[period]
                or period in failed or (*identity, None) in failed
                or row.get('evidence_verified') is not True or not row.get('evidence')
                or row.get('reasons') != expected_reasons or not row.get('audit')
                or any(value is not True for value in row['audit'].values())
                or preview and not all(row['audit'].get(key) is True for key in PREVIEW_AUDIT)
                or not preview and point.get('status') != 'confirmed'):
            continue
        yield row


def audited_members(result, *, buy_evidence=None, discovery=False):
    from chanlun.screening.cache import REPLAY_CHECKS
    from chanlun import screening as timeframe_policy
    from .screening_pool_recovery import confirmed_pool_buy, merge_buy_proofs, pool_proof
    members, periods = {}, {}
    for row in audited_rows(result, match_cutoff=discovery):
        if discovery and (row.get('frequency') not in timeframe_policy.SCREENING_PERIODS
                or row.get('timeframe_policy') != timeframe_policy.POLICY or row.get('operating_role') != 'independent'
                or row['point'].get('formal_point_issued') is not True or row.get('market', 'a') != 'a'
                or row.get('selection_available_at') != row['point'].get('available_at')
                or not all(row['audit'].get(k) is True for k in REPLAY_CHECKS)):
            continue
        if (timeframe_policy.enabled(result.get('settings', {})) or timeframe_policy.enabled(row)) and not confirmed_pool_buy(row):
            continue
        market, code = row.get('market', 'a'), row['code']
        key = f'{market}:{code}'
        members[key] = {'market': market, 'code': code, 'name': row.get('name', code)}
        periods.setdefault(key, set()).add(row['frequency'])
        if buy_evidence is not None and confirmed_pool_buy(row) and type(row.get('source_closed_at')) is int:
            buy_evidence[key] = merge_buy_proofs(buy_evidence.get(key), pool_proof(row))
    return members, {key: sorted(values) for key, values in periods.items()}


def remember_point_checks(state, result, now, *, discovery_members=None):
    """请设定一个用于“审核”的截止日期，而不是单纯的交付事件。"""
    from chanlun.screening.cache import REPLAY_CHECKS
    from chanlun.screening import POLICY, SCREENING_PERIODS, enabled
    from .screening_pool_recovery import confirmed_pool_buy, independent_members
    from .notification_freshness import notification_deadline, notification_is_live, point_clocks
    from .notification_policy import point_notification_decision

    seed = state.get('seed')
    if (not seed or not state.get('dingtalk_enabled') or result.get('source_current') is not True
            or not result.get('source_revision') or not result.get('run_id') or result.get('frozen_native_review')):
        return
    holdings = set(state.get('holding_symbols', ())) if state.get('holding_source_current') else None
    manual = independent_members(state) if enabled(seed.get('settings', {})) else None
    for row in audited_rows(result, match_cutoff=True):
        if (row['frequency'] not in SCREENING_PERIODS or row.get('timeframe_policy') != POLICY
                or row.get('operating_role') != 'independent' or row['point'].get('status') != 'confirmed'
                or not all(row['audit'].get(k) is True for k in REPLAY_CHECKS)):
            continue
        # 每个周期按自身的确认时刻和通知窗口安排复核。
        event = {**point_clocks(row), 'recorded_at': now, 'market': row.get('market', 'a'),
                 'code': row['code'], 'point_type': row['point']['point_type']}
        if (not notification_is_live(event, now)
                or point_notification_decision(state, event, holdings) != 'allow'):
            continue
        key = f"{event['market']}:{event['code']}"
        if discovery_members is not None and key not in discovery_members:
            continue
        if manual is not None and key not in manual and not confirmed_pool_buy(row):
            continue
        token = f"{key}:{row['frequency']}:{event['point_type']}"
        checks = seed.setdefault('screening_point_checks', {})
        hint = {'symbol': key, 'frequency': row['frequency'], 'point_type': event['point_type'], 'cutoff': event['source_closed_at'],
                'expires': notification_deadline(event), 'recorded_at': now,
                'revision': result['source_revision'], 'run_id': result['run_id']}
        if discovery_members is not None:
            hint['discovery_proof'] = dict(state['seed']['buy_pool_evidence'][key])
        previous = checks.get(token) or {}
        if (previous.get('run_id') != hint['run_id']
                or (hint['expires'], hint['cutoff']) > (previous.get('expires', 0), previous.get('cutoff', 0))):
            checks[token] = hint


def due_point_checks(state, revision, now):
    """重新构建优先级在重启后恢复，并在首次成功检查时停用提示。"""
    from .notification_policy import POINTS, point_notification_decision
    seed = state.get('seed') or {}
    checks = seed.get('screening_point_checks', {})
    if not isinstance(checks, dict):
        seed.pop('screening_point_checks', None)
        return {}
    pool = set(seed.get('codes', ()))
    cursor = (state.get('screening_monitor_cursor') or {}).get('version') or []
    holdings = set(state.get('holding_symbols', ())) if state.get('holding_source_current') else None
    due = {}
    for token, hint in list(checks.items()):
        if (not isinstance(hint, dict) or not isinstance(hint.get('symbol'), str) or ':' not in hint['symbol']
                or hint.get('point_type') not in POINTS
                or type(hint.get('cutoff')) is not int or not hint.get('revision') or not hint.get('run_id')
                or any(type(hint.get(k)) not in (int, float) or not math.isfinite(hint[k])
                       for k in ('recorded_at', 'expires'))):
            del checks[token]
            continue
        key = hint['symbol']
        period = hint.get('frequency', '5m')
        check = state.get('selection_checks', {}).get(f'{key}:{period}', {})
        owns_run = (hint['run_id'] == seed.get('run_id') or
                    cursor and hint['run_id'] == cursor[0] and key in seed.get('incremental_screening_symbols', {}))
        if 'discovery_proof' in hint:
            owns_run = key in pool and seed.get('buy_pool_evidence', {}).get(key) == hint['discovery_proof']
        market, code = key.split(':', 1)
        event = dict(market=market, code=code, frequency=period, point_type=hint['point_type'], recorded_at=hint['recorded_at'])
        identities = check.get('identities')
        covered = (check.get('revision') == revision and check.get('error') is False
                   and (check.get('cutoff') or 0) >= hint['cutoff']
                   and isinstance(identities, list)
                   and all((state.get('signals', {}).get(identity) or {}).get('source_closed_at') == check['cutoff']
                           for identity in identities))
        if covered and hint.get('discovery_proof'):
            from .screening_pool_recovery import covers_buy_proof, pool_proof
            covered = covers_buy_proof(pool_proof(check, period), hint['discovery_proof'], frequency=period)
        if (not state.get('dingtalk_enabled') or not owns_run
                or hint['revision'] != revision or now >= hint['expires']
                or point_notification_decision(state, event, holdings) == 'deny'
                or covered):
            del checks[token]
        elif key in pool:
            due.setdefault(key, set()).add(period)
    return due
