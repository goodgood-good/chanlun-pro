"""独立管理钉钉点位通知偏好，信号计算与风险提醒各自核验。"""

import math

from chanlun.screening.interval_evidence import ARCHIVED_POLICY, NONHOLDING_BUY
from chanlun.screening import POLICY, SCREENING_PERIODS

FREQUENCIES = SCREENING_PERIODS
BUY_POINTS = ('1buy', '2buy', '3buy')
POINTS = (*BUY_POINTS, '1sell', '2sell', '3sell')
SCOPES = ('holdings', 'others')
SPECIAL_SIGNALS = {'holding_risk', 'consolidation_divergence'}


def is_point_notification(event):
    """点提醒使用市场新鲜度，而非其符号加入池子的时间。"""
    return event.get('point_type') in POINTS and event.get('signal_type') not in SPECIAL_SIGNALS


def trade_notification_rejection(event, *, policy_enabled=False):
    """在所有交付阶段都共享应用程序的确认信息。"""
    if event.get('signal_type') in SPECIAL_SIGNALS or event.get('point_type') not in POINTS:
        return None
    if event.get('timeframe_policy') == POLICY:
        valid = (event.get('frequency') in SCREENING_PERIODS and event.get('operating_role') == 'independent'
                 and event.get('stage') == event.get('point_status') == event.get('selection_status') == 'confirmed'
                 and event.get('lower_confirmation_state') is None and event.get('nested_confirmation') is None)
        return None if valid else 'TIMEFRAME_CONFIRMATION_REQUIRED'
    if policy_enabled:
        return 'TIMEFRAME_CONFIRMATION_REQUIRED'
    if event.get('confirmation_mode') == NONHOLDING_BUY:
        if (event.get('timeframe_policy') == ARCHIVED_POLICY and event.get('frequency') == '5m'
                and event.get('operating_role') == 'trade' and event.get('point_type') in BUY_POINTS
                and event.get('holding') is not True and event.get('signal_type') not in SPECIAL_SIGNALS
                and event.get('point_status') == event.get('stage') == event.get('selection_status') == 'confirmed'
                and event.get('lower_confirmation_state') is None and event.get('nested_confirmation') is None
                and event.get('lower_available_at') is None):
            return None
        return 'TIMEFRAME_CONFIRMATION_REQUIRED'
    if event.get('signal_type') in SPECIAL_SIGNALS or event.get('point_type') not in POINTS:
        return None
    if not policy_enabled and event.get('timeframe_policy') != ARCHIVED_POLICY:
        return None
    if event.get('frequency') == '30m':
        return 'TIMEFRAME_CONFIRMATION_REQUIRED'
    status = event.get('point_status', event.get('stage'))
    if event.get('frequency') == '5m' and 'confirmed' in (status, event.get('stage')):
        if (event.get('timeframe_policy') != ARCHIVED_POLICY or status != 'confirmed' or event.get('stage') != 'confirmed'
                or event.get('operating_role') not in (None, 'trade')
                or event.get('selection_status') != 'confirmed'
                or event.get('lower_confirmation_state') != 'confirmed'):
            return 'TIMEFRAME_CONFIRMATION_REQUIRED'
    return None


def default_point_notifications():
    return {'frequencies': list(FREQUENCIES), 'other_frequencies': ['5m'],
            'holdings': list(POINTS), 'others': list(BUY_POINTS)}


def normalize_point_notifications(payload):
    """验证完整替换。空选择表示禁用。"""
    allowed = {'frequencies': FREQUENCIES, 'other_frequencies': FREQUENCIES, 'holdings': POINTS,
               'others': POINTS}
    if isinstance(payload, dict) and set(payload) == {'frequencies', 'holdings', 'others'}:
        # 旧客户端保留其选定的类型；其共享时钟现在映射到持有作用域，其 5m 交集映射到普通符号。
        payload = {**payload, 'other_frequencies': ['5m'] if isinstance(payload['frequencies'], list)
                   and '5m' in payload['frequencies'] else []}
    if not isinstance(payload, dict) or set(payload) != set(allowed):
        raise ValueError('请完整提交通知周期、我的持仓及其他标的的买卖点条件')
    result = {}
    for field, values in allowed.items():
        selected = payload[field]
        if (not isinstance(selected, list) or any(not isinstance(value, str) or value not in values for value in selected)
                or len(selected) != len(set(selected))):
            raise ValueError('通知条件包含无效或重复选项。可选通知周期为 5m、30m。')
        result[field] = [value for value in values if value in selected]
    return result


def _enabled(policy, scope, frequency, point):
    periods = policy['frequencies' if scope == 'holdings' else 'other_frequencies']
    return frequency in periods and point in policy[scope]


def next_point_notification_since(previous, current, old_since, now):
    """重新启用任何组合都会启动一个新的窗口，不重新播放它。"""
    previous = normalize_point_notifications(previous)
    current = normalize_point_notifications(current)
    result = dict(old_since)
    for scope in SCOPES:
        for frequency in FREQUENCIES:
            for point in POINTS:
                if _enabled(current, scope, frequency, point) and not _enabled(previous, scope, frequency, point):
                    result[f'{scope}:{frequency}:{point}'] = now
    return result


def point_notification_decision(state, event, fresh_holdings):
    """返回允许/拒绝/待定，使用当前成员资格和独立时钟。

    未知成员资格允许一个点仅当两个可能的范围都允许它。
    特殊持仓提醒保留其独立的证据/绑定验证。
    """
    point = event.get('point_type')
    if event.get('signal_type') in SPECIAL_SIGNALS or point not in POINTS:
        return 'allow'
    try:
        policy = normalize_point_notifications(state.get('point_notifications', default_point_notifications()))
    except ValueError:
        return 'deny'
    frequency = event.get('frequency')
    if frequency not in set(policy['frequencies']) | set(policy['other_frequencies']):
        return 'deny'
    since = state.get('point_notification_since') or {}

    def permitted(scope):
        if not _enabled(policy, scope, frequency, point):
            return False
        started = since.get(f'{scope}:{frequency}:{point}', 0)
        recorded = event.get('recorded_at', 0)
        return (type(started) in (int, float) and math.isfinite(started)
                and type(recorded) in (int, float) and math.isfinite(recorded) and recorded >= started)

    if event.get('confirmation_mode') == NONHOLDING_BUY:
        if not permitted('others'):
            return 'deny'
        if fresh_holdings is None:
            return 'pending'
        return 'deny' if f"{event.get('market', 'a')}:{event.get('code')}" in fresh_holdings else 'allow'
    if fresh_holdings is not None:
        scope = 'holdings' if f"{event.get('market', 'a')}:{event.get('code')}" in fresh_holdings else 'others'
        return 'allow' if permitted(scope) else 'deny'
    possible = [permitted(scope) for scope in SCOPES]
    if all(possible):
        return 'allow'
    return 'pending' if any(possible) else 'deny'
