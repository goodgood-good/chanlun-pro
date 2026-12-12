from datetime import datetime
from types import SimpleNamespace

from chanlun.screening.markets import CN
from cl_app.services import signal_monitor as service


def test_imminent_bar_has_capacity_without_stealing_inflight_or_notifications(tmp_path, monkeypatch):
    monitor = service.SignalMonitor(tmp_path)
    monkeypatch.setattr(service, 'cpu_capacity', lambda: 16)
    state = monitor._load()
    state.update(dingtalk_enabled=True, seed={'codes': [], 'settings': {'frequencies': ['5m']}})
    state['settings']['monitor_workers'] = 16
    monitor._discovery = SimpleNamespace(status={'phase':'capacity', 'next_bar_waiting':5})
    def allocation(limit, **args):
        monitor._last_compute_limits = {'limit':limit}
        result = monitor._monitor_capacity(16, False, overdue_pressure=True, **args)
        return result, monitor._last_compute_limits['monitor_demand']
    assert allocation(16, holding_demand=3) == (14,14)
    assert allocation(16, running_count=15) == (15,15)
    assert allocation(16, holding_demand=16) == (16,16)
    assert allocation(16, running_count=None) == (16,16)
    assert allocation(1) == (16,16)  # 独立测试根的上限来自模拟 CPU，单席时不作分配干预。
    monkeypatch.setattr(service, 'warning_recheck_symbols', lambda state: {'old-1','old-2','old-3','old-4'})
    assert allocation(16, holding_demand=3) == (14,14)
    state['seed']['screening_point_checks'] = {i: {} for i in range(11)}
    assert allocation(16, holding_demand=1) == (16,16)
    state['pending_notifications'] = {'point': {}}
    assert allocation(16) == (16,16)


def test_equal_notification_hints_do_not_preempt_a_five_minute_confirmation(tmp_path, monkeypatch):
    now = datetime(2026,12,3,14,39,45,tzinfo=CN)
    target = int(now.replace(minute=35,second=0).timestamp())
    stocks = [{'market':'a','code':code} for code in ('SH.600000','SH.600001')]
    keys = ['a:'+r['code'] for r in stocks]
    cancelled = []
    monitor = service.SignalMonitor(tmp_path, monitor=SimpleNamespace(cancel=lambda:cancelled.append(True)), now=lambda:now)
    state = monitor._load()
    state.update(enabled=True, seed={'run_id':'seed','codes':keys,'symbols':stocks,'settings':{'frequencies':['5m','30m']}},
        active_monitor_run='active', active_monitor_mode='live', active_symbols=keys[:1], active_consumed_symbols=[],
        active_periods={keys[0]:['5m']}, active_period_targets={keys[0]+':5m':target},
        active_scheduled_at=now.timestamp()-8, holding_symbols=[], selection_checks={})
    monkeypatch.setattr(service,'due_point_checks',lambda *args:{key:{'5m'} for key in keys})
    monkeypatch.setattr(service,'closed_bar_cutoff',lambda market,code,at,period: target if period=='5m' else target-300)
    monitor._yield_live_for_priority(now,{'run_id':'active','source_revision':'r'},monitor._control_version,'seed','active')
    assert not cancelled and not state.get('yielding_monitor_run')
    state['holding_symbols'] = keys[1:]
    monitor._yield_live_for_priority(now,{'run_id':'active','source_revision':'r'},monitor._control_version,'seed','active')
    assert cancelled
