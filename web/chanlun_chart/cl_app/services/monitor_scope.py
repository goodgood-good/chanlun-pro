"""确定监听标的的独立周期及需要优先处理的成员。"""

from chanlun.screening import SCREENING_PERIODS
from .monitor_exclusions import quote_only_symbols


class MonitorPeriods:
    """同一轮读取共用持仓绑定。修改计划后重建，停牌和来源阻断按当前状态判断。"""

    def __init__(self, state):
        self.state = state
        self.excluded = quote_only_symbols()
        settings = (state.get('seed') or {}).get('settings', {})
        self.base = set(SCREENING_PERIODS).intersection(settings.get('frequencies', ()))
        self.risk = {}
        for plan in state.get('holding_risk_plans', {}).values():
            if isinstance(plan, dict) and plan.get('active') and plan.get('frequency') in SCREENING_PERIODS:
                self.risk.setdefault(_symbol(plan), set()).add(plan['frequency'])

    def bound(self, key):
        return self.risk.get(key, set())

    def enabled(self, key):
        return set() if key in self.excluded else self.base | self.bound(key)

    def active(self, key):
        return self.enabled(key).difference(self.state.get('suspended_periods', {}).get(key, {}))

    def available(self, key, revision):
        """只跳过同一源码版本明确阻断的周期。"""
        blocked = self.state.get('contract_blocks', {})
        return {frequency for frequency in self.active(key)
                if not revision or blocked.get(f'{key}:{frequency}', {}).get('revision') != revision}


def _symbol(row):
    if isinstance(row, dict) and isinstance(row.get('code'), str) and row['code']:
        return f"{row.get('market', 'a')}:{row['code']}"
    return None


def monitor_scope_index(state):
    """每轮监听或投影开始时建立一次保护索引，此后每次查询的时间复杂度为 O(1)。"""
    seed = state.get('seed') or {}
    pool = set(seed.get('codes', []))
    automatic = {_symbol(row) for row in seed.get('screening_symbols', [])}
    automatic.update(seed.get('incremental_screening_symbols', {}))
    reasons = {}

    def protect(key, reason):
        if key in pool:
            reasons.setdefault(key, reason)

    def known_row(row):
        if isinstance(row, dict):
            return True
        # 公共投影有意保留不透明的私有占位符。
        # 不可读的保护源无法证明验证更慢。
        for key in pool:
            protect(key, 'protection_metadata_unverified')
        return False

    for key in state.get('holding_symbols', []):
        protect(key, 'holding')
    for row in seed.get('symbols', []):
        if not known_row(row):
            continue
        key = _symbol(row)
        if row.get('holding') is True:
            protect(key, 'holding')
        if row.get('origin') == 'watchlist':
            protect(key, 'watchlist')
        if key not in automatic:
            protect(key, 'independent_member')
    for key in pool - automatic:
        protect(key, 'automatic_membership_unproven')
    for plan in state.get('holding_risk_plans', {}).values():
        if known_row(plan) and plan.get('active') is True:
            protect(_symbol(plan), 'active_risk_plan')
    for row in state.get('unverified_signals', {}).values():
        # 另一个原生周期无需额外1m确认。
        if known_row(row) and row.get('frequency') in (None, '5m', '30m'):
            protect(_symbol(row), 'unverified_signal')
    for key in seed.get('screening_rechecks', {}):
        protect(key, 'candidate_recovery_pending')
    for row in state.get('signals', {}).values():
        if known_row(row) and row.get('frequency') in ('5m', '30m') and row.get('stage') not in {'left', 'invalidated'}:
            protect(_symbol(row), 'active_signal')
    if state.get('dingtalk_enabled') is not False:
        # 这是现有的保留通知日志，不是页面历史。
        for event in (state.get('pending_notifications') or {}).values():
            if (known_row(event) and event.get('frequency') in (None, '5m', '30m')
                    and event.get('external_notifications') is not False
                    and event.get('notification_authorized') is not False
                    and event.get('stage') not in {'left', 'invalidated'}):
                protect(_symbol(event), 'pending_notification')
    return {'pool': pool, 'automatic': automatic, 'protected': reasons,
            'seed_run_id': seed.get('run_id')}
