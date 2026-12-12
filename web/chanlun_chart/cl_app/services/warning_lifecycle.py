"""从冻结的原始通知和后续行情复核已有预警的确认、失效或待定状态。"""

from __future__ import annotations

import math
import re
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from chanlun.screening.evidence import load_evidence


SCHEMA = 'warning-lifecycle-v1'
UNIT_FIELDS = ('unit_id', 'direction', 'start_time', 'end_time', 'start_tick',
               'end_tick', 'low_tick', 'high_tick', 'locked', 'confirmed_at', 'price_basis_revision')
REASONS = {
    'EVIDENCE_UNAVAILABLE': '当前证据不足，保留原预警等待复核',
    'PRICE_BASIS_CHANGED': '价格基准变化，等待同一基准的结构重新核验',
    'STRUCTURE_REPLACED': '原中枢或比较段已被新的结构划分替代',
    'COMPLETED_WITHOUT_SIGNAL': '原候选段已确认完成，但未形成对应买卖点或背驰',
    'AREA_DECAY_REFUTED': '当前同向累计面积已不小于参考段，原面积衰减假设不再成立',
    'PARENT_EXTREME_BROKEN': '回试突破所绑定的一类点极值，原二类候选的不破极值分支不再成立',
    'CORE_BOUNDARY_BROKEN': '首次回试或回抽越过中枢边界，原第三类候选条件不再成立',
    'BOUNDARY_CONTACT': '回试或回抽触及中枢边界，继续观察，不作确认',
    'CANDIDATE_UPDATED': '候选拐点已更新，原结构假设仍在观察中',
    'STRUCTURE_OBSERVING': '原结构假设尚未被否定，继续观察并等待完成',
    'CONFIRMED': '原候选已形成对应确认信号',
}


def _units(snapshot):
    return {u['unit_id']: u for u in snapshot['screening_segments']}


def _points(snapshot):
    return [p for level in snapshot['levels'] for p in level.get('points', [])]


def bind_warning(snapshot, event):
    """绑定警告的验证源中的不可变比较所有权。"""
    consolidation = event.get('signal_type') == 'consolidation_divergence'
    if consolidation:
        source = next(a for a in snapshot.get('native_consolidation_alerts', [])
                      if a.get('hypothesis_id') == event.get('hypothesis_id') and a['status'] == 'warning')
        from chanlun.screening.consolidation import native_consolidation_source_valid
        if not native_consolidation_source_valid(snapshot, source):
            raise ValueError('invalid original consolidation proof')
        tail_id = source['signal_leg_unit_ids'][-1]
        fixed_ids = source['source_unit_ids'][:-1]
        comparison = source
    else:
        source = next(p for p in _points(snapshot) if p['point_id'] == event.get('point_id'))
        from chanlun.screening.center_evidence import is_point_preview, preview_source_valid
        centers = {c['center_id']: c for level in snapshot['levels'] for c in level['centers']}
        if not is_point_preview(source) or not preview_source_valid(snapshot, source, centers, snapshot['screening_segments']):
            raise ValueError('invalid original point preview proof')
        tail_id = source['anchor_unit_id']
        fixed_ids = [key for key in source['related_unit_ids'] if key != tail_id]
        comparison = source.get('divergence') or {}
    units = _units(snapshot)
    center = next(c for level in snapshot['levels'] for c in level['centers'] if c['center_id'] == source['center_id'])
    parent = next((p for p in _points(snapshot) if p['point_id'] == source.get('parent_point_id')), None)
    tail = units[tail_id]
    owners = {center['center_id']}
    if comparison.get('first_center_id'):
        owners.add(comparison['first_center_id'])
    if parent and (parent.get('divergence') or {}).get('first_center_id'):
        owners.add(parent['divergence']['first_center_id'])
    frames = {c['center_id']: {'core':deepcopy(c['core']), 'view_id':c.get('view_id')}
              for level in snapshot['levels'] for c in level['centers'] if c['center_id'] in owners}
    if len(frames) != len(owners):
        raise ValueError('warning comparison center evidence is incomplete')
    return {
        'schema': SCHEMA, 'symbol': snapshot['symbol'], 'frequency': snapshot['source_frequency'],
        'price_basis_revision': snapshot['price_basis_revision'], 'bound_at': snapshot['source_closed_at'],
        'signal_type': event['signal_type'], 'point_type': event['point_type'],
        'center_id': center['center_id'], 'core': deepcopy(center['core']),
        'center_frames': frames,
        'preview_key': source.get('preview_key'), 'hypothesis_id': source.get('hypothesis_id'),
        'tail_start': tail['start_time'], 'direction': tail['direction'],
        'fixed_units': [{k: units[key].get(k) for k in UNIT_FIELDS} for key in fixed_ids],
        'parent_point_id': source.get('parent_point_id'), 'parent_tick': parent.get('anchor_tick') if parent else None,
        'compare_ids': comparison.get('compare_leg_unit_ids', []),
        'signal_start': units[comparison['signal_leg_unit_ids'][0]]['start_time'] if comparison else tail['start_time'],
        'anchor_at': source['anchor_at'], 'anchor_tick': source['anchor_tick'],
    }


def assess_warning(hypothesis, snapshot, frame):
    """返回从封闭输入中观察/更新/无效/确认/待定的状态。

    出现“历史窗口”缺失或计算不完整的情况，并不构成否定性的证据。
    该函数并不考虑未来的K线走势或以往的结果。
    """
    def result(state, reason, **details):
        return {'schema': SCHEMA, 'state': state, 'reason_code': reason,
                'reason': REASONS[reason], 'checked_at': snapshot.get('source_closed_at'), **details}

    try:
        h = hypothesis
        cutoff = snapshot['source_closed_at']
        dates = [int(t.timestamp()) for t in frame.date]
        if (h.get('schema') != SCHEMA or snapshot['symbol'] != h['symbol']
                or snapshot['source_frequency'] != h['frequency'] or cutoff < h['bound_at']
                or snapshot.get('segment_construction', {}).get('status') == 'unresolved'
                or snapshot.get('center_processing', {}).get('complete') is False
                or frame.empty or dates[-1] != cutoff or any(a >= b for a, b in zip(dates, dates[1:]))):
            return result('pending', 'EVIDENCE_UNAVAILABLE')
        consolidation = h['signal_type'] == 'consolidation_divergence'
        if (snapshot.get('native_consolidation_error') if consolidation
                else snapshot.get('point_preview_checked') is not True):
            return result('pending', 'EVIDENCE_UNAVAILABLE')
        if snapshot['price_basis_revision'] != h['price_basis_revision']:
            return result('pending', 'PRICE_BASIS_CHANGED')
        confirmed = (any(a.get('hypothesis_id') == h['hypothesis_id'] and a.get('status') == 'confirmed'
                         and a.get('available_at', math.inf) <= cutoff
                         for a in snapshot.get('native_consolidation_alerts', [])) if consolidation else
                     any(p.get('preview_key') == h['preview_key'] and p.get('status') == 'confirmed'
                         and p.get('available_at', math.inf) <= cutoff
                         for p in _points(snapshot)))
        if confirmed:
            return result('confirmed', 'CONFIRMED')
        units = _units(snapshot)
        earliest = min([h['tail_start'], *(u['start_time'] for u in h['fixed_units'])])
        if int(frame.date.iloc[0].timestamp()) > earliest:
            return result('pending', 'EVIDENCE_UNAVAILABLE')
        centers = {c['center_id']: c for level in snapshot['levels'] for c in level['centers']}
        center = centers.get(h['center_id'])
        if (not center or center.get('core') != h['core'] or center.get('superseded_at') is not None
                or any(key not in centers or centers[key].get('core') != original['core']
                       or centers[key].get('view_id') != original['view_id']
                       for key, original in h.get('center_frames', {}).items())
                or any(key not in units or any(units[key].get(k) != u.get(k) for k in UNIT_FIELDS)
                       for u in h['fixed_units'] for key in [u['unit_id']])):
            return result('invalidated', 'STRUCTURE_REPLACED')
        tails = [u for u in units.values() if u['start_time'] == h['tail_start'] and u['direction'] == h['direction']]
        if len(tails) != 1:
            return result('invalidated', 'STRUCTURE_REPLACED')
        tail = tails[0]
        if tail.get('available_at', cutoff) > cutoff:
            return result('pending', 'EVIDENCE_UNAVAILABLE')
        if tail['locked']:
            return result('invalidated', 'COMPLETED_WITHOUT_SIGNAL')
        quantum = Decimal(str(snapshot['structure_price_quantum']))
        if h['tail_start'] not in dates:
            return result('pending', 'EVIDENCE_UNAVAILABLE')
        start = dates.index(h['tail_start'])
        # 仅同一未完成的笔可能移动其候选端点。
        side = 'high' if h['direction'] == 'up' else 'low'
        prices = [Decimal(str(v)) for v in frame[side].iloc[start:]]
        if (not quantum.is_finite() or quantum <= 0 or not prices or not all(v.is_finite() for v in prices)
                or not math.isfinite(float(frame.close.iloc[-1]))):
            return result('pending', 'EVIDENCE_UNAVAILABLE')
        extreme = (max if side == 'high' else min)(prices)
        anchor_tick = int((extreme / quantum).to_integral_value())
        anchor_at = (tail['end_time'] if anchor_tick == tail['end_tick']
                     else dates[start + prices.index(extreme)])
        metrics = {'anchor_tick': anchor_tick, 'anchor_at': anchor_at, 'anchor_price': float(anchor_tick * quantum),
                   'latest_close': float(frame.close.iloc[-1]), 'price_basis_revision': snapshot['price_basis_revision']}
        kind = h['point_type']
        if kind.startswith('3'):
            boundary = h['core']['zg_tick' if kind.endswith('buy') else 'zd_tick']
            if anchor_tick < boundary if kind.endswith('buy') else anchor_tick > boundary:
                return result('invalidated', 'CORE_BOUNDARY_BROKEN', boundary_tick=boundary, **metrics)
            if anchor_tick == boundary:
                return result('observing', 'BOUNDARY_CONTACT', boundary_tick=boundary, **metrics)
        elif kind.startswith('2'):
            if h['parent_tick'] is None:
                return result('pending', 'EVIDENCE_UNAVAILABLE')
            if anchor_tick < h['parent_tick'] if kind.endswith('buy') else anchor_tick > h['parent_tick']:
                return result('invalidated', 'PARENT_EXTREME_BROKEN', boundary_tick=h['parent_tick'], **metrics)
        elif kind.startswith('1') or consolidation:
            hist = snapshot.get('chart', {}).get('higher_macd_raw_hist')
            if not isinstance(hist, list) or len(hist) != len(dates) or not h['compare_ids']:
                return result('pending', 'EVIDENCE_UNAVAILABLE')
            sign = 1 if h['direction'] == 'up' else -1
            values = [max(0., sign * float(v)) for v in hist]
            if not all(math.isfinite(float(v)) for v in hist):
                return result('pending', 'EVIDENCE_UNAVAILABLE')
            a_start = dates.index(units[h['compare_ids'][0]]['start_time'])
            a_end = dates.index(units[h['compare_ids'][-1]]['end_time'])
            c_start = dates.index(h['signal_start'])
            # 一个已形成但未锁定的首笔腿有其自身的测量终点。在等待确认期间，不要添加后续腿的列。Still-forming/repriced腿使用当前截止时刻，
            # 现有整理比较政策亦同。
            c_end = (dates.index(tail['end_time']) + 1 if not consolidation and not tail.get('forming')
                     and anchor_tick == tail['end_tick'] else len(dates))
            area_a, area_c = sum(values[a_start:a_end + 1]), sum(values[c_start:c_end])
            if area_a <= 0 or area_c <= 0:
                return result('pending', 'EVIDENCE_UNAVAILABLE')
            metrics.update(macd_area_a=area_a, macd_area_c=area_c, macd_area_ratio=area_c / area_a,
                           estimated_area_c=2 * area_c, estimate_factor=2, measurement_end_at=dates[c_end - 1])
            if area_c >= area_a:
                return result('invalidated', 'AREA_DECAY_REFUTED', **metrics)
        else:
            return result('pending', 'EVIDENCE_UNAVAILABLE')
        updated = anchor_tick != h['anchor_tick'] or anchor_at != h['anchor_at']
        return result('candidate_updated' if updated else 'observing',
                      'CANDIDATE_UPDATED' if updated else 'STRUCTURE_OBSERVING', **metrics)
    except (KeyError, TypeError, ValueError, IndexError, ArithmeticError):
        return result('pending', 'EVIDENCE_UNAVAILABLE')


def warning_reference(event):
    # 保持一个原始证明，绝不允许每个轮询更新形成递归链。
    reference = event.get('warning_reference') or event.get('invalidation_reference')
    if reference:
        return warning_reference(reference)
    return deepcopy({k: v for k, v in event.items()
        if k not in {'warning_hypothesis', 'warning_assessment', 'invalidation_reference'}})


def invalidation_update(assessment, period, run_id):
    return {'source_closed_at':period['source_closed_at'], 'evidence':deepcopy(period.get('evidence')),
            'evidence_run_id':run_id, 'latest_close':assessment.get('latest_close', period.get('latest_close')),
            'invalidation_checked_at':period['source_closed_at'], 'warning_assessment':assessment,
            'invalidation_reason':assessment['reason'], 'invalidation_reason_code':assessment['reason_code'],
            'metrics_at':period['source_closed_at'],
            **{k:assessment.get(k) for k in ('macd_area_a', 'macd_area_c', 'macd_area_ratio')}}


def read_warning_source(event, runs_root, cache, *, preserve_origin=False):
    run = event.get('evidence_run_id', '')
    manifest = event.get('evidence') or {}
    if not re.fullmatch(r'[a-f0-9]{32}', run):
        raise ValueError('warning evidence run is missing')
    key = (run, event['code'], event['frequency'], manifest.get('snapshot_sha256'), manifest.get('parquet_sha256'))
    if key not in cache:
        try:
            frame, snapshot, health = load_evidence(Path(runs_root) / run, event['code'], event['frequency'], manifest)
            if not health['verified']:
                raise ValueError('Unverified warning source')
        except (OSError,ValueError):
            from cl_app.services.warning_evidence import load_preserved
            frame,snapshot,health=load_preserved(event,runs_root)
        if not health['verified'] or snapshot['source_closed_at'] != event['source_closed_at']:
            raise ValueError('warning evidence has another cutoff')
        cache[key] = frame, snapshot
    if preserve_origin:
        from cl_app.services.warning_evidence import preserve
        try:
            preserve(event,runs_root)
        except (OSError,ValueError,KeyError):
            # Retention I/O 无法更改已上方验证过的源字节得出的结论。缺失的归档源保持明确。
            pass
    return cache[key]


def recheck_warning(previous, period, run_id, runs_root, cache):
    reference = warning_reference(previous)
    try:
        hypothesis = previous.get('warning_hypothesis')
        if not hypothesis:
            _, original = read_warning_source(reference, runs_root, cache,preserve_origin=True)
            hypothesis = bind_warning(original, reference)
        current = {**previous, **period, 'evidence_run_id': run_id}
        frame, snapshot = read_warning_source(current, runs_root, cache)
        outcome = assess_warning(hypothesis, snapshot, frame)
    except (OSError, ValueError, TypeError, KeyError, StopIteration):
        return {'schema': SCHEMA, 'state': 'pending', 'reason_code': 'EVIDENCE_UNAVAILABLE',
                'reason': REASONS['EVIDENCE_UNAVAILABLE'], 'checked_at': period.get('source_closed_at')}, None
    if outcome['state'] not in {'observing', 'candidate_updated'}:
        return outcome, None
    item = {**previous, 'source_closed_at': period['source_closed_at'],
            'latest_close': outcome['latest_close'], 'evidence': deepcopy(period['evidence']),
            'evidence_run_id': run_id, 'warning_reference': reference,
            'warning_hypothesis': deepcopy(hypothesis), 'warning_assessment': outcome,
            'warning_state': outcome['state'], 'preview_trigger_active': False,
            'candidate_updated': outcome['state'] == 'candidate_updated',
            'candidate_previous_price': (previous.get('anchor_price') if outcome['anchor_price'] != previous.get('anchor_price')
                                         else previous.get('candidate_previous_price', reference.get('anchor_price'))),
            **{k: outcome[k] for k in ('anchor_at', 'anchor_price', 'macd_area_a', 'macd_area_c',
                'macd_area_ratio', 'estimated_area_c', 'estimate_factor') if k in outcome}}
    if previous['signal_type'] == 'consolidation_divergence':
        outside = (outcome['anchor_tick'] > hypothesis['core']['zg_tick'] if hypothesis['direction'] == 'up'
                   else outcome['anchor_tick'] < hypothesis['core']['zd_tick'])
        item['core_position'] = 'breakout' if outside else 'inside'
    # 该临时登记编号是随候选人而生成的，并非某种固定的“持仓”标识。所谓的“持仓”风险管理计划其实拥有自己独立的流程与周期。
    if previous['point_type'].startswith(('1', '2')) and item.get('exit_plan'):
        item['exit_plan'] = deepcopy(item['exit_plan'])
        stop = item['exit_plan'].get('stop_loss') or {}
        if stop.get('status') == 'provisional':
            stop.update(price=outcome['anchor_price'], price_tick=outcome['anchor_tick'])
    return outcome, item
