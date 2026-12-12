from datetime import datetime
from types import SimpleNamespace

from chanlun.screening import POLICY
from chanlun.screening.cache import REPLAY_CHECKS
from chanlun.screening.markets import CN
from cl_app.services import signal_monitor
from cl_app.services.monitor_incremental import due_point_checks, remember_point_checks
from cl_app.services.screening_pool_recovery import merge_buy_proofs, pool_proof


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
