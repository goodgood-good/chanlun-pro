from datetime import datetime
from types import SimpleNamespace

import pytest

from cl_app.services import signal_monitor


@pytest.fixture
def active_monitor(tmp_path, monkeypatch):
    now = datetime.now().astimezone()
    batch = {'run_id': 'live', 'status': 'running', 'phase': 'screening',
             'total': 64, 'completed': 62, 'current_codes': ['S0', 'S1']}
    foreground = {'status': 'idle'}
    monitor = signal_monitor.SignalMonitor(tmp_path, screening=SimpleNamespace(status=lambda: foreground),
                                          monitor=SimpleNamespace(status=lambda: batch), now=lambda: now)
    state = monitor._load()
    keys = ['a:S' + str(i) for i in range(64)]
    state.update(enabled=True, active_monitor_run='live', processed_run='prior',
                 seed={'run_id':'seed','codes':keys,'settings':{'frequencies':['5m']}},
                 active_symbols=keys, active_live_symbols=keys, pending_live_tasks=225,
                 monitor_period_costs={'5m':{'samples':100}}, active_consumed_symbols=keys[2:],
                 monitor_service_pressure={'required_workers':109,'boost_ready':True,'overdue_pressure':True},
                 holding_symbols=keys[:2])
    state['settings']['monitor_workers'] = 16
    monitor._notification_rechecks[(keys[1], '5m')] = {}
    monkeypatch.setattr(signal_monitor, 'cpu_capacity', lambda: 16)
    monkeypatch.setattr(monitor, '_yield_live_for_priority', lambda *args: None)
    monkeypatch.setattr(monitor, '_yield_background_for_live', lambda *args: None)
    def renew():
        monitor._plan_monitor(now, None)
        return monitor._last_compute_limits
    return batch, foreground, state, renew


def test_tail_releases_only_currently_unusable_slots_and_next_batch_reassesses(active_monitor):
    batch, _, _, renew = active_monitor
    limits = renew()
    assert limits['monitor_demand'] == limits['holding_demand'] == 2
    assert limits['overdue_pressure'] is True
    batch.update(total=4, completed=0, current_codes=[])
    assert renew()['monitor_demand'] == 4
    batch.update(total=4, completed=4, current_codes=[])
    assert renew()['monitor_demand'] == 1
    batch.update(total=64, completed=0, current_codes=['S0', 'S1', 'S2'])
    assert renew()['monitor_demand'] == 16


@pytest.mark.parametrize('change', [
    {'run_id': 'other'}, {'status': 'starting'}, {'total': 0}, {'total': None},
    {'completed': -1}, {'completed': 65}, {'completed': True}, {'current_codes': None},
    {'current_codes': ['S0', 'S1', 'S2']}, {'phase': 'catalog'},
])
def test_unreliable_progress_keeps_queue_and_overdue_reservations(active_monitor, change):
    batch, _, _, renew = active_monitor
    batch.update(change)
    assert renew()['monitor_demand'] == 16


def test_preparation_and_foreground_keep_their_own_admission_rules(active_monitor):
    batch, foreground, _, renew = active_monitor
    batch.update(phase='source_preparation', current_codes=[])
    assert renew()['monitor_demand'] == 2
    batch['phase'] = 'screening'
    foreground.update(status='running')
    assert renew()['monitor_demand'] == 16
