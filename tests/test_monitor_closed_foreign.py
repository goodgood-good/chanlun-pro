from datetime import datetime

import pytest
from chanlun.screening.markets import CN
from cl_app.services.signal_monitor import SignalMonitor


def plan_for(symbols, *, holdings=(), urgent=(), manual=()):
    now = int(datetime(2026, 12, 3, 14, 40, tzinfo=CN).timestamp())
    rows = [dict(market=key.split(':')[0], code=key.split(':')[1]) for key in symbols]
    cutoffs = {k:now if k.startswith('a:') else now-10*3600 for k in symbols}
    return {'symbols':rows, 'recent':{k for k in symbols if k.startswith('a:')}, 'now':now,
            'state':{'holding_symbols':holdings}, 'holdings_current':True, 'periods':{k:['5m'] for k in symbols},
            'targets':{k+':5m':stamp for k,stamp in cutoffs.items()}, 'cutoffs':cutoffs, 'cursor':0,
            'urgent':set(urgent), 'manual_checks':set(manual), 'period_costs':{}, 'capacity':16}


def chosen(plan):
    return {r['key'] for r in SignalMonitor._fair_batch(plan, 16)[0]}


def test_closed_us_history_cannot_share_live_a_batch_but_resumes():
    cn, us = 'a:SH.600100', 'us:AAPL.US'
    plan = plan_for([cn, us])
    assert chosen(plan) == {cn}
    plan['symbols'] = plan['symbols'][1:]
    assert chosen(plan) == {us}


@pytest.mark.parametrize('exception', ['held','urgent','manual','unknown','open','stale_holdings','fresh_foreign'])
def test_closed_history_deferral_preserves_monitor_exceptions(exception):
    cn = 'a:SH.600100'
    other = 'hk:00700.HK' if exception=='open' else 'us:AAPL.US'
    plan = plan_for([cn,other], holdings=[other] if exception=='held' else [],
                    urgent=[other] if exception=='urgent' else [], manual=[other] if exception=='manual' else [])
    if exception=='unknown':
        plan['targets'].pop(other+':5m')
    if exception=='stale_holdings':
        plan['holdings_current'] = False
    if exception=='fresh_foreign':
        plan['targets'][other+':5m'] = plan['now']-60
    assert chosen(plan) == {cn,other}
