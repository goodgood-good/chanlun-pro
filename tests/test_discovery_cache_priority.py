import json
from collections import OrderedDict
from datetime import datetime
from threading import RLock
from types import SimpleNamespace

import pytest
from chanlun.screening import worker_pool
from cl_app.services import intraday_discovery as discovery
from cl_app.services.screening import ScreeningManager, validate_settings


def test_private_discovery_priority_survives_resume(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 10, 1, tzinfo=discovery.CN)
    a, b = ({'market': 'a', 'code': code, 'name': code} for code in ('SH.600001', 'SH.600002'))
    saved = validate_settings({'scope':'all_a'})
    state = {'enabled': True, 'settings': {'screening': saved, 'daily_scope': 'all_a'},
             'holding_source_current': True, 'holding_symbols': [], 'seed': {'codes': []}}
    settings = discovery.discovery_settings(state)
    manager = ScreeningManager(tmp_path/'discovery', now=lambda: now, reuse_workers=True, warm_results=False, intraday_discovery=True)
    monkeypatch.setattr(manager, '_runtime_source_status', lambda **kwargs: {'runtime_current': True})
    monkeypatch.setattr(manager, 'status', lambda: {'status': 'idle'})
    monkeypatch.setattr(manager, '_status', lambda folder, **kwargs: json.loads((folder/'request.json').read_bytes()))
    from cl_app.services import screening_worker_runtime
    monkeypatch.setattr(screening_worker_runtime, 'dispatch', lambda *args, **kwargs: None)
    opts = {'external_notifications':False, 'holding_snapshot':[], 'deadline_at':now.timestamp()+200}
    body = {**settings,'symbols':[a,b]}
    with pytest.raises(ValueError):
        manager.start({**body,'symbols':[{**a,'_next_bar_priority':True},b]}, **opts)
    with pytest.raises(ValueError):
        manager.start(body, next_bar_priority_codes={'SH.699999'}, **opts)
    with pytest.raises(ValueError):
        manager.start(body, next_bar_priority_codes={a['code']}, due_periods={'a:'+a['code']:['30m'], 'a:'+b['code']:['5m']}, **opts)
    with pytest.raises(ValueError):
        manager.start(body, next_bar_priority_codes={a['code']}, **{**opts,'holding_snapshot':['a:'+a['code']]})
    manager._intraday_discovery=False
    with pytest.raises(ValueError, match='优先标的'):
        manager.start(body, next_bar_priority_codes={a['code']}, holding_snapshot=[])
    manager._intraday_discovery=True
    request=manager.start(body, next_bar_priority_codes={a['code']}, **opts)
    first,second=request['settings']['symbols']
    assert first['_next_bar_priority'] is True and '_next_bar_priority' not in second
    owner=SimpleNamespace(root=tmp_path, now=lambda:now, _control_version=0, _lock=RLock(), _load=lambda:state,
                          screening=SimpleNamespace(scheduler_status=lambda:{'status':'idle'}))
    resumed=discovery.IntradayDiscovery(owner,manager)
    job={**request,'status':'running','runtime_current':True,'source_current':True,'completed':0,'total':2}
    monkeypatch.setattr(manager,'scheduler_status', lambda:job)
    resumed.step()
    assert resumed.status['run_id']==request['run_id'] and resumed.status['next_bar_batch']==1
    del first['_next_bar_priority']
    legacy=discovery.IntradayDiscovery(owner,manager)
    legacy.step()
    assert legacy.status['next_bar_batch']==0


def test_priority_affinity_is_5m_specific_and_preserves_fifo_group():
    settings={'frequencies':['5m','30m']}
    hot={'code':'SH.600001','_next_bar_priority':True}
    other={'code':'SH.600002'}
    same_wave={'code':'SH.600003','_next_bar_priority':True}
    assert worker_pool._affinity_key(hot,settings)==('a',hot['code'],'5m')
    assert worker_pool._affinity_key(other,settings) is None
    assert worker_pool._affinity_key({**hot,'_monitor_periods':['30m']},settings)==('a',hot['code'],'30m')
    pool=object.__new__(worker_pool.ReusableWorkerPool)
    slot = {'affinity_id': 'worker'}
    pool.slots = [slot]
    pool._affinity = OrderedDict()
    pool._affinity_sequence = 0
    pool._remember(slot,hot,settings)
    assert pool._affinity[('a',hot['code'],'5m')][1] is True
    for _index in range(worker_pool.MAX_SLOT_AFFINITY_KEYS+1):
        pool._remember(slot,{'code':f'SH.{_index:06}', '_monitor_periods':['5m']},settings)
    assert ('a',hot['code'],'5m') in pool._affinity and len(pool._affinity)==worker_pool.MAX_SLOT_AFFINITY_KEYS
    wave=worker_pool.PendingTasks([same_wave,hot,other],settings,group_key=worker_pool._priority_group,affinity_key=worker_pool._affinity_key)
    assert wave.take('worker',pool._affinity)[0][1]==hot
    assert wave.take('worker',pool._affinity)[0][1]==same_wave
    assert wave.take('worker',pool._affinity)[0][1]==other

def test_evidence_render_uses_priority_only_for_its_own_snapshot(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from chanlun.cl_utils import tv_chart
    from chanlun.screening import runtime_cache as cache

    calls = []
    @contextmanager
    def scope(root, revision, *, enabled, priority=False):
        calls.append((root, revision, enabled, priority))
        yield

    @contextmanager
    def runtime(*args):
        yield SimpleNamespace(cd=object())

    monkeypatch.setattr(cache, 'incremental_snapshot_scope', scope)
    monkeypatch.setattr(cache, 'runtime_for_snapshot', runtime)
    monkeypatch.setattr(tv_chart, 'cl_data_to_tv_chart', lambda *args, **kwargs:
                        {'strict_structure_mode':'replace', 'strict_structure':{'verified':1}, 'bis':[]})
    frame = SimpleNamespace(attrs={})
    with cache.presentation_scope():
        for flag in (True, False):
            snapshot = {'verified':1}
            with cache.defer_presentation(tmp_path, 'same', enabled=True, priority=flag):
                cache.register_presentation(snapshot)
            cache.materialize(snapshot, frame, 'SH.600001', '5m')
        unowned = {'verified':1, cache.PRESENTATION_PENDING:True}
        cache.materialize(unowned, frame, 'SH.600002', '5m')
    assert calls == [(tmp_path, 'same', True, True), (tmp_path, 'same', True, False), (None, None, False, False)]
