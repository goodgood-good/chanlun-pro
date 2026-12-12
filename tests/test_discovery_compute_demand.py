from datetime import datetime
from types import SimpleNamespace

import pytest

from chanlun.screening import compute_capacity, worker_pool
from cl_app.services import signal_monitor


def test_listener_lease_uses_measured_demand_with_priority_and_running_floors(tmp_path, monkeypatch):
    monitor = signal_monitor.SignalMonitor(tmp_path)
    monkeypatch.setattr(signal_monitor, 'cpu_capacity', lambda: 16)
    state = monitor._load()
    state['settings']['monitor_workers'] = 16
    state['seed'] = {'settings': {'frequencies': ['5m', '30m']}, 'codes': []}
    state['monitor_period_costs'] = {'5m': {'samples': 12}, '30m': {'samples': 7}}
    estimate = {'required_workers': 2, 'boost_ready': True, 'oldest_wait_seconds': 5}

    def published(backlog=64, screening=False, **options):
        monitor._monitor_capacity(backlog, screening, service_estimate=estimate, **options)
        return monitor._last_compute_limits['monitor_demand']

    assert published() == 3
    assert published(holding_demand=5) == 5
    assert published(2, running_count=8) == 8
    state['settings']['monitor_workers'] = 4
    assert published(2, running_count=8) == 8
    assert published(holding_demand=8) == 4
    state['settings']['monitor_workers'] = 16
    assert published(running_count=None) == 16
    assert published(overdue_pressure=True) == 16
    assert published(screening=True, holding_demand=5, running_count=8) == 3
    monitor._notification_rechecks[('a:SH.600000', '5m')] = {}
    assert published() == 16
    monitor._notification_rechecks.clear()
    state['seed']['screening_point_checks'] = {'pending': {}}
    assert published() == 16
    state['seed']['screening_point_checks'].clear()
    estimate['oldest_wait_seconds'] = signal_monitor.SERVICE_SECONDS
    assert published() == 16
    estimate['oldest_wait_seconds'] = 5
    del state['monitor_period_costs']['30m']
    assert published() == 16


def test_active_monitor_reserves_real_workers_during_renewal(tmp_path, monkeypatch):
    now = datetime.now().astimezone()
    active = {'status': 'running', 'phase': 'screening', 'current_codes': [str(i) for i in range(7)]}
    foreground = SimpleNamespace(status=lambda: {'status': 'idle'})
    listener = SimpleNamespace(status=lambda: active)
    monitor = signal_monitor.SignalMonitor(tmp_path, screening=foreground, monitor=listener, now=lambda: now)
    state = monitor._load()
    state.update(enabled=True, seed={'run_id': 'seed', 'codes': ['a:SH.000001'],
                 'settings': {'frequencies': ['5m']}}, active_symbols=['a:SH.000001'],
                 active_live_symbols=['a:SH.000001'], monitor_period_costs={'5m': {'samples': 10}},
                 monitor_service_pressure={'required_workers': 1, 'boost_ready': True})
    monkeypatch.setattr(signal_monitor, 'cpu_capacity', lambda: 16)
    monkeypatch.setattr(monitor, '_yield_live_for_priority', lambda *args: None)
    monkeypatch.setattr(monitor, '_yield_background_for_live', lambda *args: None)
    monitor._plan_monitor(now, None)
    assert monitor._last_compute_limits['monitor_demand'] == 7


@pytest.mark.parametrize('limit, available, foreground, shared, kept', [
    (16, 4256, False, False, 2), (1, 4256, False, False, 1),
    (16, 2450, False, False, 0), (0, 400, False, False, 0),
    (16, 4256, True, False, 0), (16, 4256, True, True, 0),
])
def test_only_spare_independent_discovery_workers_stay_warm(
        tmp_path, monkeypatch, limit, available, foreground, shared, kept):
    monkeypatch.setattr(worker_pool, 'WindowsWorkerJob', lambda: None)
    pressure = {'limit': limit, 'reserve_mb': 2048, 'available_mb': available, 'monitor_demand': 16,
                'background_until': float('inf') if foreground else 0, 'background_run': 'a' * 32}
    monkeypatch.setattr(compute_capacity, 'update_resource_budget', lambda *args, **kwargs: pressure)
    monkeypatch.setattr(worker_pool.time, 'sleep', lambda *_: None)
    pool = worker_pool.ReusableWorkerPool('test', revision_reader=lambda: 'test')
    children = [{'process': SimpleNamespace(is_alive=lambda: True), 'tasks': 5, 'stock': None,
                 'affinity_id': str(i)} for i in range(16)]
    pool.slots = list(children)
    monkeypatch.setattr(pool, '_discard', pool._forget)
    request = {'compute_budget': {'limit': 16}, 'intraday_discovery': True}
    if shared:
        request['concurrent_screening_run'] = 'a' * 32
    run = tmp_path / 'run'
    with_scan = pool.scan([{'code': 'SH.600000'}], {'scope': 'symbols', 'frequencies': ['5m']},
                          {}, run, 16, 'test', request=request, ready_source=lambda: ([], False))
    try:
        assert next(with_scan) == (None, [])
        assert [id(p) for p in pool.slots] == [id(p) for p in children[:kept]]
        # 监听租约到期，剩余空闲进程仍然是同一批，且恢复准入前没有新派任务。
        if kept:
            pressure['monitor_demand'] = 0
            assert next(with_scan) == (None, [])
            assert [id(p) for p in pool.slots] == [id(p) for p in children[:kept]]
    finally:
        with_scan.close()
