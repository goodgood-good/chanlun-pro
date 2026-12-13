from datetime import datetime, timedelta
from threading import RLock
import time
from types import SimpleNamespace

import pytest

from chanlun.screening import runner
from cl_app.services import intraday_discovery as discovery
from cl_app.services.screening import validate_settings


@pytest.fixture(autouse=True)
def available_capacity(monkeypatch):
    monkeypatch.setattr(discovery, 'shared_discovery_capacity', lambda run_id: 1)


def test_full_market_discovery_runs_with_bounded_web_catalog(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 10, 1, tzinfo=discovery.CN)
    settings = validate_settings({'scope': 'all_a_watchlist'})
    state = {'enabled': True, 'settings': {'screening': settings, 'daily_scope': 'all_a_watchlist'},
             'holding_source_current': True, 'holding_symbols': ['a:SH.600002'],
             'seed': {'codes': ['a:SH.600003']}}
    old_job = {'run_id': 'previous', 'status': 'completed', 'intraday_discovery': True,
               'observed_at': '2026-11-20T15:00:00+08:00', 'settings': {'frequencies': ['5m']},
               'runtime_current': True, 'source_current': False, 'current_source_revision': 'current'}
    launched = []
    manager = SimpleNamespace(root=tmp_path / 'discovery', scheduler_status=lambda: old_job,
                              start=lambda body, **options: launched.append((body, options)) or {'run_id': 'new'})
    owner = SimpleNamespace(root=tmp_path, now=lambda: now, _lock=RLock(), _control_lock=RLock(),
                            _load=lambda: state, _control_version=1, _control_is_current=lambda v: v == 1,
                            screening=SimpleNamespace(scheduler_status=lambda: {'status': 'completed'}))
    service = discovery.IntradayDiscovery(owner, manager)
    service._last_cleanup = time.monotonic()
    monkeypatch.setattr(discovery, 'discovery_stocks', lambda exclude_st: [])
    monkeypatch.setattr(discovery, 'quote_only_symbols', lambda: ['a:SH.600004'])
    monkeypatch.setattr(discovery, 'closed_bar_cutoff', lambda market, code, at, frequency:
                        int(at.replace(minute=at.minute - at.minute % 5, second=0).timestamp()))
    calls = []

    def bounded_catalog(request, directory):
        calls.append((request, directory))
        yield None
        yield {'stocks': [{'code': f'SH.60000{idx}', 'name': f'stock {idx}', 'type': 'stock_cn'}
                          for idx in range(1, 5)]}

    monkeypatch.setattr(runner, 'bounded_catalog', bounded_catalog)
    assert service.step() == 1
    body, options = launched.pop()
    assert body['symbols'] == [{'market': 'a', 'code': 'SH.600001', 'name': 'stock 1'}]
    assert body['point_types'] == list(discovery.BUY_TYPES)
    assert options['external_notifications'] is False
    assert calls == [({'scope': 'all_a', 'exclude_st': True}, manager.root)]
    assert service.status['run_id'] == 'new'

    assert len(service._discovery_catalog(True, now, 1)) == 4
    assert len(calls) == 1
    service._discovery_catalog(False, now, 1)
    assert calls[-1][0]['exclude_st'] is False
    now += timedelta(hours=1)
    service._discovery_catalog(False, now, 1)
    assert len(calls) == 3

    state['settings']['daily_scope'] = 'watchlist'
    service.step()
    assert service.status['phase'] == 'disabled'
    assert not launched
    assert len(calls) == 3


def test_pausing_discovery_closes_the_catalog_worker(tmp_path, monkeypatch):
    owner = SimpleNamespace(root=tmp_path, _control_is_current=lambda version: True)
    service = discovery.IntradayDiscovery(owner, SimpleNamespace(root=tmp_path / 'discovery'))
    closed = []

    def pending_catalog(request, directory):
        try:
            owner._control_is_current = lambda version: False
            yield None
            raise AssertionError('the catalog query continued after the monitor was paused')
        finally:
            closed.append(True)

    monkeypatch.setattr(discovery, 'discovery_stocks', lambda exclude_st: [])
    monkeypatch.setattr(runner, 'bounded_catalog', pending_catalog)
    assert service._discovery_catalog(True, datetime.now(discovery.CN), 1) == []
    assert closed == [True]


def test_discovery_shares_only_an_expired_automatic_full_scan(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 10, 1, tzinfo=discovery.CN)
    clock = int(now.replace(minute=0).timestamp())
    run = 'a' * 32
    foreground = {'run_id': run, 'status': 'running', 'settings': {'scope': 'all_a_watchlist'},
                  'cutoffs': {'5m': clock - 86400}}
    state = {'enabled': True, 'settings': {'screening': validate_settings({'scope': 'all_a_watchlist'}),
                                          'daily_scope': 'all_a_watchlist'},
             'daily': {}, 'holding_source_current': True, 'holding_symbols': [], 'seed': None}
    launched = []
    manager = SimpleNamespace(root=tmp_path / 'discovery',
                              scheduler_status=lambda: {'status': 'idle', 'current_source_revision': 'current'},
                              start=lambda body, **options: launched.append((body, options)) or {'run_id': 'new'})
    owner = SimpleNamespace(root=tmp_path, now=lambda: now, _lock=RLock(), _control_lock=RLock(),
                            _load=lambda: state, _control_version=1, _control_is_current=lambda v: True,
                            screening=SimpleNamespace(scheduler_status=lambda: foreground))
    rows = [{'market': 'a', 'code': f'SH.{600000 + n}', 'name': 'stock'} for n in range(16)]
    service = discovery.IntradayDiscovery(owner, manager, catalog=lambda exclude_st: rows)
    monkeypatch.setattr(discovery, 'session_cutoff', lambda now, frequencies: clock)
    monkeypatch.setattr(discovery, 'quote_only_symbols', lambda: [])
    monkeypatch.setattr(discovery, 'shared_discovery_capacity', lambda run_id: 0)

    service.step()
    assert service.status['phase'] == 'scheduled_scan' and not launched
    foreground['scheduled_cutoff'] = clock
    service.step()
    assert service.status['phase'] == 'scheduled_scan' and not launched
    foreground['scheduled_cutoff'] = clock - 86400
    service.step()
    assert service.status['phase'] == 'capacity' and not launched
    del foreground['scheduled_cutoff']
    state['daily'] = {'morning': {'run_id': run, 'status': 'started'}}
    monkeypatch.setattr(discovery, 'shared_discovery_capacity', lambda run_id: int(run_id in (None, run)))
    service.step()
    body, options = launched.pop()
    assert body['workers'] == 1 and len(body['symbols']) == 8
    assert options['concurrent_screening_run'] == run and options['external_notifications'] is False
    foreground['run_id'] = 'b' * 32
    service.step()
    assert service.status['phase'] == 'scheduled_scan' and not launched

    # 合作批次消失时，退出绑定的工作进程。零完成的超时批次没有任何轮巡证据。
    foreground.update(status='completed')
    pending = {'run_id': 'c' * 32, 'status': 'running', 'observed_at': now.isoformat(),
               'intraday_discovery': True, 'concurrent_screening_run': run, 'settings': body,
               'current_source_revision': 'current'}
    manager.scheduler_status = lambda: pending
    cancelled = []
    manager.cancel = lambda: cancelled.append(True)
    service.step()
    assert cancelled == [True] and not launched
    pending.update(status='cancelled', stop_reason='time_budget')
    service.step()
    body, options = launched.pop()
    assert not service.rotation.history()
    assert body['workers'] == 16 and len(body['symbols']) == 16
    assert 'concurrent_screening_run' not in options


def test_30m_discovery_can_start_throughout_the_open_bar_window():
    morning = datetime(2026, 12, 2, 10, 0, tzinfo=discovery.CN)
    for minute in (0, 5, 29):
        now = morning.replace(minute=minute)
        assert discovery.session_cutoff(now, ['30m']) == int(morning.timestamp())
        assert discovery.session_cutoff(now, ['5m', '30m']) == int(now.replace(minute=minute // 5 * 5).timestamp())
    for hour, minute in ((11, 35), (12, 30), (15, 5)):
        assert discovery.session_cutoff(morning.replace(hour=hour, minute=minute), ['30m']) is None


def test_frequency_change_retires_unconsumed_work_on_removed_period(tmp_path):
    now = datetime(2026, 12, 2, 10, 12, tzinfo=discovery.CN)
    settings = validate_settings({'scope': 'all_a', 'frequencies': ['30m']})
    state = {'enabled': True, 'settings': {'screening': settings, 'daily_scope': 'all_a'},
             'holding_source_current': True, 'holding_symbols': []}
    previous = {**discovery.discovery_settings(state), 'frequencies': ['5m']}
    job = {'run_id': 'old', 'observed_at': now.isoformat(), 'status': 'running', 'completed': 1,
           'intraday_discovery': True, 'source_current': True, 'settings': previous}
    cancelled = []
    manager = SimpleNamespace(root=tmp_path / 'discovery', scheduler_status=lambda: job,
                              cancel=lambda: cancelled.append(True))
    owner = SimpleNamespace(root=tmp_path, now=lambda: now, _lock=RLock(), _load=lambda: state, _control_version=1,
                            screening=SimpleNamespace(scheduler_status=lambda: {'status': 'idle'}))
    service = discovery.IntradayDiscovery(owner, manager)
    service.step()
    assert cancelled == [True]
    assert not service.rotation.history()


def test_automatic_request_keeps_its_cutoff_and_ownership_across_days(tmp_path, monkeypatch):
    from cl_app.services import screening
    from cl_app.services.signal_monitor import SignalMonitor
    from chanlun.persistence.state_snapshot import read_state_json

    now = datetime(2026, 12, 1, 11, 35, tzinfo=discovery.CN)
    cutoff = int(now.replace(minute=30).timestamp())
    manager = screening.ScreeningManager(root=tmp_path / 'screening', now=lambda: now, warm_results=False)
    monkeypatch.setattr(manager, '_runtime_source_status', lambda **kwargs: {'runtime_current': True})
    monkeypatch.setattr(manager, '_status', lambda directory, **kwargs:
                        read_state_json(directory / 'status.json') if directory else {'status': 'idle'})
    monkeypatch.setattr(screening.subprocess, 'Popen', lambda *args, **kwargs: object())
    owner = SignalMonitor(root=tmp_path / 'owner', now=lambda: now, screening=manager,
                          monitor=SimpleNamespace(status=lambda: {'status': 'idle'}))
    state = owner._load()
    state['enabled'] = True
    rotation = discovery.Rotation(tmp_path / 'separate_owner' / 'coverage.sqlite3')
    rotation.observe_screening([{'market':'a','code':'SH.600001','frequency':'5m',
                                'source_closed_at':cutoff,'next_bar_buy_checks':[]}])
    owner._discovery = SimpleNamespace(rotation=rotation)
    owner._schedule_daily(now, cutoff, {'status': 'idle'})
    directory = manager._directory()
    saved = read_state_json(directory / 'request.json')
    assert saved['scheduled_cutoff'] == cutoff
    assert saved['verified_close_codes'] == ['SH.600001']
    assert 'verified_close_codes' not in read_state_json(directory / 'status.json')
    assert state['daily']['morning']['run_id'] == directory.name
    now += timedelta(days=1)
    owner._schedule_daily(now, cutoff + 86400, {'status': 'running', 'run_id': directory.name})
    assert state['daily']['session'] == '2026-12-01'
    assert state['daily']['morning']['run_id'] == directory.name
    for injected in ({'scheduled_cutoff': cutoff}, {'concurrent_screening_run': directory.name}, {'verified_close_codes':['SH.600001']}):
        with pytest.raises(ValueError):
            manager.start({'scope': 'all_a', **injected})


def test_empty_regular_batch_does_not_consume_attempts_or_restart_without_capacity(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 10, 6, tzinfo=discovery.CN)
    state = {'enabled': True, 'settings': {'screening': validate_settings({'scope': 'all_a'}), 'daily_scope': 'all_a'},
             'holding_source_current': True, 'holding_symbols': []}
    rows = [{'market': 'a', 'code': code, 'name': code} for code in ('SH.600100', 'SH.600200')]
    settings = {**discovery.discovery_settings(state), 'symbols': rows}
    job = {'run_id': 'expired', 'status': 'cancelled', 'stop_reason': 'time_budget', 'completed': 0,
           'effective_workers': 0, 'resource_mode': 'waiting', 'source_current': True,
           'observed_at': (now - timedelta(minutes=5)).isoformat(), 'settings': settings,
           'current_source_revision': 'current', 'intraday_discovery': True}
    launches = []
    manager = SimpleNamespace(root=tmp_path / 'discovery', scheduler_status=lambda: job,
                              start=lambda body, **opts: launches.append(body) or {'run_id':'next'})
    owner = SimpleNamespace(root=tmp_path, now=lambda: now, _lock=RLock(), _control_lock=RLock(),
                            _load=lambda: state, _control_version=1, _control_is_current=lambda v: True,
                            screening=SimpleNamespace(scheduler_status=lambda: {'status':'idle'}))
    service = discovery.IntradayDiscovery(owner, manager, catalog=lambda exclude_st: rows)
    service._last_cleanup = time.monotonic()
    monkeypatch.setattr(discovery, 'shared_discovery_capacity', lambda run: 0)
    service.step()
    assert service.status['phase'] == 'capacity'
    assert not launches and not service.rotation.history()
    monkeypatch.setattr(discovery, 'shared_discovery_capacity', lambda run: None)
    service.step()
    assert {s['code'] for s in launches.pop()['symbols']} == {r['code'] for r in rows}

    job.update(status='failed', observed_at=now.isoformat(), settings={**settings,'symbols':rows[:1]})
    service.step()
    assert launches.pop()['symbols'] == rows[1:]
    job.update(run_id='another_failure',settings={**settings,'symbols':rows[1:]})
    service.step()
    assert service.status['phase'] == 'waiting_bar'
    assert not launches and not service.rotation.history()
    now += timedelta(minutes=5)
    service.step()
    assert len(launches.pop()['symbols']) == 2


def test_committed_error_counts_as_an_attempt_without_verification(tmp_path):
    rotation = discovery.Rotation(tmp_path / 'coverage.sqlite3')
    rotation.resume('attempted')
    result = {'run_id':'attempted', 'results_through':1, 'settings':{'frequencies':['5m']},
              'processed_symbols':[{'code':'SH.600100'}], 'errors':[{'code':'SH.600100','frequency':'5m'}],
              'verified_periods':[]}
    rotation.commit(result, 0, 'current', 900)
    assert rotation.history()['SH.600100'] == (900, 0, None)


def test_only_fully_verified_rows_reach_close_coverage_and_next_bar_queue(tmp_path):
    rotation = discovery.Rotation(tmp_path / "coverage.sqlite3")
    rotation.resume("run")
    rows = [dict(market="a", code=f"SH.60000{i}", frequency="5m", source_closed_at=900,
                 next_bar_buy_checks=["3buy"], evaluation_partial=i == 2) for i in range(4)]
    result = dict(run_id="run", settings={"frequencies":["5m"]}, results_through=4,
                  processed_symbols=rows, verified_periods=rows,
                  errors=[{"code":rows[1]["code"], "frequency":"5m", "reasons":["EVIDENCE_MISSING"]},
                          {"market":"us", "code":rows[0]["code"]}],
                  evaluation_warnings=[{"code":rows[3]["code"]}])
    rotation.commit(result, 0, "v1", 900)
    assert rotation.verified_close_codes(900, revision="v1") == ["SH.600000"]
    assert rotation.bar_progress(600, 900, {"3buy"}, "v1", now=960) == ({"SH.600000"}, {})
    assert rotation.bar_progress(600, 1200, {"3buy"}, "v1", now=1260) == (set(), {"SH.600000": None})
    assert rotation.bar_progress(600, 1200, {"3buy"}, "v2", now=1260) == (set(), {})
    assert all(rotation.history()[row["code"]] == (900, 0, None) for row in rows[1:])


def test_old_rotation_records_are_kept_but_need_new_proof_for_the_current_revision(tmp_path):
    import sqlite3
    from contextlib import closing

    rotation = discovery.Rotation(tmp_path / "legacy.sqlite3")
    with closing(sqlite3.connect(rotation.path)) as db, db:
        db.execute("CREATE TABLE next_bar_checks(code TEXT PRIMARY KEY,cutoff INTEGER,kinds TEXT)")
        db.execute("INSERT INTO next_bar_checks VALUES ('SH.600000',900,'3buy')")
    assert rotation.verified_close_codes(900, revision="current") == []
    assert rotation.bar_progress(600, 1200, {"3buy"}, "current", now=1260) == (set(), {})
    assert rotation.verified_close_codes(900) == ["SH.600000"]
    rotation.observe_screening([dict(code="SH.600000", frequency="5m", source_closed_at=1200,
                                     next_bar_buy_checks=[])], revision="current")
    assert rotation.verified_close_codes(1200, revision="current") == ["SH.600000"]
