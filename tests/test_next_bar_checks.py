from datetime import datetime, timedelta
from threading import RLock
from types import SimpleNamespace

from chanlun.screening.bar_watch import next_bar_buy_checks, next_bar_buy_hints
from cl_app.services import intraday_discovery as discovery
from cl_app.services.screening import validate_settings


def test_formed_return_and_price_reentry_only_schedule_a_check():
    leave = {'direction': 'up', 'unit_id': 'leave', 'end_time': 2000}
    pullback = {'start_time': 2000, 'end_time': 2050, 'start_value': 12., 'end_value': 11.}
    center = {'pending_leave_unit_id': 'leave', 'expected_completion_point_type': '3buy', 'core': {'zg_price': 10.}}
    snap = {'source_frequency': '5m', 'signal_policy_complete': True, 'source_closed_at': 2500,
            'screening_segments': [leave], 'unconfirmed_segment_tail': [pullback],
            'segment_construction': {'awaiting_confirmation_segments': 1},
            'levels': [{'centers': [center], 'points': []}]}
    assert next_bar_buy_checks(snap) == ['3buy']
    same_kind = {'point': {'point_type': '3buy', 'available_at': 2100}, 'reasons': ['ANCHOR_DISTANCE_EXCEEDED']}
    assert next_bar_buy_hints(snap, [same_kind]) == {'3buy': None}
    pullback['end_value'] = 10.
    assert next_bar_buy_checks(snap) == []
    rising = {'start_time': 1800, 'end_time': 2000, 'start_value': 9., 'end_value': 12.}
    snap['screening_segments'] = [{'direction': 'down', 'unit_id': 'previous', 'end_time': 1800}]
    snap['unconfirmed_segment_tail'] = [rising, pullback]
    snap['segment_construction']['awaiting_confirmation_segments'] = 2
    pullback['end_value'] = 10.5
    assert next_bar_buy_checks(snap) == ['3buy']
    snap['segment_construction']['awaiting_confirmation_segments'] = 0
    rejected = {'point': {'point_type': '2buy', 'available_at': 1500}, 'reasons': ['ANCHOR_DISTANCE_EXCEEDED']}
    assert next_bar_buy_checks(snap, [rejected]) == ['2buy']
    assert next_bar_buy_hints(snap, [rejected]) == {'2buy': 3300}
    rejected['reasons'].append('STRUCTURAL_STOP_TRIGGERED')
    assert next_bar_buy_checks(snap, [rejected]) == []
    rejected['reasons'].pop()
    snap['source_closed_at'] = 3000
    assert next_bar_buy_checks(snap, [rejected]) == []


def test_expired_distance_hint_releases_its_place_during_lunch_but_pending_structure_remains(tmp_path):
    clock = datetime(2026, 12, 3, 11, 25, tzinfo=discovery.CN)
    cutoff = int(clock.timestamp())
    snapshot = dict(source_frequency="5m", source_closed_at=cutoff, signal_policy_complete=True)
    candidate = dict(point=dict(point_type="3buy", confirmed_at=cutoff-900, available_at=cutoff-600),
                     reasons=["ANCHOR_DISTANCE_EXCEEDED"])
    hints = next_bar_buy_hints(snapshot, [candidate])
    assert hints == {"3buy": cutoff+900}
    rotation = discovery.Rotation(tmp_path / "coverage.sqlite3")
    rotation.observe_screening([dict(market="a", code="SH.600001", frequency="5m", source_closed_at=cutoff,
                                     next_bar_buy_checks=["2buy", "3buy"], next_bar_buy_deadlines=hints)],
                               revision="current")

    def priorities(stamp, kinds):
        current = cutoff+300 if stamp < cutoff+6000 else cutoff+6000
        return rotation.bar_progress(cutoff, current, kinds, "current", now=stamp)[1]

    assert priorities(cutoff+899, {"3buy"}) == {"SH.600001": cutoff+900}
    assert not priorities(cutoff+900, {"3buy"})
    assert not priorities(cutoff+6000, {"3buy"})
    assert priorities(cutoff+6000, {"2buy", "3buy"}) == {"SH.600001": None}


def test_near_confirmation_precedes_rotation_with_bounded_share(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 14, 36, tzinfo=discovery.CN)
    cutoff = int(now.replace(minute=35).timestamp())
    settings = validate_settings({'scope': 'all_a', 'workers': 1})
    state = {'enabled': True, 'settings': {'screening': settings, 'daily_scope': 'all_a'},
             'holding_source_current': True, 'holding_symbols': [],
             'dingtalk_enabled': True, 'point_notifications': {'other_frequencies': ['5m'], 'others': ['3buy']}}
    owner = SimpleNamespace(root=tmp_path, now=lambda: now, _lock=RLock(), _control_lock=RLock(),
                            _load=lambda: state, _control_version=1, _control_is_current=lambda v: v == 1,
                            screening=SimpleNamespace(scheduler_status=lambda: {'status': 'idle'}))
    launched = []
    manager = SimpleNamespace(root=tmp_path / 'discovery', _reuse_workers=True,
        scheduler_status=lambda: {'status':'idle','current_source_revision':'current'},
        start=lambda body, **opts: launched.append((body,opts)) or {'run_id':'new'})
    rows = [{'code': f'SH.{600000+i}', 'market': 'a', 'name': '测试'} for i in range(16)]
    service = discovery.IntradayDiscovery(owner, manager, catalog=lambda exclude: rows)
    monkeypatch.setattr(discovery, 'shared_discovery_capacity', lambda run: 1)
    monkeypatch.setattr(discovery, 'quote_only_symbols', lambda: [])
    hot = {row['code'] for row in rows[-6:]}
    cutoff_30m = int(now.replace(minute=30).timestamp())
    fresh = [{'code': code, 'market': 'a', 'frequency': f, 'source_closed_at': cutoff_30m,
              **({'next_bar_buy_checks': ['3buy']} if f == '5m' else {})}
             for code in hot for f in ('5m', '30m')]
    urgent = rows[-1]['code']
    for period in fresh:
        if period["frequency"] == "5m":
            period["next_bar_buy_deadlines"] = {"3buy": cutoff + (300 if period["code"] == urgent else 600)}
    result = {'run_id':'old','results_through':6,'settings':settings,'verified_periods':fresh,
              'processed_symbols':[r for r in rows if r['code'] in hot]}
    service.rotation.resume('old')
    service.rotation.commit(result, 0, 'current', cutoff_30m)
    assert service.step() == 1
    body,opts = launched.pop()
    codes = [r['code'] for r in body['symbols']]
    assert len(codes) == len(set(codes)) == 8
    assert codes[0] == urgent
    assert set(codes[:4]) <= hot and not hot.intersection(codes[4:])
    assert service.status["next_bar_unassigned"] == 2
    assert service.status["next_bar_price_deadline"] == cutoff + 600
    assert all(opts['due_periods']['a:'+k] == (['5m'] if k in hot else settings['frequencies']) for k in codes)
    assert opts['external_notifications'] is False and opts['deadline_at'] == cutoff + 300
    assert 'seed' not in state and 'pending_notifications' not in state
    monkeypatch.setattr(discovery, 'shared_discovery_capacity', lambda run: 0)
    assert service.step() == 3
    assert service.status["next_bar_waiting"] == 6 and service.status["next_bar_price_deadline"] == cutoff + 300
    monkeypatch.setattr(discovery, 'shared_discovery_capacity', lambda run: 1)
    state['point_notifications']['other_frequencies'] = []
    assert service.step() == 1
    assert all(r['code'] not in hot for r in launched[-1][0]['symbols'])


def test_last_five_minute_close_can_be_checked_until_expiry():
    now = datetime(2026, 12, 3, 15, 9, tzinfo=discovery.CN)
    points = {'3buy'}
    assert discovery.notification_bar_cutoff(now, ['5m','30m'], points) == int(now.replace(minute=0).timestamp())
    assert discovery.notification_bar_cutoff(now, ['5m','30m'], set()) is None
    assert discovery.notification_bar_cutoff(now + timedelta(minutes=21), ['5m','30m'], points) is None

def test_joint_lock_recognises_new_center_and_checks_the_real_retest_low():
    import pandas as pd

    prices = [1000, 1200, 1100, 1300, 1050]
    units = [dict(unit_id=str(i), direction='up' if b>a else 'down', start_time=i, end_time=i+1,
                  start_tick=a, end_tick=b, low_tick=min(a,b), high_tick=max(a,b))
             for i,(a,b) in enumerate(zip(prices,prices[1:]))]
    leave = {'start_time': 4, 'end_time': 5, 'start_value': 10.50, 'end_value': 13.50}
    retest = {'start_time': 5, 'end_time': 6, 'start_value': 13.50, 'end_value': 12.75}
    frame = pd.DataFrame({'date':pd.to_datetime([4,5,6],unit='s',utc=True),
                          'low':[10.5,12.7,12.5], 'high':[10.6,13.5,13.]})
    snap = {'source_frequency':'5m','source_closed_at':7,'signal_policy_complete':True,
            'structure_price_quantum':'0.01','screening_segments':units,'unconfirmed_segment_tail':[leave,retest],
            'segment_construction':{'awaiting_confirmation_segments':2},
            'levels':[{'centers':[{'core':{'zg_price':20.}}], 'points':[]}]}
    assert next_bar_buy_checks(snap,frame=frame) == ['3buy']
    # 假设的三核心上沿为12，回试收盘仍在其上，盘中极值触及边界。
    frame.loc[2,'low'] = 12.
    assert next_bar_buy_checks(snap,frame=frame) == []
    frame.loc[2,'low'] = 12.5
    assert next_bar_buy_checks(snap,frame=frame.iloc[:2]) == []


def test_next_bar_priority_uses_the_whole_retest_not_just_the_last_price():
    import pandas as pd

    frame = pd.DataFrame({"date": pd.to_datetime([10, 20, 30], unit="s", utc=True), "low": [12., 10., 11.]})
    snap = dict(source_frequency="5m", signal_policy_complete=True, source_closed_at=30, structure_price_quantum="0.01",
                screening_segments=[dict(unit_id="leg", direction="up", end_time=10)],
                unconfirmed_segment_tail=[dict(start_time=10, end_time=30, start_value=12., end_value=11.)],
                segment_construction={"awaiting_confirmation_segments": 1},
                levels=[{"centers": [dict(pending_leave_unit_id="leg", expected_completion_point_type="3buy",
                                          core=dict(zg_tick=1000, zg_price=10.))], "points": []}])
    for low, expected in [(9.99, []), (10., []), (10.004, []), (10.005, ["3buy"])]:
        frame.loc[1, "low"] = low
        assert next_bar_buy_checks(snap, frame=frame) == expected
    assert not next_bar_buy_checks(snap, frame=frame.iloc[1:])


def test_joint_lock_checks_existing_parent_and_concurrently_confirmable_parent():
    import pandas as pd

    last = dict(unit_id='anchor',direction='down',start_time=1,end_time=3,start_tick=1600,end_tick=1400)
    leave = dict(start_time=3,end_time=5,start_value=14.,end_value=16.)
    retest = dict(start_time=5,end_time=7,start_value=16.,end_value=15.)
    frame = pd.DataFrame({'date':pd.to_datetime([3,4,5,6,7],unit='s',utc=True),
                          'low':[14.,14.3,15.8,15.1,15.], 'high':[14.4,15.8,16.,15.9,15.3]})
    level = {'centers':[], 'points':[{'point_type':'1buy','price_anchor_unit_id':'anchor','anchor_tick':1400}]}
    snap = {'source_frequency':'5m','source_closed_at':7,'signal_policy_complete':True,'structure_price_quantum':'0.01',
            'screening_segments':[last], 'unconfirmed_segment_tail':[leave,retest],
            'segment_construction':{'awaiting_confirmation_segments':2}, 'levels':[level]}
    assert next_bar_buy_checks(snap,frame=frame) == ['2buy']
    frame.loc[3,'low'] = 13.9
    assert next_bar_buy_checks(snap,frame=frame) == []
    assert next_bar_buy_checks(snap,frame=frame,include_weak_second=True) == ['2buy']
    level.update(points=[], centers=[{'envelope':{'dd_tick':2100}},
                 {'pending_leave_unit_id':'anchor','expected_completion_point_type':'3sell',
                  'core':{'zd_tick':1700,'zg_price':18.},'envelope':{'gg_tick':1900}}])
    assert next_bar_buy_checks(snap,frame=frame) == ['1buy','2buy']
    frame.loc[1,'high']=17.
    assert next_bar_buy_checks(snap,frame=frame) == []
