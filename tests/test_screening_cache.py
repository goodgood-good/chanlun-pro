"""从选股入口验证缓存归属、冷回放和并发发布。"""

import gzip
import json
from copy import deepcopy
from types import SimpleNamespace
import os
from pathlib import Path

import pytest

from chanlun.screening import cache, cache_retention, runner, runtime_cache
from chanlun.screening.markets import market_context, storage_symbol
from tests.test_structure_pipeline import sample_frame


@pytest.mark.parametrize(("field", "wrong"), [
    ("source_engine", "outdated"), ("symbol", "OTHER"), ("source_frequency", "1m"),
])
def test_cached_selection_must_belong_to_current_snapshot(tmp_path, field, wrong):
    code, freq = "FIXTURE", "5m"
    frame = sample_frame().iloc[:240].copy()
    context = market_context("currency", code, frame.date.iloc[-1].to_pydatetime(), freq, 20, 30)
    settings = {"strategy": "direct_structural", "alert_mode": "native_center_signals", "frequencies": [freq],
                "point_types": list(runner.POINT_TYPES), "structural_levels": [0]}
    folder = tmp_path / "cache"
    def scan():
        reply = runner.scan_symbol({"market": "currency", "code": code, "name": code}, settings, {freq: context},
                                   tmp_path, cache_root=folder, revision="offline", _frozen_frames={freq: frame})
        row, = reply["rows"]
        assert not row.get("error") and not row["data_errors"]
        return row

    assert scan()["selection_reused"] is False
    assert scan()["selection_reused"] is True
    path = folder / (storage_symbol(code, "currency") + "_5m.json.gz")
    payload = json.loads(json.loads(gzip.decompress(path.read_bytes()))["payload"])
    payload["snapshot"][field] = wrong
    cache._write_calculation_payload(path, payload)
    corrected = scan()
    assert corrected["selection_reused"] is False and corrected["calculation_reused"] is False
    assert scan()["selection_reused"] is True


def test_append_reads_old_calculation_once_and_rechecks_the_source(tmp_path, monkeypatch):
    code, freq = "FIXTURE", "5m"
    data = sample_frame().iloc[:241].copy()
    settings = {"strategy": "direct_structural", "alert_mode": "native_center_signals", "frequencies": [freq],
                "point_types": list(runner.POINT_TYPES), "structural_levels": [0]}
    folder = tmp_path / "cache"
    path = folder / (storage_symbol(code, "currency") + "_5m.json.gz")
    index = path.with_suffix(".input-ref.json")

    def scan(frame):
        context = market_context("currency", code, frame.date.iloc[-1].to_pydatetime(), freq, 20, 30)
        row, = runner.scan_symbol({"market": "currency", "code": code, "name": code}, settings, {freq: context},
                                  tmp_path, cache_root=folder, revision="offline", _frozen_frames={freq: frame},
                                  _publish_evidence=False)["rows"]
        assert not row.get("error") and not row["data_errors"]
        return row

    assert not scan(data.iloc[:-1])["calculation_reused"]
    stale_index = index.read_bytes()
    reads = []
    read = cache.read_cache_payload
    monkeypatch.setattr(cache, "read_cache_payload", lambda p: reads.append(p) or read(p))
    assert not scan(data)["calculation_reused"]
    assert reads.count(path) == 1
    index.write_bytes(stale_index)
    assert scan(data)["calculation_reused"]
    index.unlink()
    assert scan(data)["calculation_reused"]
    payload = read(path)
    payload["source_input"]["fingerprint"] = "0" * 64
    cache._write_calculation_payload(path, payload)
    assert not scan(data)["calculation_reused"]
    assert scan(data)["calculation_reused"]


def test_cache_encoding_remains_verifiable_and_reads_legacy_json(tmp_path):
    import hashlib

    path = tmp_path / "fixture.json.gz"
    value = {"label": "离线行情", "ticks": [2**95, -2**95, 0.0000001], "date": "2020-10-10"}
    cache._write_calculation_payload(path, value)
    raw = gzip.decompress(path.read_bytes())
    assert json.loads(json.loads(raw)["payload"]) == value
    assert cache.read_cache_payload(path, max_bytes=len(raw)) == value
    with pytest.raises(ValueError, match="上限"):
        cache.read_cache_payload(path, max_bytes=len(raw) - 1)
    old = json.dumps(value)
    wrapper = {"payload": old, "sha256": hashlib.sha256(old.encode()).hexdigest()}
    path.write_bytes(gzip.compress(json.dumps(wrapper).encode("utf-16")))
    assert cache.read_cache_payload(path) == value
    wrapper["payload"] += " "
    path.write_bytes(gzip.compress(json.dumps(wrapper).encode()))
    with pytest.raises(ValueError, match="摘要"):
        cache.read_cache_payload(path)
    with pytest.raises(ValueError):
        cache._write_calculation_payload(path, {"bad": float("nan")})


def test_confirmation_replay_is_cold_even_inside_incremental_scope(tmp_path, monkeypatch):
    from chanlun.cl_utils import strict_chart_runtime
    frame = sample_frame().iloc[:240].copy()
    create = strict_chart_runtime.build_strict_chart_cd
    created = []
    def tracked(*args, **kwargs):
        result = create(*args, **kwargs)
        created.append(result.cd)
        return result
    monkeypatch.setattr(strict_chart_runtime, "build_strict_chart_cd", tracked)
    with runtime_cache.incremental_snapshot_scope(tmp_path, "offline"):
        live = runner.snapshot_for(frame, "FIXTURE", "5m")
        cold = runner._replay_snapshot(frame, "FIXTURE", "5m")
    assert live["levels"] == cold["levels"]
    assert len(created) == 2 and created[0] is not created[1]


@pytest.mark.parametrize("periods", [["5m"], ["30m"], ["5m", "30m"], ["30m", "5m"]])
def test_only_requested_periods_read_data(tmp_path, monkeypatch, periods):
    from cl_app.services.screening import validate_settings
    from chanlun.screening import POLICY
    from chanlun.screening.period_tasks import period_tasks
    code = "FIXTURE"
    frame = sample_frame().iloc[:240].copy()
    settings = validate_settings({"scope":"all_a", "frequencies": periods})
    fetched = []
    def fetch(symbol, period, context):
        fetched.append(period)
        return frame
    monkeypatch.setattr(runner, "fetch_frame", fetch)
    stock = {"market": "currency", "code": code, "name": code}
    contexts = {p: market_context("currency", code, frame.date.iloc[-1].to_pydatetime(), p, 20, 30) for p in periods}
    reply = runner.scan_symbol(stock, settings, contexts, tmp_path)
    assert fetched == periods
    assert {r["frequency"] for r in reply["rows"]} == set(periods)
    assert all(r["timeframe_policy"] == POLICY for r in reply["rows"])
    assert {task["_monitor_periods"][0] for task in period_tasks([stock], periods)} == set(periods)
    assert validate_settings({"scope":"all_a"})["frequencies"] == ["5m", "30m"]
    for invalid in ([], ["1m"], ["5m", "1m"], ["30m", "30m"]):
        with pytest.raises(ValueError):
            validate_settings({"scope":"all_a", "frequencies": invalid})
        with pytest.raises(ValueError):
            runner.scan_symbol(stock, {**settings, "frequencies": invalid}, {}, tmp_path)
    assert fetched == periods


def test_cleanup_protects_the_published_winners_input(tmp_path, monkeypatch):
    folder = tmp_path / "inputs"
    folder.mkdir()
    cache_path = tmp_path / "stock.json.gz"
    files = [folder/(ch*64+"."+ch*16+".parquet") for ch in ("a", "b")]
    for file in files:
        file.write_bytes(b"frozen")
    loser, winner = [{"source_input": {"file": f.relative_to(tmp_path).as_posix()}} for f in files]
    replace = os.replace
    overwritten = False
    def interleave(src, dst):
        nonlocal overwritten
        replace(src, dst)
        if Path(dst) == cache_path and not overwritten:
            overwritten = True
            cache._write_calculation_payload(cache_path, winner)
    monkeypatch.setattr(os, "replace", interleave)
    cache._write_calculation_payload(cache_path, loser)
    result = cache_retention.prune_inputs(tmp_path, keep_days=0, grace_seconds=0)
    assert not result["error"] and result["removed"] == 1
    assert files[1].exists() and not files[0].exists()

def test_monitor_rotates_both_periods_and_preserves_an_independent_buy():
    from cl_app.services.signal_monitor import SignalMonitor
    from cl_app.services.screening_pool_recovery import live_buy_verdict, merge_buy_proofs, pool_proof
    key, revision = 'a:SH.600000', 'offline'
    stock = {'market': 'a', 'code': 'SH.600000'}
    state = {'seed': {'settings': {'frequencies': ['5m','30m']}}, 'holding_symbols': [key],
             'selection_checks': {}, 'signals': {}}
    targets = {f'{key}:5m': 1200, f'{key}:30m': 1200}
    plan = {'symbols': [stock], 'periods': {key: ['5m', '30m']}, 'targets': targets, 'urgent': set(),
            'recent': [key], 'cursor': 0, 'state': state, 'now': 1300}
    first, cursor, turn = SignalMonitor._fair_batch(plan, 1)
    plan['cursor'] = cursor
    state['monitor_critical_cursor'] = turn
    second, _, _ = SignalMonitor._fair_batch(plan, 1)
    assert {first[0]['frequency'], second[0]['frequency']} == {'5m', '30m'}
    proof = merge_buy_proofs(pool_proof({'cutoff': 900}, '5m'), pool_proof({'cutoff': 950}, '30m'))
    state['selection_checks'][key+':5m'] = {'cutoff': 1200, 'revision': revision, 'error': False, 'identities': []}
    assert live_buy_verdict(state, key, revision, proof) is None
    state['selection_checks'][key+':30m'] = {'cutoff': 1000, 'revision': revision, 'error': False, 'identities': ['buy']}
    state['signals']['buy'] = {**stock, 'frequency': '30m', 'point_type': '2buy', 'point_status': 'confirmed',
                               'stage': 'confirmed', 'source_closed_at': 1000}
    assert live_buy_verdict(state, key, revision, proof) is True
    state['selection_checks'][key+':30m']['identities'] = []
    assert live_buy_verdict(state, key, revision, proof) is False

def test_frozen_batch_counts_confirmed_points_separately_from_pending_and_previous(tmp_path, monkeypatch):
    from cl_app.services import screening_workbench as wb
    from cl_app.services.screening_rollover import RollingDisplay
    from chanlun.screening.interval_evidence import ARCHIVED_POLICY, NONHOLDING_BUY

    run = "1" * 32
    def item(point_id, kind, *, frequency="5m", market="a", status="confirmed"):
        return {"code": "SAME", "market": market, "frequency": frequency,
                "timeframe_policy": ARCHIVED_POLICY, "operating_role": "trade",
                "selection_status": status, "evidence_verified": True, "evidence_available": True,
                "point": {"point_id": point_id, "point_type": kind, "status": "confirmed",
                          "anchor_at": 10, "anchor_price": 20, "available_at": 50}}

    buy = {**item("buy", "1buy"), "confirmation_mode": NONHOLDING_BUY}
    thirty = {**buy, "frequency": "30m"}
    sell = item("sell", "3sell")
    other_market = {**sell, "market": "us"}
    pending = item("waiting", "2sell", status="approaching")
    payload = {"run_id": run, "status": "completed", "source_current": False,
               "frozen_native_review": True, "runtime_current": True,
               "selected": [buy, thirty, sell, other_market, deepcopy(sell)], "observations": [pending],
               "settings": {"frequencies": ["5m", "30m"]}, "completed": 4, "results_through": 4}
    monkeypatch.setattr(wb, "manager", SimpleNamespace(
        root=tmp_path, results=lambda **kw: kw["project"](payload)))
    monkeypatch.setattr(wb, "_sector_catalog", lambda: ([{"sector_id":"one","sector_name":"板块"}], {"one":["SAME"]}, None))
    monkeypatch.setattr(wb, "_live_rows", lambda rows,*a,**kw:(rows,0,0,0))
    for compact in (True, False):
        result = wb.dashboard(compact=compact)
        assert result["status"]["previous_result_count"] == 0
        assert result["point_counts"] == {"1buy":2,"3sell":2}
        assert result["stage_counts"] == {"confirmed":4,"approaching":1}
        assert len({row["id"] for row in result["candidates"]}) == 5
        assert result["sectors"][0]["signal_count"] == 3
    display = RollingDisplay(tmp_path)
    display.snapshot = {"run_id": "2"*32, "rows": [wb._current_rows({"selected":[buy]}, "2"*32)[0]]}
    display.loaded = True
    running = {**payload, "status":"running","frozen_native_review":False,"source_current":False}
    rows,_ = display.merge(running, [], project=lambda *a:[], live_filter=lambda rows,*a:(rows,0,0,0))
    assert len(rows)==1 and rows[0]["refresh_state"]=="pending"

def test_missing_recheck_evidence_is_not_a_verified_exit(monkeypatch):
    from cl_app.services import screening_workbench as wb
    from cl_app.services.signal_monitor import _signal_identity, service
    row = {"market": "a", "code": "SAME", "frequency": "30m", "source_closed_at": 50,
           "point": {"point_id": "buy"}}
    identity = _signal_identity(row)
    period = {"cutoff": 50, "checked_at": 60, "identities": [], "error": False}
    monkeypatch.setattr(service, "selection_overlay", lambda *a: {"a:SAME:30m":period})
    for partial in ({"error": True, "failed_cutoff": 80}, {"unverified_identities": [identity]},
                    {"pending_identities": [identity]}, {"identities": None}):
        original = period.copy()
        period.update(partial)
        kept, removed, _, uncertain = wb._live_rows([dict(row)], "run", "rules", preserve_unverified=True)
        assert removed == 0 and uncertain == 1 and kept[0]["refresh_state"] == "limited"
        period.clear()
        period.update(original)
    kept, removed, _, uncertain = wb._live_rows([dict(row)], "run", "rules", preserve_unverified=True)
    assert (kept, removed, uncertain) == ([], 1, 0)
    period["identities"] = [identity]
    kept, removed, _, uncertain = wb._live_rows([dict(row)], "run", "rules")
    assert removed == uncertain == 0 and kept[0]["latest_recheck_closed_at"] == 50
