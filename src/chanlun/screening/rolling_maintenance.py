"""在批次完成后核对后续窗口能复用的前缀证据，并限量执行维护。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from chanlun.persistence.file_lock import InterprocessLockTimeout, interprocess_file_lock
from chanlun.persistence.state_snapshot import read_state_json
from chanlun.screening.cache import (
    read_cache_payload,
    REPLAY_CHECKS, _save_source_input, _write_calculation_payload, input_fingerprint,
)
from chanlun.screening.markets import CN


ROLLING_PROOF_SCHEMA = 'screening-rolling-proofs-v1'


def proof_path(cache_path):
    path = Path(cache_path)
    return path.with_name(path.name.removesuffix('.json.gz') + '.rolling.json.gz')


def window_targets(settings, contexts):
    from chanlun.screening import runner
    from chanlun.screening import enabled
    from chanlun.exchange._lookback import get_lookback_timedelta
    if not enabled(settings) or '5m' not in settings.get('frequencies', []):
        return {}
    cutoff = contexts.get('5m', {}).get('cutoff')
    if type(cutoff) is not int:
        return {}
    closed = datetime.fromtimestamp(cutoff, CN)
    if (closed.hour, closed.minute) != (15, 0):
        return {}  # 保持午间分析不受后续窗口工作的干扰。
    for days in range(1, 15):
        future = runner._a_calendar_context(closed + timedelta(days=days), '5m',
            settings.get('recent_sessions', 5), settings.get('max_anchor_sessions', 20))
        stamp = future.get('cutoff')
        if type(stamp) is not int or stamp <= cutoff:
            continue
        future_closed = datetime.fromtimestamp(stamp, CN)
        start = min((future_closed - get_lookback_timedelta('5m', market='a')).date().isoformat(), future['history_from'])
        return {'5m': start}
    return {}  # 不可用的未来日历无法修改主扫描。


def prepare(stock, settings, contexts, run_dir, revision, result, targets):
    """可选的收盘后维护；所有失败情况不会影响交易结果。"""
    output = {'state': 'skipped', 'proofs': 0}
    try:
        if stock.get('market', 'a') != 'a' or stock.get('_monitor_periods', settings['frequencies']) != ['5m']:
            return output
        row = next(iter(result.get('rows', [])), {})
        if row.get('data_errors') or not row.get('input_fingerprint') or not targets.get('5m'):
            return output
        from chanlun.screening.markets import storage_symbol
        root = Path(run_dir).parent / 'analysis_cache'
        cached = read_cache_payload(root / f"{storage_symbol(stock['code'], 'a')}_5m.json.gz")
        source = cached.get('source_input') or {}
        if source.get('fingerprint') != row['input_fingerprint']:
            return output
        reviewed = {key:value for key,value in cached.get('reviewed', {}).items()
                    if not key.startswith(('point-preview:', 'consolidation-preview:'))
                    and all(value.get(name) is True for name in REPLAY_CHECKS)}
        if not reviewed:
            return output
        path = (root / source['file']).resolve()
        if path.parent != (root / 'inputs').resolve() or hashlib.sha256(path.read_bytes()).hexdigest() != source['sha256']:
            raise ValueError('Rolling input changed before pre-verification')
        import pandas as pd
        frame = pd.read_parquet(path)
        if input_fingerprint(frame, stock['code'], '5m') != source['fingerprint']:
            raise ValueError('Rolling input differs from its verified source')
        suspension = (row.get('data_quality') or {}).get('suspension_evidence')
        if suspension:
            frame.attrs['screening_suspensions'] = suspension
        prefix = frame.loc[frame.date >= datetime.fromisoformat(targets['5m']).replace(tzinfo=CN)].reset_index(drop=True)
        prefix.attrs = dict(frame.attrs)
        if not 200 <= len(prefix) < len(frame):
            return output
        target = proof_path(root / f"{storage_symbol(stock['code'], 'a')}_5m.json.gz")
        fingerprint = input_fingerprint(prefix, stock['code'], '5m')
        try:
            prior = read_cache_payload(target)
            prior_source = prior.get('source_input') or {}
            prior_path = (root / prior_source.get('file', '')).resolve()
            if (prior.get('schema') == ROLLING_PROOF_SCHEMA and prior.get('calculation_contract_revision') == cached.get('calculation_contract_revision')
                    and prior_source.get('fingerprint') == fingerprint and prior.get('reviewed')
                    and prior_path.parent == (root / 'inputs').resolve()
                    and hashlib.sha256(prior_path.read_bytes()).hexdigest() == prior_source.get('sha256')):
                return {**output, 'state': 'reused', 'proofs': len(prior.get('reviewed', {}))}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        from chanlun.screening import runner
        warm_inputs = {}
        base = {key:value for key,value in settings.items() if key != 'timeframe_policy'}
        warmed = runner.scan_symbol(stock, {**base, 'frequencies': ['5m']}, contexts, run_dir,
            cache_root=None, revision=revision, force_rebuild=True, _inputs=warm_inputs,
            _frozen_frames={'5m': prefix}, _publish_evidence=False)
        warmed_row = next(iter(warmed.get('rows', [])), {})
        if warmed_row.get('data_errors') or '5m' not in warm_inputs:
            return {**output, 'reason': 'unverified_prefix'}
        values = warm_inputs['5m']
        reviewed = {key:value for key,value in values['reviewed'].items()
                    if not key.startswith(('point-preview:', 'consolidation-preview:'))
                    and all(value.get(name) is True for name in REPLAY_CHECKS)}
        if not reviewed:
            return output
        payload = {'schema': ROLLING_PROOF_SCHEMA, 'reviewed': reviewed,
                   'calculation_revision': values['calculation_revision'],
                   'calculation_contract_revision': values['contract_revision'],
                   'source_input': _save_source_input(target, prefix, stock['code'], '5m'),
                   'window_start': int(prefix.date.iloc[0].timestamp()), 'created_at': time.time()}
        _write_calculation_payload(target, payload)
        return {**output, 'state': 'prepared', 'proofs': len(reviewed), 'bars': len(prefix),
                'window_start': payload['window_start']}
    except Exception as exc:
        return {**output, 'state': 'unavailable', 'error_type': type(exc).__name__}


REQUEST = "rolling_maintenance.request.json"
STATUS = "rolling_maintenance.status.json"


def eligible(row):
    structure = row.get("structure_counts", row)
    return (
        row.get("frequency") == "5m"
        and not row.get("data_errors")
        and bool(row.get("input_fingerprint"))
        and (
            structure.get("confirmed_buys", 0) > 0
            or structure.get("confirmed_sells", 0) > 0
            or bool(row.get("historical_confirmed"))
            or any(
                (item.get("alert") or item).get("status") == "confirmed"
                for item in row.get("consolidation_alerts", [])
            )
        )
    )


def launch(run_dir, request, contexts, stocks, revision):
    """仅提交当前完整扫描的提交方可安排未来可选工作。"""
    from chanlun.screening.calculation_revision import source_revision
    from chanlun.persistence.state_snapshot import write_json

    run_dir = Path(run_dir).resolve()
    try:
        if (
            not re.fullmatch(r"[a-f0-9]{64}", str(revision))
            or source_revision() != revision
            or not request.get("rolling_window_targets")
            or request.get("force_rebuild")
            or read_state_json(run_dir / "status.json").get("status") != "completed"
        ):
            return {"state": "skipped"}
        payload = {
            "schema": "screening-rolling-maintenance-v1",
            "source_revision": revision,
            "settings": request["settings"],
            "contexts": contexts,
            "targets": request["rolling_window_targets"],
            "compute_budget": request.get("compute_budget"),
            "stocks": [
                {
                    key: stock[key]
                    for key in ("code", "market", "name", "holding", "_monitor_periods")
                    if key in stock
                }
                for stock in stocks
                if stock.get("market", "a") == "a"
            ],
        }
        write_json(run_dir / REQUEST, payload, durable=True)
        write_json(
            run_dir / STATUS,
            {
                "state": "queued",
                "completed": 0,
                "total": None,
                "source_revision": revision,
            },
        )
        flags = (
            subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
            if os.name == "nt"
            else 0
        )
        environment = dict(os.environ)
        source_root = str(Path(__file__).resolve().parents[2])
        environment["PYTHONPATH"] = source_root + (
            os.pathsep + environment["PYTHONPATH"]
            if environment.get("PYTHONPATH")
            else ""
        )
        with (run_dir / "rolling_maintenance.log").open("ab") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "chanlun.screening.rolling_maintenance",
                    "--run-dir",
                    str(run_dir),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=flags,
                cwd=Path(__file__).resolve().parents[3],
                env=environment,
            )
        return {
            "state": "scheduled",
            "pid": process.pid,
            "status_file": STATUS,
            "workers": 2,
        }
    except Exception as exc:
        return {"state": "unavailable", "error_type": type(exc).__name__}


def _worker(connection):
    from chanlun.screening.compute_capacity import compute_slot, MaintenanceDeferred
    from chanlun.screening.worker_transport import JobInputReader, store_reply

    reader = JobInputReader()
    try:
        while (message := connection.recv()) is not None:
            task = reader.load(message)
            stock = task["stock"]
            began = time.monotonic()
            try:
                with compute_slot(task["request"], task["run_dir"]):
                    outcome = prepare(
                        stock,
                        task["settings"],
                        task["contexts"],
                        task["run_dir"],
                        task["revision"],
                        {"rows": [stock["_rolling_source"]]},
                        task["request"]["rolling_window_targets"],
                    )
            except MaintenanceDeferred:
                outcome = {"state": "deferred", "proofs": 0}
            result = {
                "market": stock.get("market", "a"),
                "code": stock["code"],
                "name": stock["name"],
                "rows": [],
                "requested_frequencies": ["5m"],
                "maintenance": outcome,
                "seconds": round(time.monotonic() - began, 3),
            }
            connection.send(store_reply(task, result, prefer_inline=True))
    except (EOFError, BrokenPipeError):
        pass
    finally:
        connection.close()


def execute(run_dir):
    from chanlun.screening.calculation_revision import source_revision
    from chanlun.persistence.state_snapshot import write_json
    from chanlun.screening.worker_pool import ReusableWorkerPool
    from chanlun.screening.worker_lifetime import process_identity

    run_dir = Path(run_dir).resolve()
    state = {
        "state": "starting",
        "started_at": time.time(),
        "completed": 0,
        "total": 0,
        "prepared": 0,
        "reused": 0,
        "failed": 0,
    }
    pool = None
    try:
        # 不同完成的扫描不能运行竞争的预热池。
        with interprocess_file_lock(
            run_dir.parent / "rolling_maintenance.lock", timeout_seconds=0.1
        ):
            request = read_state_json(run_dir / REQUEST)
            if request.get("schema") != "screening-rolling-maintenance-v1":
                raise ValueError("Invalid rolling maintenance request")
            revision = request["source_revision"]
            if revision != source_revision():
                state["state"] = "obsolete"
                return
            if read_state_json(run_dir / "status.json").get("status") != "completed":
                raise ValueError("Selection must be completed before maintenance")
            index = {(s.get("market", "a"), s["code"]): s for s in request["stocks"]}
            tasks = []
            for line in (
                (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
            ):
                result = json.loads(line)
                stock = index.get((result.get("market", "a"), result["code"]))
                if stock is None:
                    continue
                for row in result.get("rows", []):
                    if eligible(row):
                        source = {
                            key: row[key]
                            for key in (
                                "frequency",
                                "input_fingerprint",
                                "data_quality",
                            )
                            if key in row
                        }
                        tasks.append(
                            {
                                **stock,
                                "_monitor_periods": ["5m"],
                                "_rolling_source": source,
                            }
                        )
            identity = process_identity(os.getpid())
            state.update(
                state="running",
                total=len(tasks),
                source_revision=revision,
                pid=os.getpid(),
                process_birth=identity.get("birth"),
                workers=2,
            )
            write_json(run_dir / STATUS, state)
            execution = {
                "rolling_window_targets": request["targets"],
                "compute_budget": request.get("compute_budget"),
                "background_maintenance": True,
            }
            pool = ReusableWorkerPool(revision, worker_target=_worker)
            for result, _ in pool.scan(
                tasks,
                request["settings"],
                request["contexts"],
                run_dir,
                2,
                revision,
                request=execution,
            ):
                if result is not None:
                    state["completed"] += 1
                    outcome = (result.get("maintenance") or {}).get(
                        "state", "unavailable"
                    )
                    if outcome in ("prepared", "reused"):
                        state[outcome] += 1
                    elif outcome == "unavailable":
                        state["failed"] += 1
                    elif outcome == "deferred":
                        state["deferred"] = state.get("deferred", 0) + 1
                state.update(
                    updated_at=time.time(),
                    elapsed_seconds=round(time.time() - state["started_at"], 1),
                )
                write_json(run_dir / STATUS, state)
            state["state"] = (
                "completed" if state["completed"] == state["total"] else "cancelled"
            )
    except InterprocessLockTimeout:
        state["state"] = "already_running"
    except Exception as exc:
        state.update(state="failed", error_type=type(exc).__name__, error=str(exc))
    finally:
        if pool is not None:
            try:
                pool.close()
            except Exception as exc:
                state.update(state="failed", error_type=type(exc).__name__)
        state.update(
            finished_at=time.time(),
            elapsed_seconds=round(time.time() - state["started_at"], 1),
        )
        write_json(run_dir / STATUS, state)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    from chanlun.screening.rolling_maintenance import execute as run

    run(parser.parse_args().run_dir)
