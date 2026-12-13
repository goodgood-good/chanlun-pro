"""按市场证据的可知时刻计算提醒有效期，重算沿用原截止时间。

30 分钟包含休市时间。结果仍可在选股页查看，延后发现或重算不能延长提醒窗口。
"""

import math

from chanlun.screening.interval_evidence import NONHOLDING_BUY
from chanlun.screening import NOTIFICATION_LIFETIME, POLICY


def _timestamp(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _witness_clocks(nested):
    if nested is None:
        return []
    if not isinstance(nested, dict):
        return [None]
    records = [nested[key] for key in ('point', 'divergence') if nested.get(key) is not None]
    if not records:
        return []
    return [records[0].get('available_at') if len(records) == 1 and isinstance(records[0], dict) else None]


def point_clocks(row):
    """同一市场时钟驱动调度优先级和实际交付。"""
    point = row['point']
    stage = row.get('selection_status', point['status'])
    available = point.get('available_at')
    joint = row.get('selection_available_at', available)
    nested = row.get('nested_confirmation')
    lower = _witness_clocks(nested)
    return {'frequency': row['frequency'], 'timeframe_policy': row.get('timeframe_policy'),
            **({'confirmation_mode': NONHOLDING_BUY} if row.get('confirmation_mode') == NONHOLDING_BUY else {}),
            'operating_role': row.get('operating_role'), 'stage': stage, 'selection_status': stage,
            'point_status': point['status'], 'point_available_at': available,
            'point_confirmed_at': point.get('confirmed_at'),
            'lower_confirmation_state': nested.get('state') if isinstance(nested, dict) else None,
            **({'lower_available_at': lower[0]} if lower else {}),
            'available_at': joint if row.get('timeframe_policy') else available,
            'selection_available_at': joint, 'source_closed_at': row.get('source_closed_at')}


def _joint_trade_clock(event):
    main = event.get('point_confirmed_at')
    structural = event.get('point_available_at', main)
    joint = event.get('selection_available_at')
    cutoff = event.get('source_closed_at')
    if (not all(_timestamp(value) for value in (main, structural, joint, cutoff))
            or not main <= structural <= joint <= cutoff or event.get('available_at') != joint
            or event.get('lower_frequency') not in (None, '1m')):
        return None
    nested = event.get('nested_confirmation')
    if isinstance(nested, dict) and (nested.get('frequency') not in (None, '1m')
                                     or nested.get('state') not in (None, 'confirmed')):
        return None
    lower = _witness_clocks(nested)
    if 'lower_available_at' in event:
        lower.append(event['lower_available_at'])
    if not lower:
        # 一份简洁的遗产收据只能确认结构上的窗口位置。
        return structural
    if (not all(_timestamp(clock) and clock == lower[0] for clock in lower)
            or max(structural, lower[0]) != joint):
        return None
    return joint


def _independent_clock(event):
    """独立周期的入选时间必须等于点位首次可知时间，且对应已有收盘证据。"""
    confirmed, known, selected, available, cutoff = (
        event.get(key) for key in ("point_confirmed_at", "point_available_at",
                                   "selection_available_at", "available_at", "source_closed_at")
    )
    if (all(_timestamp(t) for t in (confirmed, known, selected, available, cutoff))
            and confirmed <= known == selected == available <= cutoff):
        return confirmed
    return None


def independent_deadline(row):
    """仅表示原结构允许的最晚提醒时间，不表示已有通知或成功回执。"""
    origin = _independent_clock(point_clocks(row))
    return origin + NOTIFICATION_LIFETIME if origin is not None else None


def _clocks(event):
    values = [event.get(key) for key in ('recorded_at', 'source_closed_at', 'available_at')]
    if (event.get("timeframe_policy") == POLICY and event.get("point_status") == "confirmed"
            and event.get("stage") == "confirmed"):
        return [*values, _independent_clock(event)]
    if event.get('confirmation_mode') == NONHOLDING_BUY:
        confirmed, available, cutoff = (event.get(key) for key in
                                        ('point_confirmed_at', 'point_available_at', 'source_closed_at'))
        valid = (all(_timestamp(t) for t in (confirmed, available, cutoff))
                 and confirmed <= available <= cutoff
                 and available == event.get('selection_available_at') == event.get('available_at'))
        return [*values, available if valid else None]
    if event.get('point_status', event.get('stage')) == 'confirmed':
        from chanlun.screening.interval_evidence import ARCHIVED_POLICY
        main = event.get('point_confirmed_at')
        # 第一个完全确认的5m交易是与其早期结构确认不同的事件。其冻结的选择时钟已经包含相应的1m证明；发现/重计算时间绝不能使该事件重新激活。
        two_stage = (event.get('timeframe_policy') == ARCHIVED_POLICY and event.get('frequency') == '5m'
                     and event.get('operating_role') == 'trade'
                     and event.get('stage') == event.get('selection_status') == 'confirmed'
                     and event.get('lower_confirmation_state') == 'confirmed')
        if two_stage:
            values.append(_joint_trade_clock(event))
            if event.get('holding') is False and event.get('point_type') in ('1buy', '2buy', '3buy'):
                # 一个排队的双重确认可以超越持仓的变更。
                # 普通通道始终有原始 5m 截止时间。
                values.append(event.get('point_available_at', main))
        elif main is not None:
            values.append(main)
    return values


def _deadline(event, values):
    deadline = min(values) + NOTIFICATION_LIFETIME
    if 'notification_expires_at' in event:
        frozen = event['notification_expires_at']
        if not _timestamp(frozen):
            return 0
        deadline = min(deadline, frozen)
    return deadline


def notification_deadline(event):
    """保持最早的证据截止时间，包括之前冻结的。"""
    values = _clocks(event)
    return _deadline(event, values) if all(_timestamp(value) for value in values) else 0


def notification_is_live(event, stamp):
    return notification_rejection(event, stamp) is None


def notification_rejection(event, stamp):
    return _assess(event, stamp)[1]


def _assess(event, stamp):
    values = _clocks(event)
    if not all(_timestamp(value) for value in values):
        return 0, 'INVALID_MARKET_CLOCK'
    deadline = _deadline(event, values)
    if not _timestamp(stamp):
        return deadline, 'INVALID_MARKET_CLOCK'
    if any(value > stamp for value in values):
        return deadline, 'FUTURE_MARKET_CLOCK'
    return deadline, 'MARKET_EVENT_EXPIRED' if deadline <= stamp else None


def stamp_notification(event, stamp):
    """保存实际到期或抑制发送的原因，结果仍可查看。"""
    deadline, reason = _assess(event, stamp)
    event['notification_expires_at'] = deadline
    if reason:
        event['external_notifications'] = False
        event.setdefault('notification_suppressed_reason', reason)
    return event
