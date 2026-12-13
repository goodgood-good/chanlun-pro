"""在后台按限定范围执行选股。调度、图表缓存预热和交易执行不属于此入口。"""

from __future__ import annotations

from chanlun.core import STRUCTURE_ENGINE
from chanlun.screening import POLICY, independent_selection, selection_periods
from chanlun.screening.calculation_revision import source_revision
from chanlun.persistence.state_snapshot import write_json

from collections import Counter
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import time
import traceback

from chanlun.screening.markets import CN, frame_gaps, frame_quality, trading_context, validate_frame
from chanlun.screening.rules import POINT_TYPES, _audit_validated_points
from chanlun.screening.cache import (
    REPLAY_CHECKS, calculation_key, candidate_signature, input_fingerprint,
    read_calculation, write_calculation, read_selection, saved_selection, selection_key, published_input_matches,
)
from chanlun.screening.sessions import suspension_evidence
from chanlun.screening import MarketDataContractError
from chanlun.screening.markets import validation_scope
from chanlun.screening.runtime_cache import replay_scope, replay_snapshot
from chanlun.screening import runtime_cache
from chanlun.screening.closing_bar import completed_input_scope, verify_completed_input, record_download

import requests

_EXCHANGE = None
DIRECT_STRATEGY = "direct_structural"
SYMBOL_TIMEOUT_SECONDS = 180
CATALOG_TIMEOUT_SECONDS = 60


class ScreeningCancelled(Exception):
    """取消是终端状态，不是失败的数据计算。"""


class ScreeningTimeBudget(Exception):
    """当预定的扫描任务期限结束时，必须释放相关资源。"""


def time_budget_expired(request):
    deadline = request.get('deadline_at')
    return deadline is not None and time.time() >= deadline


def is_a_share(stock: dict) -> bool:
    code = stock.get("code", "")
    return (stock.get("type") == "stock_cn" and bool(re.fullmatch(
        r"(?:SH\.(?:60[0135]|68[89])\d{3}|SZ\.(?:00[0123]|30[01])\d{3}|BJ\.\d{6})", code)))


def _catalog_code(market, code):
    if market == 'a':
        left, _, right = code.upper().partition('.')
        exchanges = {'SH', 'SZ', 'BJ'}
        if left in exchanges and re.fullmatch(r'[0-9]{6}', right):
            return f'{left}.{right}'
        if right in exchanges and re.fullmatch(r'[0-9]{6}', left):
            return f'{right}.{left}'
    return code


def _official_stock_info(code):
    try:
        info = _exchange().stock_info(code)
    except Exception:
        return None
    if (isinstance(info, dict) and info.get('code') == code
            and isinstance(info.get('name'), str) and info['name'].strip()):
        return info
    return None


def snapshot_for(frame, code, frequency, *, include_consolidation=False):
    """对已完成且已标注标签的筛查数据进行处理，包括“回放”功能。"""
    from chanlun.screening.runtime_cache import runtime_for_snapshot
    with runtime_for_snapshot(frame, code, frequency) as runtime:
        return _snapshot_from_runtime(frame, code, frequency, runtime,
                                      include_consolidation=include_consolidation)


def _replay_snapshot(frame, code, frequency, *, include_consolidation=False):
    return replay_snapshot(snapshot_for, frame, code, frequency, include_consolidation=include_consolidation)


def _snapshot_from_runtime(frame, code, frequency, runtime, *, include_consolidation=False):
    from chanlun.cl_utils.tv_chart import cl_data_to_tv_chart
    market = frame.attrs.get("screening_market", "a")
    if runtime.cd is None:
        raise ValueError(f"{runtime.error_code}: {runtime.error_message}")
    facts_only = runtime_cache.presentation_mode() is not None
    options = {'_facts_only':True} if facts_only else {}
    chart = cl_data_to_tv_chart(frame, {"chart_show_bi": "1", "chart_show_xd": "1", "chart_show_fx": "1"},
                               market=market, code=code, frequency=frequency, strict_runtime=runtime, **options)
    if chart.get("strict_structure_mode") != "replace":
        raise ValueError(f"chart evidence unavailable: {chart.get('strict_structure_error')}")
    snapshot = chart["strict_structure"]
    snapshot["source_started_at"] = int(frame.date.iloc[0].timestamp())
    from .closing_bar import snapshot_provenance
    repair = snapshot_provenance(frame)
    if repair:
        snapshot['history_repair'] = repair
    # 请保持从筛选运行时开始的相同显示布局。证据视图不得使用后续算法或输入数据来重新构建历史记录中的线条。
    if not facts_only:
        snapshot["chart"] = {k: v for k, v in chart.items()
                             if k in ("fxs", "bis", "xds") or k.startswith(("macd_", "higher_macd_"))}
    else:
        runtime_cache.register_presentation(snapshot)
    if snapshot.get("analysis_scope") != "native_centers" or snapshot.get("source_engine") != STRUCTURE_ENGINE:
        raise ValueError("retired recursive chart scope cannot enter screening")
    from chanlun.core.segment_evidence import unit_payload
    snapshot['screening_segments'] = [unit_payload(unit) for unit in runtime.cd.get_segment_units()]
    if not snapshot.get('signal_policy_complete'):
        # 不要从部分证书集推断出负信号或中枢序数，并且永远不要用参考引擎重新计算中枢。
        snapshot['native_consolidation_alerts'] = []
        snapshot['native_consolidation_error'] = snapshot.get('signal_policy_error')
        return snapshot
    if include_consolidation:
        from chanlun.screening.consolidation import build_native_consolidation_alerts
        quantum = Decimal(str(snapshot["structure_price_quantum"]))
        try:
            consolidation_strength = runtime.cd.structure_strength()
        except (AttributeError, TypeError, ValueError) as exc:
            consolidation_strength = None
            snapshot["native_consolidation_error"] = f"MACD evidence unavailable: {type(exc).__name__}"
        structure = runtime.cd.structure_analysis()
        units = structure.units
        centers = structure.center_result.signal_centers
        cutoff = runtime.cd._strict_as_of()
        alerts = build_native_consolidation_alerts(
            units, centers,
            consolidation_strength, as_of=cutoff,
            source_membership={
                center['center_id']: snapshot['source_causal_evidence']['pivots'].get(center.get('native_id'))
                for center in snapshot['levels'][0].get('centers', ())
            },
        )
        snapshot["native_consolidation_alerts"] = [
            {**alert, "anchor_price": float(alert["anchor_tick"] * quantum)} for alert in alerts
        ]
    return snapshot


def _exchange():
    global _EXCHANGE
    if _EXCHANGE is None:
        from chanlun.exchange.exchange_qmt import ExchangeQMT
        _EXCHANGE = ExchangeQMT()
    return _EXCHANGE


def _resolve_suspensions(frame, code, context):
    if frame is None or frame.empty or any(e not in {"STALE_DATA", "NO_VOLUME"} for e in validate_frame(frame, context)):
        return frame
    try:
        missing = frame_gaps(frame, context, int(frame.date.iloc[0].timestamp()), raw=True)
        if not missing:
            return frame
        evidence = suspension_evidence(code, missing[0], context["cutoff"])
        frame.attrs.pop("screening_suspensions", None)
        frame.attrs.pop("_screening_session_error", None)
        if evidence["intervals"]:
            frame.attrs["screening_suspensions"] = evidence
    except (requests.RequestException, ValueError, OSError) as exc:
        frame.attrs.pop("screening_suspensions", None)
        frame.attrs["_screening_session_error"] = f"{type(exc).__name__}: {exc}"
    return frame


def fetch_frame(code, frequency, context, *, repair_from=None):
    if context.get("market", "a") != "a":
        from chanlun.screening.markets import external_frame
        return external_frame(code, frequency, context)
    closed_at = datetime.fromtimestamp(context["cutoff"], CN)
    end = closed_at.strftime("%Y-%m-%d %H:%M:%S")
    exchange = _exchange()
    # 保持适配器的正常结构回溯，但当交易日设置超过自然日默认值时，需扩展回溯范围。
    # 两端必须使用相同的封闭市场时钟。午夜时分或节假日期间，时钟不应截断不变的输入数据，也不应改变现有的信号。
    start = min(exchange.get_start_date_by_frequency(frequency, as_of=closed_at)[:8],
                context["history_from"].replace("-", ""))
    if repair_from is not None:
        start = min(start, datetime.fromtimestamp(repair_from, CN).strftime("%Y%m%d"))
        frame = exchange.klines(code, frequency, start_date=start, end_date=end,
                                args={"exact_end": True, 'local_only':True})
        return record_download(_resolve_suspensions(frame, code, context), code, frequency, context)
    args = {"exact_end": True, "skip_download": True, 'local_only':True}
    frame = exchange.klines(code, frequency, start_date=start, end_date=end, args=args)
    errors = validate_frame(frame, context)
    if ('STALE_DATA' in errors and context.get('live_updates')
            and exchange.ensure_live_kline_subscription(code, frequency) is True):
        frame = exchange.klines(code, frequency, start_date=start, end_date=end, args=args)
        errors = validate_frame(frame, context)
    if not errors:
        frame = _resolve_suspensions(frame, code, context)
        quality = frame_quality(frame, context)
        if quality['errors'] == ['DATA_GAPS'] and frequency in {'5m', '30m'}:
            from .closing_bar import fill_closed_gaps
            missing = frame_gaps(frame, context, int(frame.date.iloc[0].timestamp()))
            if missing:
                first = datetime.fromtimestamp(missing[0], CN).strftime('%Y%m%d')
                last = datetime.fromtimestamp(missing[-1], CN).strftime('%Y-%m-%d %H:%M:%S')
                try:
                    finer = exchange.klines(code, '1m', start_date=first, end_date=last,
                        args={'exact_end': True, 'skip_download': True, 'local_only': True})
                    repaired = fill_closed_gaps(frame, finer, missing, code=code, frequency=frequency)
                    if not validate_frame(repaired, context):
                        frame = repaired
                        quality = frame_quality(frame, context)
                except (OSError, ValueError, TypeError, KeyError):
                    # 正常获取可能仍会修复供应商自身的数据。
                    # 不可用的分钟级数据源永远不会使缺口变得可接受。
                    pass
        if not quality["errors"] or "DATA_GAPS" not in quality["errors"]:
            frame, _ = verify_completed_input(exchange, frame, code, frequency, context, start=start, end=end)
            return frame
    if errors or quality["errors"]:
        args = {"exact_end": True, 'local_only':True}
        if (set(errors) <= {"STALE_DATA", "NO_VOLUME"} and "STALE_DATA" in errors
                and frame is not None and len(frame) >= 200):
            previous = {**context, "cutoff": int(frame.date.iloc[-1].timestamp())}
            try:
                intact = not frame_gaps(frame, previous, int(frame.date.iloc[0].timestamp()), raw=True)
            except ValueError:
                intact = False
            if intact:
                # 从实际最后一天下载，包括其部分尾部。
                # 读取仍保留完整前缀，无论是否为今日。
                args["download_start_date"] = frame.date.iloc[-1].astimezone(CN).strftime("%Y%m%d")
        repair_note = frame.attrs.get('history_repair') if frame is not None else None
        refreshed = exchange.klines(code, frequency, start_date=start, end_date=end, args=args)
        if repair_note and repair_note['bars'] and refreshed is not None:
            # 如果原始数据仍然存在历史缺失点，那么仍然保留经过重建后的K线数据；此时，供应商提供的修正数据将具有优先权。
            import pandas as pd
            repaired_closes = {entry['closed_at'] for entry in repair_note['bars']}
            present = {int(stamp.timestamp()) for stamp in refreshed.date}
            additions = frame[frame.date.map(lambda stamp: int(stamp.timestamp()) in repaired_closes - present)]
            attrs = dict(refreshed.attrs)
            if attrs.get('price_basis_revision') == frame.attrs.get('price_basis_revision') and len(additions):
                refreshed = pd.concat([refreshed, additions], ignore_index=True).sort_values('date').reset_index(drop=True)
                refreshed.attrs = attrs
                kept = {int(stamp.timestamp()) for stamp in additions.date}
                remaining = len(frame_gaps(refreshed, context, int(refreshed.date.iloc[0].timestamp())))
                refreshed.attrs['history_repair'] = {**repair_note,
                    'bars': [bar for bar in repair_note['bars'] if bar['closed_at'] in kept],
                    'filled_bars': len(kept), 'remaining_bars': remaining,
                    'reason': 'COMPLETE' if not remaining else 'MINUTE_HISTORY_INCOMPLETE'}
        frame = refreshed
    return record_download(_resolve_suspensions(frame, code, context), code, frequency, context)


def _review_native_center_signals(snapshot, frame, candidates, code, frequency):
    """冷启动及前缀回放用于声明的一周期信号策略。"""

    if not candidates:
        return [], []
    rebuilt = _replay_snapshot(frame.copy(), code, frequency)
    if rebuilt.get("analysis_scope") != "native_centers":
        raise ValueError("native center replay returned another analysis scope")
    selected, rejected, prefixes = [], [], {}

    def matches(candidate, source):
        point = candidate["point"]
        level = source["levels"][0]
        copied = next((item for item in level["points"]
                       if item["point_id"] == point["point_id"]), None)
        if copied != point:
            return False
        center = next((item for item in level["centers"]
                       if item["center_id"] == point["center_id"]), None)
        original = candidate.get("center") or {}
        immutable = ("center_id", "price_basis_revision", "core", "entry_unit_id",
                     "core_unit_ids", "establishment_leave_unit_id")
        return center is not None and all(center.get(key) == original.get(key)
                                          for key in immutable)

    for candidate in candidates:
        point = candidate["point"]
        if point.get("status") != "confirmed":
            raise ValueError("正式点位回放需要已确认的买卖点")
        if not matches(candidate, rebuilt):
            candidate["reasons"].append("REBUILD_MISMATCH")
        known_at = point["available_at"]
        if known_at not in prefixes:
            if (known_at == snapshot['source_closed_at'] == rebuilt.get('source_closed_at')
                    and not frame.empty and int(frame.date.iloc[-1].timestamp()) == known_at):
                prefixes[known_at] = rebuilt
            else:
                prefix = frame.loc[frame.date <= datetime.fromtimestamp(known_at, CN)].copy()
                prefixes[known_at] = _replay_snapshot(prefix, code, frequency)
        prefix_matches = matches(candidate, prefixes[known_at])
        if not prefix_matches:
            candidate["reasons"].append("CONFIRMATION_REPLAY_FAILED")
        earlier = frame.loc[frame.date < datetime.fromtimestamp(known_at, CN)]
        before_at = None if earlier.empty else int(earlier.date.iloc[-1].timestamp())
        if before_at is not None and before_at not in prefixes:
            prefixes[before_at] = _replay_snapshot(earlier.copy(), code, frequency)
        already_confirmed = before_at is not None and any(
            item["point_id"] == point["point_id"]
            for item in prefixes[before_at]["levels"][0]["points"]
        )
        if already_confirmed:
            candidate["reasons"].append("CONFIRMATION_TIME_MISMATCH")
        candidate["audit"] = {
            "cold_rebuild": "REBUILD_MISMATCH" not in candidate["reasons"],
            "confirmation_replay": prefix_matches,
            "confirmation_boundary": prefix_matches and not already_confirmed,
        }
        (rejected if candidate["reasons"] else selected).append(candidate)
    return selected, rejected


def _review_consolidation_alerts(snapshot, frame, candidates, code, frequency):
    if not candidates:
        return [], []
    rebuilt = _replay_snapshot(frame.copy(), code, frequency, include_consolidation=True)
    prefixes, selected, rejected = {}, [], []
    catalog = lambda source: {alert["alert_id"]: alert for alert in (
        *source.get("native_consolidation_alerts", []), *source.get('interval_stroke_alerts', []))}
    full = catalog(rebuilt)
    cutoff = snapshot["source_closed_at"]
    if rebuilt.get("source_closed_at") == cutoff and not frame.empty and int(frame.date.iloc[-1].timestamp()) == cutoff:
        prefixes[cutoff] = full
    for candidate in candidates:
        alert = candidate["alert"]
        if alert.get("status") != "confirmed":
            raise ValueError("盘整回放需要已确认的比较记录")
        known = alert["available_at"]
        if known not in prefixes:
            prefix = frame.loc[frame.date <= datetime.fromtimestamp(known, CN)].copy()
            prefixes[known] = catalog(_replay_snapshot(prefix, code, frequency, include_consolidation=True))
        before = frame.loc[frame.date < datetime.fromtimestamp(known, CN)]
        previous = None if before.empty else int(before.date.iloc[-1].timestamp())
        if previous is not None and previous not in prefixes:
            prefixes[previous] = catalog(_replay_snapshot(before.copy(), code, frequency, include_consolidation=True))
        candidate["audit"] = {
            "cold_rebuild": full.get(alert["alert_id"]) == alert,
            "confirmation_replay": prefixes[known].get(alert["alert_id"]) == alert,
            "confirmation_boundary": previous is None or alert["alert_id"] not in prefixes[previous],
        }
        if all(candidate["audit"].values()):
            selected.append(candidate)
        else:
            candidate["reasons"] = ["CONSOLIDATION_EVIDENCE_MISSING"]
            rejected.append(candidate)
    return selected, rejected


def _select_consolidation_alerts(snapshot, frame, context, reviewed, code, frequency):
    from chanlun.screening.consolidation import audit_native_consolidation_alerts
    if snapshot.get("native_consolidation_error"):
        raise ValueError(snapshot["native_consolidation_error"])
    candidates = audit_native_consolidation_alerts(snapshot, frame, context)
    reused, pending = [], []
    def signature(item):
        return "consolidation:" + hashlib.sha256(json.dumps(item["alert"], sort_keys=True).encode()).hexdigest()
    for candidate in candidates:
        checks = reviewed.get(signature(candidate))
        if checks is None:
            pending.append(candidate)
        else:
            candidate["audit"] = dict(checks)
            reused.append(candidate)
    selected, rejected = (_review_consolidation_alerts(snapshot, frame, pending, code, frequency)
                          if pending else ([], []))
    for candidate in selected:
        reviewed[signature(candidate)] = candidate["audit"]
    return reused + selected, rejected, bool(pending)


def _save_evidence(run_dir, code, frequency, frame, snapshot, *, namespace=None):
    from chanlun.screening.evidence import save_evidence
    runtime_cache.materialize(snapshot, frame, code, frequency)
    return save_evidence(run_dir, code, frequency, frame, snapshot, namespace=namespace)


@runtime_cache.presentation_scope()
@replay_scope()
@validation_scope()
@completed_input_scope
def scan_symbol(stock, settings, contexts, run_dir, *, cache_root=None, revision=None,
                _inputs=None, force_rebuild=False,
                _frozen_frames=None, _publish_evidence=True):
    if settings.get('strategy', DIRECT_STRATEGY) != DIRECT_STRATEGY:
        raise ValueError('选股只支持当前结构策略')
    periods = selection_periods(settings.get("frequencies"))
    if settings.get("timeframe_policy", POLICY) != POLICY:
        raise ValueError("新选股任务只接受 5m、30m 独立确认策略")
    settings = {**settings, "timeframe_policy": POLICY}
    if tuple(settings.get("structural_levels", (0,))) != (0,):
        raise ValueError("选股仅使用本周期线段结构")
    started = time.monotonic()
    rows = []
    code = stock["code"]
    include_consolidation = stock.get("holding") is True
    for frequency in periods:
        if Path(run_dir, "cancel").exists():
            break
        row = {"code": code, "market": stock.get("market", "a"), "name": stock["name"], "frequency": frequency,
               "selected": [], "observations": [], "recent_rejections": [], "reason_counts": {},
               "confirmed_buys": 0, "unconfirmed_buys": 0, "confirmed_sells": 0, "unconfirmed_sells": 0}
        row.update(timeframe_policy=POLICY, operating_role="independent", consolidation_checked=False)
        if stock.get("holding_lookup_failed"):
            row["consolidation_error"] = "持仓名单读取失败，本周期盘整背驰尚未检查"
        context = {**contexts[frequency], "symbol": code}
        prepared = stock.get('_completed_inputs', {}).get(frequency)
        if prepared and prepared.get('cutoff') == context.get('cutoff'):
            context['_screening_tail_prepared'] = prepared
        phase = "fetch"
        period_started = time.monotonic()
        timings = {}
        row['processing_timeline'] = {'calculation_started_at': time.time()}
        try:
            if context.get('calendar_error'):
                raise MarketDataContractError('SESSION_CALENDAR_UNAVAILABLE', context['calendar_error'])
            frame = (fetch_frame(code, frequency, context) if _frozen_frames is None
                     else _frozen_frames[frequency].copy(deep=False))
            if frame is not None and 'source_auxiliary_events' in getattr(frame, 'attrs', {}):
                from chanlun.exchange.kline_completion import frame_time_metadata
                metadata = frame_time_metadata(frame)
                if metadata['source_auxiliary_events'] != frame.attrs['source_auxiliary_events']:
                    frame = frame.copy(deep=False)
                    frame.attrs.update(metadata)
            phase = "compute"
            row['processing_timeline']['fetched_at'] = time.time()
            timings['fetch'] = (time.monotonic()-period_started)*1000
            quality = frame_quality(frame, context)
            if frame is not None and frame.attrs.get('history_repair'):
                quality = {**quality, 'history_repair': frame.attrs['history_repair']}
            errors = quality["errors"]
            row.update(bars=0 if frame is None else len(frame), data_errors=errors, data_quality=quality,
                       source_closed_at=None if frame is None or frame.empty else int(frame.date.iloc[-1].timestamp()))
            if frame is not None and frame.attrs.get('_screening_closing_refresh'):
                row['closing_bar_refresh'] = frame.attrs['_screening_closing_refresh']
            if frame is not None and frame.attrs.get('_screening_history_cache'):
                row['history_refresh']=dict(frame.attrs['_screening_history_cache'])
            if errors:
                rows.append(row)
                continue
            from chanlun.screening.markets import storage_symbol
            cache_path = None if cache_root is None else Path(cache_root, f"{storage_symbol(code, stock.get('market', 'a'))}_{frequency}.json.gz")
            from .calculation_revision import calculation_contract
            runtime_revision=revision or source_revision()
            mode=":native-strength-v2" if include_consolidation else ""
            calculation_revision = runtime_revision + mode
            contract_revision=calculation_contract(runtime_revision)+mode
            discovery = settings.get('_discovery_read_only') is True
            fingerprint = input_fingerprint(frame, code, frequency)
            row["input_fingerprint"] = fingerprint
            lookup = (cache_path is not None and not force_rebuild
                      and published_input_matches(cache_path, fingerprint, allow_unknown=not discovery))
            key = calculation_key(fingerprint, contract_revision) if lookup or (cache_path is not None and not discovery) else None
            cached = None if not lookup else read_calculation(
                cache_path, key, code=code, frequency=frequency, cutoff=row["source_closed_at"], fingerprint=fingerprint,
                price_basis=frame.attrs.get("price_basis_revision"), market=stock.get("market", "a"),
            )
            if (cached is not None and contract_revision!=calculation_revision
                    and cached.get('calculation_revision')!=calculation_revision
                    and cached.get('calculation_contract_revision')!=contract_revision):
                cached=None
            if (not discovery and cached is not None and contract_revision!=calculation_revision
                    and cached.get('calculation_revision')!=calculation_revision):
                from .cache import refresh_runtime_revision
                try:
                    cached=refresh_runtime_revision(cache_path,cached,calculation_revision,contract_revision)
                except OSError:
                    pass  # 写回版本失败时，已核对的输入与计算规则仍然有效。
            selection_identity = (selection_key(settings, context, quality)
                                  if settings.get('alert_mode') == 'native_center_signals'
                                  and not include_consolidation and not stock.get('holding_lookup_failed')
                                  else None)
            selection = None if discovery else read_selection(cached, selection_identity)
            row['selection_reused'] = False
            if selection is not None:
                row.update(selection['row'])
                row.update(selection_reused=True, calculation_reused=True, input_fingerprint=fingerprint,
                           structure_calculation={'mode': 'snapshot', 'reused_bars': len(frame), 'appended_bars': 0},
                           replays_reused=len(row['selected']) + len(row['observations']))
                timings.update(structure=0, validation=0)
                persistence_started = time.monotonic()
                if (selection['needs_evidence'] or frequency in settings.get('_warning_evidence_periods', [])) and _publish_evidence:
                    phase = 'evidence'
                    if cached['snapshot'].get(runtime_cache.PRESENTATION_PENDING):
                        with runtime_cache.defer_presentation(cache_root, contract_revision, enabled=not force_rebuild):
                            runtime_cache.register_presentation(cached['snapshot'])
                    row['evidence'] = _save_evidence(run_dir, code, frequency, frame, cached['snapshot'])
                timings['persistence'] = (time.monotonic()-persistence_started)*1000
                if _inputs is not None:
                    _inputs[frequency] = {'frame': frame, 'snapshot': cached['snapshot'],
                                         'reviewed': cached['reviewed'], 'cache_path': cache_path, 'key': key,
                                         'calculation_revision': calculation_revision,'contract_revision':contract_revision}
                rows.append(row)
                continue
            rolling_reused = {}
            structure_started = time.monotonic()
            from chanlun.screening.runtime_cache import incremental_snapshot_scope
            next_bar_priority = discovery and frequency == '5m' and stock.get('_next_bar_priority') is True
            with runtime_cache.defer_presentation(cache_root, contract_revision, enabled=not force_rebuild,
                                                  eager=context.get('live_updates') is True and not discovery,
                                                  priority=next_bar_priority):
                with incremental_snapshot_scope(cache_root, contract_revision, enabled=not force_rebuild,
                                                priority=include_consolidation or next_bar_priority) as continuation:
                    snapshot = cached["snapshot"] if cached is not None else (
                        snapshot_for(frame, code, frequency, include_consolidation=True) if include_consolidation
                        else snapshot_for(frame, code, frequency))
                if snapshot.get(runtime_cache.PRESENTATION_PENDING):
                    runtime_cache.register_presentation(snapshot)
            row["structure_calculation"] = ({"mode": "snapshot", "reused_bars": len(frame), "appended_bars": 0}
                                             if cached is not None else continuation)
            reviewed = cached["reviewed"] if cached is not None else {}
            timings['structure'] = (time.monotonic()-structure_started)*1000
            validation_started = time.monotonic()
            # 保持输入身份在审计前，以便可以返回不可用的策略。此类结果不是成功的无信号计算。
            if snapshot.get("analysis_scope") != "native_centers" or snapshot.get("source_engine") != STRUCTURE_ENGINE:
                raise ValueError("选股结果须由当前线段分解生成")
            result = _audit_validated_points(
                snapshot, frame, context, quality, settings["point_types"],
                settings.get("max_anchor_gain_pct", 10),
                include_weak_second=settings.get("include_weak_second", False),
            )
            from .evaluation import POLICY_UNAVAILABLE, snapshot_diagnostics, save_failure_sample, recent_source_semantics
            row['source_rejections'], row['source_pending'] = recent_source_semantics(
                snapshot, context, settings['point_types'])
            evaluation_errors = list(result.get('evaluation_errors') or (
                [POLICY_UNAVAILABLE] if POLICY_UNAVAILABLE in result['data_errors'] else []))
            evaluation_errors.extend(record['reason'] for record in row['source_pending'])
            if evaluation_errors:
                row['evaluation_errors'] = list(dict.fromkeys(evaluation_errors))
                row['evaluation_diagnostics'] = {
                    **(result.get('evaluation_diagnostics') or {}),
                    **snapshot_diagnostics(snapshot, runtime_revision),
                }
                if row['source_pending']:
                    row['evaluation_diagnostics']['signal_admission_pending'] = row['source_pending']
            if result["data_errors"]:
                row.update(data_errors=result["data_errors"], data_quality=result["data_quality"])
                if row.get('evaluation_errors'):
                    row.update(snapshot_revision=snapshot.get('snapshot_revision'),
                               price_basis_revision=snapshot.get('price_basis_revision'),
                               source_started_at=int(frame.date.iloc[0].timestamp()))
                    timings['validation'] = (time.monotonic()-validation_started)*1000
                    if _publish_evidence:
                        persistence_started = time.monotonic()
                        row['diagnostic_sample'] = save_failure_sample(run_dir, row, frame, snapshot)
                        timings['persistence'] = (time.monotonic()-persistence_started)*1000
                rows.append(row)
                continue
            if (cached is None and cache_path is not None and not force_rebuild
                    and (not discovery or result['selected'] or result['observations'])):
                # 一个空的发现结果无需旧的证明文件或图表。
                from .cache import read_append_proofs
                from chanlun.screening.rolling_maintenance import proof_path
                rolling_reused = read_append_proofs(proof_path(cache_path), frame, code, frequency,
                    calculation_revision, contract_revision=contract_revision)
                prior = read_append_proofs(cache_path, frame, code, frequency,
                    calculation_revision, contract_revision=contract_revision)
                reviewed = {**rolling_reused, **prior}
            reused, pending = [], []
            for candidate in result["selected"]:
                checks = reviewed.get(candidate_signature(candidate))
                if checks is not None:
                    candidate["audit"] = dict(checks)
                    reused.append(candidate)
                else:
                    pending.append(candidate)
            selected, audit_rejected = _review_native_center_signals(snapshot, frame, pending, code, frequency)
            for candidate in selected:
                if all(candidate.get("audit", {}).get(k) is True for k in REPLAY_CHECKS):
                    reviewed[candidate_signature(candidate)] = candidate["audit"]
            selected = reused + selected
            rejected = result["rejected"] + audit_rejected
            consolidation_selected, consolidation_pending = [], False
            historical_pending = False
            row['historical_confirmed'] = []
            if not discovery:
                from chanlun.screening.confirmation import review_history
                row['historical_confirmed'], historical_pending = review_history(
                    snapshot, frame, result['rejected'], reviewed, _review_native_center_signals, code, frequency)
            if include_consolidation:
                consolidation_rejected = []
                try:
                    consolidation_selected, consolidation_rejected, consolidation_pending = _select_consolidation_alerts(
                        snapshot, frame, context, reviewed, code, frequency)
                except (KeyError, TypeError, ValueError, RuntimeError) as exc:
                    row["consolidation_error"] = f"{type(exc).__name__}: {exc}"
                row["consolidation_alerts"] = consolidation_selected
                row["consolidation_rejections"] = consolidation_rejected
                row["consolidation_checked"] = not row.get("consolidation_error") and not consolidation_rejected
            row.update(
                confirmed_buys=result["confirmed_buys"],
                unconfirmed_buys=result["unconfirmed_buys"],
                confirmed_sells=result["confirmed_sells"],
                unconfirmed_sells=result["unconfirmed_sells"],
                reason_counts=dict(Counter(reason for item in rejected for reason in item["reasons"])
                                   + Counter(record['reason'] for record in row['source_rejections'])),
                snapshot_revision=snapshot["snapshot_revision"],
                price_basis_revision=snapshot["price_basis_revision"],
                input_fingerprint=row['input_fingerprint'],
                latest_close=float(frame.close.iloc[-1]),
                structure_price_quantum=snapshot["structure_price_quantum"],
                signal_semantic_checks=snapshot.get('signal_semantic_checks', {}),
            )
            timings['validation'] = (time.monotonic()-validation_started)*1000
            persistence_started = time.monotonic()
            # 拒绝列表仅保存核验字段，完整的中枢记录保存在快照中。
            row["recent_rejections"] = [
                {k: v for k, v in item.items() if k != "center"}
                for item in rejected if "OLD_CONFIRMATION" not in item["reasons"]]
            if frequency == "5m" and stock.get("market", "a") == "a":
                from .bar_watch import next_bar_buy_hints
                hints = next_bar_buy_hints(snapshot, row["recent_rejections"], frame=frame,
                                           include_weak_second=settings.get("include_weak_second", False))
                row["next_bar_buy_checks"] = sorted(hints)
                if any(hints.values()):
                    row["next_bar_buy_deadlines"] = {kind: limit for kind, limit in hints.items() if limit is not None}
            row["selected"] = selected
            row["observations"] = result["observations"]
            row["structure_counts"] = {key: row[key] for key in (
                "confirmed_buys", "confirmed_sells", "unconfirmed_buys", "unconfirmed_sells")}
            observations = row["observations"]
            for candidate in selected:
                candidate.update(independent_selection(candidate["point"], frequency))
            row["confirmed_buys"] = sum(c["point"]["side"] == "buy" for c in selected)
            row["confirmed_sells"] = len(selected) - row["confirmed_buys"]
            if _publish_evidence and (
                selected or observations or audit_rejected or consolidation_selected or include_consolidation
                or row['historical_confirmed']
                or frequency in settings.get('_warning_evidence_periods', [])
            ):
                phase = "evidence"
                row["evidence"] = _save_evidence(run_dir, code, frequency, frame, snapshot)
            row["calculation_reused"] = cached is not None
            row["replays_reused"] = len(reused)
            row['rolling_proofs_available'] = len(rolling_reused)
            if (row.get('evaluation_errors') and not row.get('evidence')
                    and _publish_evidence):
                row['diagnostic_sample'] = save_failure_sample(run_dir, row, frame, snapshot)
            if _inputs is not None:
                _inputs[frequency] = {"frame": frame, "snapshot": snapshot, "reviewed": reviewed,
                                      "cache_path": cache_path, "key": key,
                                      'calculation_revision': calculation_revision,'contract_revision':contract_revision}
            if cache_path is not None and not discovery and (cached is None or pending or consolidation_pending or historical_pending
                                          or not cached.get('source_input') or selection_identity is not None):
                try:
                    write_calculation(cache_path, key, row, snapshot, reviewed, source_frame=frame,
                                      calculation_revision=calculation_revision,contract_revision=contract_revision,
                                      selection=saved_selection(row, selection_identity))
                except OSError:
                    # 可选的存储复用无法成功撤销已持久化的证据或将可用结果转为引擎故障。
                    pass
            timings['persistence'] = (time.monotonic()-persistence_started)*1000
        except Exception as exc:
            from chanlun.exchange.errors import USmartHistoryPending
            reason = ("EVIDENCE_WRITE_FAILED" if phase == "evidence" else
                      exc.reason if isinstance(exc, MarketDataContractError) else
                      "DATA_SOURCE_PREPARING" if phase == "fetch" and isinstance(exc, USmartHistoryPending) else
                      "DATA_SOURCE_UNAVAILABLE" if phase == "fetch" else "ENGINE_ERROR")
            row.update(selected=[], observations=[], consolidation_alerts=[], data_errors=[reason],
                       error=f"{type(exc).__name__}: {exc}")
            if reason == "DATA_SOURCE_PREPARING":
                preparation = getattr(exc, 'preparation', {})
                row['source_preparation'] = {
                    key: preparation[key] for key in ('progress_token', 'available_rows', 'required_rows')
                    if isinstance(preparation, dict) and key in preparation
                }
        finally:
            row['processing_timeline']['calculation_finished_at'] = time.time()
            row['timings_ms'] = {**{k:round(v,2) for k,v in timings.items()},
                                 'total':round((time.monotonic()-period_started)*1000,2)}
        rows.append(row)
    return {"code": code, "market": stock.get("market", "a"), "name": stock["name"], "rows": rows,
            "seconds": round(time.monotonic() - started, 3)}


def _a_calendar_context(observed, frequency, recent_sessions, max_anchor_sessions):
    """缺失的日历数据实际上是一种系统故障，而非人为制造的市场操纵行为。"""
    try:
        return trading_context(observed, frequency, recent_sessions, max_anchor_sessions)
    except (ValueError, OSError) as exc:
        return {'frequency': frequency, 'calendar_error': f'{type(exc).__name__}: {exc}'}


def _external_calendar_context(market, code, observed, frequency, recent_sessions, max_anchor_sessions,
                               *, completed_session=False):
    from chanlun.screening.markets import market_context
    try:
        return market_context(market, code, observed, frequency, recent_sessions, max_anchor_sessions,
                              completed_session=completed_session)
    except (ValueError, OSError) as exc:
        return {'market': market, 'symbol': code, 'frequency': frequency,
                'calendar_error': f'{type(exc).__name__}: {exc}'}


def _scan_worker_symbol(stock, settings, contexts, run_dir, revision, request):
    from .compute_capacity import compute_slot
    from chanlun.screening.compute_capacity import io_counters, io_difference
    from chanlun.exchange.quote_capacity import worker_quote_scope
    waiting = time.monotonic()
    with worker_quote_scope(run_dir), compute_slot(request, run_dir):
        entered, cpu, before = time.monotonic(), time.process_time(), io_counters()
        result = _scan_worker_symbol_with_capacity(stock, settings, contexts, run_dir, revision, request)
        computed, compute_cpu = time.monotonic(), time.process_time()
    result['execution_metrics'] = {'schema':'screening-task-resources-v1',
        'slot_wait_seconds':round(entered-waiting,4),
        'wall_seconds':round(computed-entered,4),
        'cpu_seconds':round(compute_cpu-cpu,4),
        'cleanup_seconds':round(time.monotonic()-computed,4),
        'io':io_difference(before,io_counters())}
    return result


def _scan_worker_symbol_with_capacity(stock, settings, contexts, run_dir, revision, request):
    cache_options = {"force_rebuild": True} if request.get("force_rebuild") is True else {}
    try:
        if stock.get('_screening_name_missing'):
            raise MarketDataContractError('SYMBOL_METADATA_UNAVAILABLE', '无法核对官方股票名称，尚未完成 ST / 退市名称过滤')
        symbol_settings={**settings,'frequencies':stock.get('_monitor_periods',settings['frequencies'])}
        requested_warning_periods = request.get('warning_evidence_periods', {}).get(f"{stock.get('market','a')}:{stock['code']}", [])
        if requested_warning_periods:
            symbol_settings['_warning_evidence_periods'] = requested_warning_periods
        if request.get('holding_snapshot') is not None and stock.get('holding') is True:
            symbol_settings['point_types'] = list(POINT_TYPES)
        symbol_contexts = dict(contexts)
        for period, proof in stock.get('_completed_inputs', {}).items():
            if period in symbol_contexts:
                symbol_contexts[period] = {**symbol_contexts[period], '_screening_tail_prepared': proof}
        if stock.get('_monitor_periods') and stock.get('market','a')=='a':
            observed=datetime.fromisoformat(request['observed_at'])
            for frequency in symbol_settings['frequencies']:
                if frequency not in symbol_contexts:
                    symbol_contexts[frequency]=_a_calendar_context(observed,frequency,settings['recent_sessions'],settings['max_anchor_sessions'])
        if stock.get("market", "a") != "a":
            observed = datetime.fromisoformat(request["observed_at"])
            symbol_contexts = {
                frequency: _external_calendar_context(stock["market"], stock["code"], observed, frequency,
                                          settings["recent_sessions"], settings["max_anchor_sessions"])
                for frequency in symbol_settings["frequencies"]
            }
        elif request.get('worker_runtime') is not None:
            symbol_contexts={frequency:{**context,'live_updates':True}
                             for frequency,context in symbol_contexts.items()}
        cache_root = Path(run_dir).parent / "analysis_cache"
        if request.get('intraday_discovery') is True:
            # 重新使用整个扫描过程中验证过的输入数据，无需替换已保存的选择项，也无需在磁盘上保留额外的完整市场历史记录。
            from chanlun import config
            cache_root = config.get_data_path() / 'screening' / 'analysis_cache'
            symbol_settings['_discovery_read_only'] = True
        result = scan_symbol(stock, symbol_settings, symbol_contexts, run_dir,
                             cache_root=cache_root, revision=revision, **cache_options)
    except Exception as exc:
        result = {"code": stock["code"], "market": stock.get("market", "a"), "name": stock["name"], "rows": [],
                  "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(exc, MarketDataContractError):
            result["reasons"] = [exc.reason]
    result['requested_frequencies'] = list(stock.get('_monitor_periods',settings['frequencies']))
    return result




def _stop_worker(slot):
    if slot.get("stopped"):
        return
    process, connection = slot["process"], slot["connection"]
    if process.is_alive() and slot["stock"] is None:
        try:
            connection.send(None)
        except (OSError, EOFError):
            pass
    connection.close()
    process.join(timeout=0.25)
    if process.is_alive():
        try:
            process.terminate()
        except PermissionError:
            # Windows 可在子进程已退出后仍拒绝终止。
            # 仅仅因为某个请求被拒绝了，并不能证明该请求已经停止了。
            process.join(timeout=0.25)
            if process.is_alive():
                raise
        process.join(timeout=2)
    if process.is_alive():
        try:
            process.kill()
        except PermissionError:
            process.join(timeout=0.25)
            if process.is_alive():
                raise
        process.join(timeout=1)
    if process.is_alive():
        raise RuntimeError('Worker did not exit after termination')
    process.close()
    slot["stopped"] = True


def bounded_scan(stocks, settings, contexts, run_dir, workers, revision, *,
                 timeout_seconds=SYMBOL_TIMEOUT_SECONDS, worker_target=None, capacity_callback=None,
                 pool_holder=None, request=None, ready_source=None):
    """单运行池与实时监控具有相同的有限传输机制。"""
    if Path(run_dir, "cancel").exists():
        return
    from chanlun.screening.worker_pool import ReusableWorkerPool
    request_path = Path(run_dir, "request.json")
    if request is None:
        request = json.loads(request_path.read_text(encoding="utf-8")) if request_path.is_file() else {}
    options = {"worker_target": worker_target, "revision_reader": lambda: revision} if worker_target else {}
    def identity(item):
        return item.get('market', 'a'), item['code'], tuple(item.get('_monitor_periods', settings['frequencies']))
    pending = {identity(stock): stock for stock in stocks}
    recoverable = len(pending) == len(stocks)
    remaining = list(stocks)
    prepared = {}
    owns_pool = pool_holder is None
    holder = [] if owns_pool else pool_holder
    for attempt in range(3):
        failure = None
        if not holder:
            holder.append(ReusableWorkerPool(revision,
                max_tasks=min(256,max(1,len(remaining))) if owns_pool else 256, **options))
        pool = holder[0]
        completed_batch = False
        replay = list(prepared.values()) if ready_source is not None else []

        def read_ready():
            if replay:
                batch = replay[:100]
                del replay[:len(batch)]
                return [batch], False
            groups, done = ready_source()
            for group in groups:
                for item in group:
                    prepared[identity(item)] = item
            return groups, done

        try:
            try:
                for result, current in pool.scan(remaining, settings, contexts, run_dir, workers, revision,
                        request=request, timeout_seconds=timeout_seconds, capacity_callback=capacity_callback,
                        **({'ready_source': read_ready} if ready_source is not None else {})):
                    if result is not None:
                        key = (result.get('market', 'a'), result['code'],
                               tuple(result.get('requested_frequencies', settings['frequencies'])))
                        if key not in pending:
                            recoverable = False
                        pending.pop(key, None)
                        prepared.pop(key, None)
                    yield result, current
                completed_batch = True
            except PermissionError as exc:
                failure = exc
        finally:
            # 一个新池仅在旧 Windows 任务关闭且所有子进程已被回收后方可创建。未知的活跃状态仍会失败。
            if owns_pool or not completed_batch:
                pool.close()
                holder.clear()
        if failure is None or Path(run_dir, 'cancel').exists() or time_budget_expired(request):
            return
        if not recoverable or attempt == 2 or (not worker_target and source_revision() != revision):
            raise failure
        remaining = list(pending.values())
        if not remaining:
            return
        write_json(Path(run_dir, 'worker_recovery.json'), {
            'recoveries': attempt + 1, 'remaining': len(remaining), 'completed': len(stocks)-len(remaining),
            'reason': 'worker_retirement_permission_error', 'recovered_at': time.time(),
        })


def _catalog_worker(connection, settings, _run_dir):
    try:
        requested = set(settings.get("codes", []))
        catalog_diagnostics = None
        if settings.get("scope") in {"all_a", "all_a_watchlist"}:
            exchange = _exchange()
            reader = getattr(type(exchange), 'screening_stocks', None)
            stocks = (exchange.screening_stocks(full_market_authorized=True) if callable(reader)
                      else exchange.all_stocks(full_market_authorized=True))
            catalog_diagnostics = getattr(exchange, 'screening_catalog_diagnostics', None) if callable(reader) else None
        elif settings.get("scope") in {"watchlist", "symbols"}:
            stocks = []
        elif settings.get("scope") == "codes" and requested:
            stocks = []
            for code in sorted(requested):
                info = _official_stock_info(code) or {'code': code, 'name': None}
                stocks.append({**info, 'type': 'stock_cn'})
        else:
            raise ValueError("选股范围必须明确指定")
        stocks = sorted((s for s in stocks if is_a_share(s)
                         and (not requested or s["code"] in requested)),
                        key=lambda s: s["code"])
        canonical_names = {s['code']: s['name'] for s in stocks}
        if settings.get("scope") in {"all_a_watchlist", "watchlist", "symbols"}:
            from chanlun.screening.markets import watchlist_symbols
            additions = (settings.get("symbols", []) if settings["scope"] == "symbols" else
                         watchlist_symbols(settings['watch_groups']) if settings.get('watch_groups') else watchlist_symbols())
            combined = {("a", s["code"]): {**s, "market": "a"} for s in stocks}
            for item in additions:
                code = _catalog_code(item['market'], item['code'])
                combined[(item["market"], code)] = {**item, "code": code, "name": item.get("name") or code}
            # 用户维护的组别优先检查，不列举任何非A股交易所。剩余的A股池随后处理。
            stocks = sorted(combined.values(), key=lambda s: (s.get("origin") != "watchlist", s["market"], s["code"]))
        exclusions = []
        eligible = []
        for stock in stocks:
            if (settings.get('exclude_st') and stock.get('market', 'a') == 'a'
                    and is_a_share({'code': stock['code'], 'type': 'stock_cn'})):
                code = stock['code']
                name = (canonical_names[code] if code in canonical_names
                        else (_official_stock_info(code) or {}).get('name'))
                if not isinstance(name, str) or not name.strip():
                    eligible.append({**stock, 'name': stock.get('name') or code, '_screening_name_missing': True})
                    continue
                if 'ST' in name.upper() or '退' in name:
                    exclusions.append({'market': 'a', 'code': stock['code'], 'name': name,
                                       'reason': 'ST_NAME_EXCLUDED'})
                    continue
            eligible.append(stock if stock.get('name') else {**stock, 'name': stock['code']})
        stocks = eligible
        if not stocks:
            raise ValueError('所选标的全部被 ST / 退市名称条件排除' if exclusions else '所选范围没有符合股票类别条件的标的')
        from chanlun.screening.markets import holding_symbols
        holding_lookup_failed = False
        try:
            held = {(row["market"], _catalog_code(row["market"], row["code"])) for row in holding_symbols()}
        except Exception:
            # 可选的持仓比较不得破坏常规选股。
            held = set()
            holding_lookup_failed = True
        stocks = [{**stock, "holding_lookup_failed": True} if holding_lookup_failed else
                  {**stock, "holding": (stock.get("market", "a"), stock["code"]) in held} for stock in stocks]
        connection.send({"stocks": stocks,
                         "excluded_requested_codes": sorted(requested - {s["code"] for s in stocks}),
                         'universe_exclusions': exclusions,
                         **({'catalog_diagnostics': catalog_diagnostics} if isinstance(catalog_diagnostics, dict) else {})})
    except Exception as exc:
        connection.send({"error": f"{type(exc).__name__}: {exc}"})
    finally:
        connection.close()


def bounded_catalog(settings, run_dir, *, timeout_seconds=CATALOG_TIMEOUT_SECONDS,
                    worker_target=_catalog_worker):
    """在原生“目标”识别过程中，虽然可以杀死这些目标，但系统仍会记录其心跳信息。"""
    if Path(run_dir, "cancel").exists():
        raise ScreeningCancelled()
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    process = ctx.Process(target=worker_target, args=(child, settings, str(run_dir)))
    process.start()
    child.close()
    slot = {"process": process, "connection": parent, "stock": "catalog"}
    started = time.monotonic()
    try:
        while True:
            if Path(run_dir, "cancel").exists():
                raise ScreeningCancelled()
            remaining = timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError(f"股票目录读取超过 {timeout_seconds:g} 秒，请检查行情连接后重试")
            if parent.poll(min(1, remaining)):
                try:
                    result = parent.recv()
                except EOFError as exc:
                    raise RuntimeError("股票目录读取进程异常退出") from exc
                if result.get("error"):
                    raise RuntimeError(result["error"])
                yield result
                return
            if not process.is_alive():
                raise RuntimeError("股票目录读取进程异常退出")
            yield None
    finally:
        _stop_worker(slot)


def successful_period_count(result):
    """独立计算可使用的周期数量，而无需考虑“目标”级别的错误数量。"""
    if result.get('error'):
        return 0
    return sum(not row.get('error') and not row.get('data_errors')
               and type(row.get('source_closed_at')) is int for row in result.get('rows', []))


def run_screening(run_dir: Path, *, worker_pool=None, pinned_revision=None, heartbeat=None):
    if (worker_pool is None and pinned_revision is not None
            or worker_pool is not None and pinned_revision != worker_pool.revision):
        raise ValueError('Pinned screening revision requires its matching worker pool')
    request = json.loads((run_dir / "request.json").read_text(encoding="utf-8"))
    # 冻结在该批请求中，标在 universe 后，不再复制到状态心跳和行情分片中。
    close_codes = set(request.pop('verified_close_codes', ()))
    settings = request["settings"]
    deadline = request.get('deadline_at')
    if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline <= 0):
        raise ValueError('Invalid screening deadline')
    observed = datetime.fromisoformat(request["observed_at"])
    state = {**request, "status": "running", "phase": "catalog", "completed": 0,
             "total": 0, "selected_count": 0, "error_count": 0, "successful_period_count": 0, "started_at": time.time(),
             "source_revision": pinned_revision or source_revision(), "worker_pid": os.getpid()}
    if os.name == 'nt':
        from chanlun.screening.worker_lifetime import process_identity
        owner = process_identity(os.getpid())
        if owner['alive'] is not True or not owner['birth']:
            raise RuntimeError('Cannot attest the screening process owner')
        state['worker_process_birth'] = owner['birth']
    def publish_status():
        write_json(run_dir / "status.json", state)
        if heartbeat is not None:
            heartbeat()
    publish_status()
    stream = None
    window_cutoff, served_in_window, window_closed = None, set(), False
    try:
        selection_periods(settings.get("frequencies"))
        if settings.get("timeframe_policy", POLICY) != POLICY:
            raise ValueError("选股请求的周期策略已经过期")
        for symbol in settings.get("symbols", ()):
            if "_monitor_periods" in symbol:
                selection_periods(symbol["_monitor_periods"])
        if settings.get('strategy', DIRECT_STRATEGY) != DIRECT_STRATEGY:
            raise ValueError('已停止的组合策略仅供读取历史结果')
        if time_budget_expired(request):
            raise ScreeningTimeBudget()
        catalog = None
        holding_snapshot=request.get('holding_snapshot')
        if settings.get('scope')=='symbols' and holding_snapshot is not None:
            from chanlun.screening.markets import validate_symbol
            if (holding_snapshot.get('schema')!='monitor-holdings-v1'
                    or not isinstance(holding_snapshot.get('keys'),list)
                    or any(not isinstance(key,str) or ':' not in key or not validate_symbol(*key.split(':',1))
                           for key in holding_snapshot['keys'])
                    or not settings.get('symbols')
                    or any(not validate_symbol(s.get('market'),s.get('code')) for s in settings['symbols'])):
                raise ValueError('invalid verified monitor catalog')
            held=set(holding_snapshot['keys'])
            # 保持调度器的持仓优先顺序。此明确限定的列表无需供应商目录进程或二次持仓查询。
            stocks=[{**stock,'name':stock.get('name') or stock['code'],
                     'holding':f"{stock['market']}:{stock['code']}" in held} for stock in settings['symbols']]
            catalog={'stocks':stocks,'excluded_requested_codes':[]}
            state['catalog_reused']=True
        else:
            for result in bounded_catalog(settings, run_dir):
                if time_budget_expired(request):
                    raise ScreeningTimeBudget()
                state.update(updated_at=time.time(), elapsed_seconds=round(time.time()-state["started_at"], 1))
                publish_status()
                if result is not None:
                    catalog = result
        if catalog is None or (run_dir / "cancel").exists():
            raise ScreeningCancelled()
        if time_budget_expired(request):
            raise ScreeningTimeBudget()
        stocks = catalog["stocks"]
        state["excluded_requested_codes"] = catalog["excluded_requested_codes"]
        state['universe_exclusions'] = catalog.get('universe_exclusions', [])
        if isinstance(catalog.get('catalog_diagnostics'), dict):
            state['catalog_diagnostics'] = catalog['catalog_diagnostics']
        contexts = {}
        if any(stock.get('market', 'a') == 'a' for stock in stocks):
            contexts = {frequency: _a_calendar_context(observed, frequency, settings['recent_sessions'],
                                                       settings['max_anchor_sessions'])
                        for frequency in settings['frequencies']}
        clock_symbols = {}
        for stock in stocks:
            clock_symbols.setdefault(stock.get("market", "a"), stock["code"])
        state["market_clock_symbols"] = clock_symbols
        state["market_cutoffs"] = {
            market: {frequency: None for frequency in settings["frequencies"]}
            for market in clock_symbols
        }
        exchanges = dict(Counter(s["code"].split(".")[0] for s in stocks if s.get("market", "a") == "a"))
        state.update(total=len(stocks), phase="screening",
                     cutoffs={f: c["cutoff"] for f, c in contexts.items() if not c.get('calendar_error')},
                     calendar_source=next((c.get('calendar_source') for c in contexts.values() if not c.get('calendar_error')), None),
                     universe_coverage={"source": "QMT + 人工关注组行情源", "exchanges": exchanges,
                         "markets": dict(Counter(s.get("market", "a") for s in stocks)),
                         "absent_exchanges": [e for e in ("SH", "SZ", "BJ") if e not in exchanges],
                         "scope_label": {"all_a": "行情源 A 股股票池", "all_a_watchlist": "A 股 + 人工关注组（各市场）",
                                         "watchlist": "人工关注组（各市场）", "symbols": "选股候选（跨市场）"}.get(settings["scope"], "指定股票")})
        from .period_tasks import full_market_order, save_window_coverage, window_coverage
        from chanlun.screening import enabled as fixed_periods, NOTIFICATION_LIFETIME
        if settings.get('scope') in {'all_a', 'all_a_watchlist'} and fixed_periods(settings):
            window_period = '5m' if '5m' in settings['frequencies'] else '30m'
            cutoff = (contexts.get(window_period) or {}).get('cutoff')
            if type(cutoff) is int:
                window_cutoff = cutoff
                verified = close_codes if request.get('scheduled_cutoff') == cutoff and window_period == '5m' else ()
                stocks = full_market_order(stocks, settings, cutoff, verified_at_close=verified,
                                           last_served=window_coverage(run_dir.parent, window_period))
        write_json(run_dir / "universe.json", stocks)
        period_progress = None
        if (request.get('incremental_periods') is True
                and settings.get('alert_mode') == 'native_center_signals'):
            from .period_tasks import PeriodProgress, period_tasks
            period_progress = PeriodProgress(stocks, settings['frequencies'])
            state.update(progress_unit='symbol_period', total_symbols=len(stocks), completed_symbols=0,
                         period_progress=period_progress.snapshot())
            stocks = period_tasks(stocks, settings['frequencies'])
            state['total'] = len(stocks)
        publish_status()
        pipelined = request.get('verify_completed_inputs') is True
        if worker_pool is None and request.get('prewarm_rolling_windows', True) and not request.get('force_rebuild'):
            from chanlun.screening.rolling_maintenance import window_targets
            targets = window_targets(settings, contexts)
            if targets:
                request = {**request, 'rolling_window_targets': targets}
                state['rolling_window_targets'] = targets
        from .compute_capacity import worker_capacity, MAX_WORKERS
        workers = worker_capacity(settings.get('workers', MAX_WORKERS),
                                  monitor=worker_pool is not None and not request.get('intraday_discovery'))
        state["effective_workers"] = workers
        state["catalog_elapsed_seconds"] = round(time.time() - state["started_at"], 1)
        scan_started = time.time()
        def capacity_changed(effective, pressure):
            state['effective_workers']=effective
            state['resource_limit']=pressure['limit']
            state['resource_mode']='waiting' if pressure.get('waiting') else 'limited' if pressure['limit']<request.get('compute_budget',{}).get('limit',workers) else 'normal'
            state['available_memory_mb']=pressure.get('available_mb')
        if pipelined:
            from .prepared_scan import pipelined_scan
            state.update(phase='screening', preparation_mode='pipelined')
            def preparation_changed(progress):
                state['native_input_preparation'] = progress
            stream = pipelined_scan(stocks, settings, contexts, run_dir, workers, state['source_revision'],
                request=request, capacity_callback=capacity_changed, preparation_callback=preparation_changed,
                **({'worker_pool':worker_pool} if worker_pool is not None else {}))
        else:
            stream = (bounded_scan(stocks, settings, contexts, run_dir, workers, state["source_revision"],
                               timeout_seconds=30 if deadline is not None else SYMBOL_TIMEOUT_SECONDS,
                               capacity_callback=capacity_changed, request=request)
                  if worker_pool is None else worker_pool.scan(
                      stocks, settings, contexts, run_dir, workers, state["source_revision"], request=request,capacity_callback=capacity_changed))
        for result, current_codes in stream:
            if (run_dir / 'cancel').exists():
                break
            if result is not None:
                if period_progress is not None:
                    period_progress.accept(result)
                with (run_dir / "results.jsonl").open("a", encoding="utf-8") as result_file:
                    result_file.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n")
                state["completed"] += 1
                if period_progress is not None:
                    state['completed_symbols'] = period_progress.finished
                    state['period_progress'] = period_progress.snapshot()
                    state['selected_count'] = len(period_progress.selected_symbols)
                else:
                    state['selected_count'] += int(any(r['selected'] for r in result['rows']))
                state["error_count"] += int(bool(result.get("error")) or any(
                    r.get("data_errors") and r['data_errors']!=['DATA_SOURCE_PREPARING'] for r in result["rows"]))
                state['source_waiting_count']=state.get('source_waiting_count',0)+sum(
                    r.get('data_errors')==['DATA_SOURCE_PREPARING'] for r in result['rows'])
                state['successful_period_count'] += successful_period_count(result)
                state["reused_combinations"] = state.get("reused_combinations", 0) + sum(bool(r.get("calculation_reused")) for r in result["rows"])
                state['reused_selections'] = state.get('reused_selections', 0) + sum(bool(r.get('selection_reused')) for r in result['rows'])
                state["symbol_seconds_total"] = round(state.get("symbol_seconds_total", 0) + result.get("seconds", 0), 3)
                resources = result.get('execution_metrics') or {}
                if resources:
                    for source, target in (('cpu_seconds','task_cpu_seconds_total'),
                                           ('slot_wait_seconds','compute_slot_wait_seconds_total')):
                        state[target] = round(state.get(target,0) + resources.get(source,0),4)
                for row in result["rows"]:
                    if row.get('period_timings_ms'):
                        costs = state.setdefault('period_cost_seconds',{})
                        for period, value in row['period_timings_ms'].items():
                            costs[period] = round(costs.get(period,0) + value/1000,4)
                    market = row.get("market", result.get("market", "a"))
                    cutoff = row.get("source_closed_at")
                    periods = state.get("market_cutoffs", {}).get(market, {})
                    if row.get("frequency") in periods and type(cutoff) is int:
                        previous = periods[row["frequency"]]
                        periods[row["frequency"]] = cutoff if previous is None else max(previous, cutoff)
            state.update(current_codes=current_codes,
                         elapsed_seconds=round(time.time() - state["started_at"], 1), updated_at=time.time())
            publish_status()
            if window_cutoff is not None and not window_closed:
                committed_at = time.time()
                if committed_at >= window_cutoff + NOTIFICATION_LIFETIME:
                    window_closed = True
                    save_window_coverage(run_dir.parent, window_period, window_cutoff, served_in_window)
                elif (result is not None and committed_at >= window_cutoff and result.get('market','a') == 'a'
                      and window_period in (result.get('requested_frequencies') or [r['frequency'] for r in result['rows']])):
                    served_in_window.add(result['code'])
        if state['completed'] < state['total'] and time_budget_expired(request):
            raise ScreeningTimeBudget()
        state["scan_elapsed_seconds"] = round(time.time() - scan_started, 1)
        if (run_dir / "cancel").exists():
            raise ScreeningCancelled()
        if state['completed'] != state['total']:
            raise RuntimeError(f"选股工作进程已退出，仅提交 {state['completed']} / {state['total']} 个计算项")
        state["status"] = "completed"
        state["phase"] = "finished"
    except ScreeningCancelled:
        state.update(status="cancelled", phase="finished")
    except ScreeningTimeBudget:
        state.update(status='cancelled', phase='finished', stop_reason='time_budget',
                     error=f"午间选股已达到时间上限，保留已完成的 {state['completed']} / {state['total']} 个计算项；未完成范围等待后续选股。")
    except Exception as exc:
        traceback.print_exc()
        state.update(status="failed", phase="finished", error=f"{type(exc).__name__}: {exc}")
    finally:
        if stream is not None and hasattr(stream, 'close'):
            stream.close()
        if served_in_window:
            save_window_coverage(run_dir.parent, window_period, window_cutoff, served_in_window)
    state.update(current_codes=[], finished_at=time.time(), elapsed_seconds=round(time.time() - state["started_at"], 1))
    publish_status()
    if state['status'] == 'completed' and request.get('rolling_window_targets'):
        from .rolling_maintenance import launch
        state['rolling_window_maintenance'] = launch(run_dir,request,contexts,stocks,state['source_revision'])
        publish_status()



if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    # 辅助导入 chanlun.screening.runner。执行该标准模块，
    # 以便其取消异常不会被 -m __main__ 复制中定义的二类模块误认为失败。
    from chanlun.screening.runner import run_screening as execute_screening
    execute_screening(parser.parse_args().run_dir.resolve())
