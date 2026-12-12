from chanlun.screening.period_tasks import full_market_order
from cl_app.services.intraday_discovery import Rotation
from cl_app.services.screening import validate_settings


def test_daily_order_still_checks_everyone_and_uses_only_verified_same_close(tmp_path):
    rotation = Rotation(tmp_path / "discovery" / "coverage.sqlite3")
    cutoff = 10000
    stocks = [{"market": "a", "code": code} for code in ("SH.600000", "SH.600001", "SH.600002", "SH.600003")]
    periods = [dict(stock, frequency="5m", next_bar_buy_checks=[], source_closed_at=cutoff) for stock in stocks]
    periods[1]["source_closed_at"] -= 300
    periods[2]["evaluation_partial"] = True
    stocks[3]["holding"] = True
    rotation.observe_screening(periods)
    verified = set(rotation.verified_close_codes(cutoff))
    assert verified == {"SH.600000","SH.600003"}
    ordered = full_market_order(stocks, validate_settings({"scope":"all_a"}), cutoff, verified_at_close=verified)
    assert ordered[0] == stocks[3] and ordered[-1]["code"] == stocks[0]["code"]
    assert ordered[-1]["_screened_close_5m"] == cutoff
    assert {s["code"] for s in ordered} == {s["code"] for s in stocks}


def test_prepared_rechecks_yield_to_newly_ready_ordinary_stocks(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from chanlun.screening import worker_pool
    from chanlun.screening.period_tasks import period_tasks

    cutoff = 10000
    checked = {'market':'a', 'code':'SH.600001'}
    unseen = {'market':'a', 'code':'SZ.000002'}
    holding = {'market':'a', 'code':'SH.600003', 'holding':True}
    watch = {'market':'a', 'code':'SH.600004', 'origin':'watchlist'}
    settings = validate_settings({'scope':'all_a'})
    served = {s['code']:cutoff for s in (checked, holding, watch)}
    ordered = full_market_order([checked, unseen, holding, watch], settings, cutoff,
                                last_served=served, verified_at_close=set(served))
    assert [s['code'] for s in ordered] == [holding['code'], watch['code'], unseen['code'], checked['code']]
    assert [s['code'] for s in ordered if s.get('_screened_close_5m') == cutoff] == [checked['code']]
    tasks = period_tasks(ordered, ['5m','30m'])
    # 先到的已核验代码可以占用空闲槽；新一批股票就绪后无需等待该代码的另一周期。
    arrivals = iter([([tasks[-2:]], False), ([tasks[:-2]], True)])
    pool = worker_pool.ReusableWorkerPool('test-revision', revision_reader=lambda: 'test-revision')
    conn = SimpleNamespace(send=lambda message: None)
    slot = {'connection':conn, 'process':SimpleNamespace(is_alive=lambda:True), 'tasks':0,
            'stock':None, 'affinity_id':'test-slot'}
    monkeypatch.setattr(pool, '_start', lambda: slot)
    monkeypatch.setattr(worker_pool, 'wait_connections', lambda connections, timeout: connections)
    def reply(slot, settings, directory):
        stock = slot['stock']
        return {'code': stock['code'], 'rows':[], 'frequency': stock['_monitor_periods'][0]}, None
    monkeypatch.setattr(pool, '_read_slot_reply', reply)
    try:
        out = [(result['code'], result['frequency']) for result, _ in pool.scan(tasks, settings, {}, tmp_path,
               1, 'test-revision', request={'scheduled_cutoff':cutoff}, ready_source=lambda:next(arrivals)) if result]
    finally:
        pool.slots.clear()
        pool.close()
    assert out == [(checked['code'],'5m'), *((s['code'],f) for s in (holding,watch,unseen) for f in ('5m','30m')),
                   (checked['code'],'30m')]


def test_attempt_history_is_not_a_verified_close(tmp_path):
    cutoff = 600
    settings = validate_settings({'scope':'all_a'})
    stock = {'market':'a','code':'SH.600001'}
    rotation = Rotation(tmp_path / 'coverage.sqlite3')
    assert rotation.verified_close_codes(cutoff) == []
    rotation.observe_screening([{**stock,'frequency':'5m','source_closed_at':cutoff-300,'next_bar_buy_checks':[]}])
    verified = rotation.verified_close_codes(cutoff)
    assert not verified
    ordered = full_market_order([stock], settings, cutoff, last_served={stock['code']:cutoff}, verified_at_close=verified)
    assert ordered == [stock]


def test_resume_keeps_frozen_closing_queue_and_one_result_per_period(tmp_path):
    import json
    from chanlun.persistence.state_snapshot import write_json
    from chanlun.screening.period_tasks import period_tasks
    from chanlun.screening.worker_transport import store_job
    from cl_app.services.screening_resume import prepare

    directory = tmp_path / ('a' * 32)
    directory.mkdir()
    cutoff = 10000
    settings = validate_settings({'scope':'all_a'})
    stocks = [{'code':c, 'market':'a'} for c in ('SH.600001','SZ.000002')]
    universe = full_market_order(stocks, settings, cutoff, verified_at_close={'SH.600001'})
    jobs = period_tasks(universe, settings['frequencies'])
    request = {'settings':settings, 'scheduled_cutoff':cutoff, 'incremental_periods':True,
               'run_id':directory.name, 'verified_close_codes':['SH.600001'], 'observed_at':'2026-12-03T15:10:00+08:00'}
    state = {**request, 'completed':1, 'total':len(jobs), 'source_revision':'test'}
    write_json(directory / 'universe.json', universe)
    transport_request = {k:v for k,v in request.items() if k!='verified_close_codes'}
    store_job(jobs, settings, {}, directory, 'test', transport_request)
    failed = {'code':'SH.600001', 'market':'a', 'error':'source_failed',
              'requested_frequencies':['5m'], 'rows':[]}
    (directory / 'results.jsonl').write_text(json.dumps(failed)+'\n',encoding='utf8')
    _, remaining, _, counts, _ = prepare(directory, state, request, 'test')
    assert counts['error_count'] == 1 and len(remaining) == 3
    assert [(s['code'],s['_monitor_periods']) for s in remaining if s.get('_screened_close_5m')==cutoff] == [
        ('SH.600001',['30m'])]
