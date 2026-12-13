from datetime import datetime
from types import SimpleNamespace

import pytest

from chanlun.screening import POLICY
from chanlun.screening.cache import REPLAY_CHECKS
from chanlun.screening.markets import CN
from cl_app.services import signal_monitor
from cl_app.services.dingtalk_notifications import DingTalkOutbox, _retain_recorded_times, eligible_signal_events
from cl_app.services.notification_freshness import notification_deadline, notification_rejection, stamp_notification
from cl_app.services.notification_text import signal_body
from cl_app.services.recent_notifications import RecentNotifications
from cl_app.services.screening_filter_facts import filter_facts
from cl_app.services.monitor_incremental import due_point_checks, remember_point_checks
from cl_app.services.screening_pool_recovery import merge_buy_proofs, pool_proof


def _issued(frequency="5m"):
    start = int(datetime(2026, 12, 3, 11, 30, tzinfo=CN).timestamp())
    row = dict(code="SH.600000", market="a", frequency=frequency, source_closed_at=start,
               timeframe_policy=POLICY, operating_role="independent", selection_status="confirmed",
               selection_available_at=start, confirmation_timing={"known_close": 10.55},
               point=dict(point_type="3buy", status="confirmed", point_id="confirmed",
                          anchor_price=10.12, anchor_at=start-1800, confirmed_at=start, available_at=start))
    event = {**signal_monitor._signal(row), "change": "discovered", "recorded_at": start + 10}
    return row, event


@pytest.mark.parametrize("frequency", ["5m", "30m"])
def test_screening_and_delivery_keep_the_original_deadline_over_lunch(frequency):
    row, event = _issued(frequency)
    cutoff = event["source_closed_at"]
    end = cutoff + 1800
    assert filter_facts(row)["reminder_deadline"] == notification_deadline(event) == end
    assert eligible_signal_events([event], since=0, stamp=end - 1)
    assert not eligible_signal_events([event], since=0, stamp=end)
    assert notification_rejection(event, end) == "MARKET_EVENT_EXPIRED"
    assert filter_facts({**row, "scan_finished_at": end})["late_scan"] == {"finished_at": end, "deadline": end}
    text = " ".join(signal_body(event))
    assert "首次可知" in text and "10.55" in text and "10.12" in text
    newer = {**event, "recorded_at": end + 300, "source_closed_at": end + 300}
    retained, = _retain_recorded_times([newer], [event])
    assert notification_deadline(retained) == end
    assert not eligible_signal_events([retained], since=0, stamp=end + 300)


@pytest.mark.parametrize("field,delta", [
    ("point_available_at", 30), ("point_confirmed_at", 5), ("selection_available_at", -300),
    ("available_at", 10), ("source_closed_at", -60), ("point_confirmed_at", None),
])
def test_disagreeing_independent_clocks_cannot_enter_delivery(field, delta):
    _, event = _issued()
    event[field] = None if delta is None else event[field] + delta
    stamp = event["recorded_at"] + 60
    assert notification_rejection(event, stamp) == "INVALID_MARKET_CLOCK"
    assert not eligible_signal_events([event], since=0, stamp=stamp)
    stamp_notification(event, stamp)
    assert not event["external_notifications"] and event["notification_suppressed_reason"] == "INVALID_MARKET_CLOCK"


def test_accepted_message_and_saved_receipt_share_the_confirmed_close(tmp_path):
    _, event = _issued()
    now = event["recorded_at"]
    stamp_notification(event, now)
    sent = []
    queue = DingTalkOutbox(tmp_path / "dingtalk_outbox.sqlite3", transport=SimpleNamespace(send=sent.append),
                           holding_reader=set, now=lambda: now)
    invalid = {**event, "id": "mismatch", "selection_available_at": now + 300, "known_close": 999}
    queue.signal_events([event, invalid], since=0)
    queue.deliver_one()
    assert len(sent) == 1 and "当根收盘 10.55" in sent[0] and "999" not in sent[0]
    assert "确认并首次可知" in sent[0] and "确认时间：" not in sent[0]
    reader = RecentNotifications(tmp_path, now=lambda: now)
    receipt, = reader.list({})["items"]
    saved = reader.detail(receipt["id"])["signal"]
    assert receipt["status"] == "sent"
    assert saved["known_close"] == 10.55 and saved["point_available_at"] == event["available_at"]
    assert saved["notification_expires_at"] == event["available_at"] + 1800


def test_discovered_point_rechecks_its_own_period_and_retires_after_matching_proof(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 10, 2, tzinfo=CN)
    cutoff = int(now.replace(minute=0).timestamp())
    manager = SimpleNamespace(status=lambda: {'status': 'idle', 'current_source_revision': 'r'})
    monitor = signal_monitor.SignalMonitor(tmp_path, screening=manager, monitor=manager, now=lambda: now)
    state = monitor._load()
    stock = {'market': 'a', 'code': 'SH.600000', 'name': 'fixture'}
    key = 'a:SH.600000'
    proof = merge_buy_proofs(pool_proof({'cutoff': cutoff}, '5m'),
                             pool_proof({'cutoff': cutoff, 'input_fingerprint': 'fresh'}, '30m'))
    state.update(enabled=True, dingtalk_enabled=True, holding_source_current=True,
                 seed={'codes': [key], 'symbols': [stock], 'screening_symbols': [stock], 'run_id': 'daily',
                       'settings': state['settings']['screening'], 'buy_pool_evidence': {key: proof}})
    state['point_notifications']['other_frequencies'] = ['5m', '30m']
    state['notification_symbol_since'] = {key: now.timestamp()}
    row = {**stock, 'frequency': '30m', 'source_closed_at': cutoff, 'selection_available_at': cutoff,
           'selection_status': 'confirmed', 'timeframe_policy': POLICY, 'operating_role': 'independent',
           'evidence_verified': True, 'evidence': {'input_fingerprint': 'fresh'}, 'reasons': [],
           'audit': dict.fromkeys(REPLAY_CHECKS, True), 'point': {
               'point_type': '3buy', 'status': 'confirmed', 'available_at': cutoff, 'confirmed_at': cutoff}}
    result = {'selected': [row], 'processed_symbols': [stock], 'verified_periods': [row], 'run_id': 'discovery',
              'settings': state['seed']['settings'], 'source_current': True, 'source_revision': 'r'}
    remember_point_checks(state, result, now.timestamp(), discovery_members={key})
    state['selection_checks'][key + ':30m'] = {'cutoff': cutoff, 'error': False, 'revision': 'r',
                                                'input_fingerprint': 'old', 'identities': []}
    assert due_point_checks(state, 'r', now.timestamp()) == {key: {'30m'}}

    # 5m 也有尚未检查的 K 线。本轮只能派一个周期，先复核有通知时限的 30m。
    monkeypatch.setattr(monitor, '_refresh_suspension_status', lambda *args: None)
    monkeypatch.setattr(signal_monitor, 'closed_bar_cutoff', lambda *args: cutoff)
    launched = []
    monkeypatch.setattr(monitor, '_dispatch_monitor', launched.append)
    monitor._plan_monitor(now, cutoff)
    assert launched[0]['options']['due_periods'] == {key: ['30m']}
    state['selection_checks'][key + ':30m']['input_fingerprint'] = 'fresh'
    assert due_point_checks(state, 'r', now.timestamp()) == {}
    assert state['seed']['screening_point_checks'] == {}
