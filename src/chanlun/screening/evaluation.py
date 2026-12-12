"""区分分析暂不可用与已核验且没有信号两种结果。"""
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from zoneinfo import ZoneInfo


POLICY_UNAVAILABLE = 'SOURCE_SIGNAL_POLICY_UNAVAILABLE'
DATA_FAILURES = frozenset({
    'STALE_DATA', 'INVALID_BARS', 'INSUFFICIENT_HISTORY', 'NO_VOLUME',
    'CLOSING_BAR_UNVERIFIED', 'DATA_GAPS', 'LISTING_METADATA_CONFLICT',
    'CALENDAR_COVERAGE_UNKNOWN', 'INVALID_SESSION', 'INVALID_SESSION_EVIDENCE',
    'DATA_SOURCE_UNAVAILABLE', 'BAR_TIME_LABEL_UNAVAILABLE',
    'SESSION_CALENDAR_UNAVAILABLE', 'SYMBOL_METADATA_UNAVAILABLE',
})

SEMANTIC_REASON_LABELS = {
    'SOURCE_SECOND_ORIGIN_MISMATCH': '二类点与原转折来源不一致',
    'SOURCE_SECOND_ORIGIN_UNPROVEN': '二类点的独立转折来源尚未核验',
    'SOURCE_SECOND_FIRST_PARENT_REQUIRED': '二类点必须有已确认、同级同向且可追溯的一类父点',
    'COINCIDENT_POINT_CLASS_EXCLUDED': '同一转折只发布一个类别，二三类重合不重复发布',
    'SOURCE_THIRD_REVERSAL_UNPROVEN': '反转后三类点的一类来源、首次回试或中枢边界尚未核验',
    'SOURCE_CENTER_OWNERSHIP_UNVERIFIED': '当前源视图中的唯一中枢归属尚未核验',
    'SOURCE_TREND_ENTRY_NOT_CENTER_BRIDGE': '比较进入段不对应两中枢之间的连接',
    'SOURCE_TREND_COMPARISON_LEG_OUTSIDE_SOURCE': '比较段越过已确认线段范围',
    'SOURCE_TREND_PARENT_UNPROVEN': '父级一类点的趋势来源尚未证实',
    'SOURCE_TREND_CLOCK_PENDING': '趋势证据尚未到可知时刻',
    'SOURCE_TREND_CLOCK_UNAVAILABLE': '缺少趋势证据的可知时钟',
    'SOURCE_TREND_MEMBER_NOT_CONFIRMED': '趋势成员尚未完成确认',
    'SOURCE_TREND_NOT_TERMINAL_CENTER_PAIR': '比较中枢不是确认线段前缀中的最后一对',
    'SOURCE_TREND_TERMINAL_NOT_CONFIRMED_END': '末端比较段不对应前缀最后一条确认线段',
    'SOURCE_TREND_COMPARISON_LEG_MISMATCH': '比较段与冻结来源不一致',
    'SOURCE_TREND_COMPARISON_ROLE_MISMATCH': '比较段的进入或离开角色不一致',
    'SOURCE_TREND_PRICE_ANCHOR_OUTSIDE_DEPARTURE': '价格锚点不在末端离开段内',
    'SOURCE_TREND_PRICE_EXTREME_MISMATCH': '价格锚点与来源极值不一致',
    'SOURCE_TREND_TWO_CENTERS_REQUIRED': '缺少已核验的同级趋势中枢对',
    'SOURCE_TREND_CENTER_SEQUENCE_INVALID': '相邻中枢的完整价格范围未在比较方向上分离',
    'SOURCE_TREND_SOURCE_MISMATCH': '趋势来源证据不一致',
    'SOURCE_TREND_POINT_MISMATCH': '买卖点与趋势证据不一致',
    'SOURCE_TREND_PARENT_MISMATCH': '二类点的父点来源不一致',
    'SOURCE_TREND_SECOND_RETEST_MISMATCH': '二类点回试与已核验父点不一致',
    'SOURCE_SECOND_REBOUND_UNPROVEN': '从一类点实际极值起，已确认笔未能证明完整反弹或回落与其后的首次回试',
    'SOURCE_TREND_INDEX_SCHEME_UNSUPPORTED': '当前证据不支持此来源索引口径',
    'SOURCE_TREND_NOT_APPLICABLE': '当前候选不适用该趋势证明',
    'SOURCE_SEMANTIC_WINDOW_UNAVAILABLE': '缺少源规则诊断所需的筛选时间范围',
}


def frame_time_metadata(frame):
    """复制仅记录的合约；修剪继承的事件到实际行。"""
    metadata = {}
    if 'source_time_contract' in frame.attrs:
        metadata['source_time_contract'] = deepcopy(frame.attrs['source_time_contract'])
    if 'source_auxiliary_events' in frame.attrs:
        events = frame.attrs['source_auxiliary_events']
        stamps = {int(stamp.timestamp()) for stamp in frame.date} if events else set()
        metadata['source_auxiliary_events'] = [deepcopy(event) for event in events
            if isinstance(event, dict) and type(event.get('time')) is int and event['time'] in stamps]
    return metadata


def recent_source_semantics(snapshot, context, point_types):
    """仅保留此选择窗口的源准入决定。

    被拒录取的记录并不会产生分数。Pending/legacy的记录仍然未被验证，因此无法将不完整的来源信息转化为有效的反馈。
    """
    records = (snapshot.get('signal_semantic_checks') or {}).get('records') or []
    if not records:
        return [], []
    if (not isinstance(context.get('recent_from'), str) or not isinstance(context.get('anchor_from'), str)
            or type(context.get('cutoff')) is not int):
        return [], [{'status': 'unverified', 'reason': 'SOURCE_SEMANTIC_WINDOW_UNAVAILABLE'}]
    from chanlun.screening.markets import bar_session_date
    zone = ZoneInfo(context.get('session_timezone', 'Asia/Shanghai'))
    rejected, pending, seen = [], [], set()
    for original in records:
        anchor, known = original.get('anchor_at'), original.get('available_at')
        if (original.get('point_type') not in point_types or type(anchor) is not int or type(known) is not int
                or not anchor <= known <= context['cutoff']):
            continue
        if (bar_session_date(anchor, zone).isoformat() < context['anchor_from']
                or bar_session_date(known, zone).isoformat() < context['recent_from']):
            continue
        record = {key: deepcopy(original[key]) for key in (
            'point_id', 'point_type', 'anchor_at', 'available_at', 'center_id', 'reason', 'status', 'parent_reason', 'origin_reason',
        ) if key in original}
        record['status'] = record.get('status') if record.get('status') in {'pending', 'rejected'} else 'unverified'
        if not isinstance(record.get('reason'), str) or not record['reason']:
            continue
        identity = tuple(record.get(key) for key in ('point_id', 'reason', 'status', 'anchor_at', 'available_at'))
        if identity in seen:
            continue
        seen.add(identity)
        (rejected if record['status'] == 'rejected' else pending).append(record)
    return rejected, pending


def signal_activity(row):
    """被拒绝或历史的点并非证明没有信号存在。"""
    return any(row.get('structure_counts', {}).values()) or any(row.get(key) for key in (
        'selected', 'observations', 'recent_rejections', 'historical_confirmed',
        'consolidation_alerts', 'confirmed_buys',
        'confirmed_sells', 'unconfirmed_buys', 'unconfirmed_sells', 'source_rejections',
    ))


def snapshot_diagnostics(snapshot, source_revision):
    keys = ('source_engine', 'source_engine_revision', 'source_input_sha256',
            'signal_policy_complete', 'signal_policy_status', 'signal_policy_error',
            'signal_certificate_status', 'signal_type_status')
    return {'schema': 'screening-evaluation-diagnostics-v1',
            'source_revision': source_revision,
            **{key: deepcopy(snapshot[key]) for key in keys if key in snapshot}}


def save_failure_sample(directory, row, frame, snapshot, *, limit=2):
    """在每次运行过程中，每个market/period/failure状态中最多只能冻结两个精确输入。

    原子目录声明跨进程的工作范围。所有其他失败的行保留其输入指纹和诊断信息在results.jsonl；此样本明确为诊断用途，永远不能成为候选证据。
    """
    group = hashlib.sha256(json.dumps([
        row.get('market', 'a'), row['frequency'], POLICY_UNAVAILABLE,
        (row.get('evaluation_diagnostics') or {}).get('signal_policy_status', 'unavailable'),
    ]).encode()).hexdigest()[:20]
    root = Path(directory) / 'diagnostic_samples' / group
    try:
        root.mkdir(parents=True, exist_ok=True)
        for slot in range(limit):
            sample = root / str(slot)
            try:
                sample.mkdir()
            except FileExistsError:
                continue
            from chanlun.screening.evidence import save_evidence
            manifest = save_evidence(sample, row['code'], row['frequency'], frame, snapshot)
            description = {'schema': 'screening-failure-sample-v1',
                           'code': row['code'], 'market': row.get('market', 'a'),
                           'frequency': row['frequency'],
                           'evaluation_diagnostics': row['evaluation_diagnostics'],
                           'evidence': manifest}
            (sample / 'manifest.json').write_text(json.dumps(
                description, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            return {'status': 'complete', 'directory': sample.relative_to(directory).as_posix(),
                    'evidence': manifest}
        return {'status': 'not_sampled', 'limit_per_market_period': limit}
    except (OSError, ValueError, TypeError) as exc:
        # 可选的诊断存储必须保留原始失败。
        return {'status': 'unavailable', 'error_type': type(exc).__name__}


def evaluation_summary(payload):
    """统计唯一符号-周期结果数量，包括旧保存的运行格式。"""
    def identity(row, frequency=None):
        return row.get('market', 'a'), row['code'], frequency or row['frequency']

    processed = {identity(row) for row in payload.get('processed_periods', [])}
    categories = {}
    policy = set()
    for error in payload.get('errors', []):
        if not error.get('code') or error.get('signal_type') == 'consolidation_divergence':
            continue
        reasons = set(error.get('reasons') or []) | set(error.get('evaluation_errors') or [])
        periods = ([error['frequency']] if error.get('frequency')
                   else payload.get('settings', {}).get('frequencies', []))
        # 那些未知的旧故障仍然属于分析中的故障，并不代表着数据缺失的情况。
        category = ('source_waiting_periods' if reasons == {'DATA_SOURCE_PREPARING'}
                    else 'data_failed_periods' if reasons and reasons <= DATA_FAILURES
                    else 'evaluation_failed_periods')
        priority = {'source_waiting_periods': 0, 'data_failed_periods': 1,
                    'evaluation_failed_periods': 2}
        for frequency in periods:
            key = identity(error, frequency)
            if POLICY_UNAVAILABLE in reasons:
                policy.add(key)
            if priority[category] >= priority.get(categories.get(key), -1):
                categories[key] = category
    verified = {identity(row): row for row in payload.get('verified_periods', [])
                if identity(row) not in categories}
    partial = {identity(row) for row in payload.get('evaluation_warnings', [])
               if row.get('code') and row.get('frequency') and identity(row) not in categories}
    partial.update(key for key, row in verified.items() if row.get('evaluation_partial'))
    counters = Counter()
    periods = {}

    def add(key, field):
        counters[field] += 1
        periods.setdefault(key[2], Counter())[field] += 1

    for key in processed:
        add(key, 'processed_periods')
    for key, category in categories.items():
        add(key, category)
        if category != 'source_waiting_periods':
            add(key, 'failed_periods')
    for key in policy:
        add(key, 'policy_unavailable_periods')
    for key in partial:
        add(key, 'partial_periods')
    for key, row in verified.items():
        add(key, 'verified_periods')
        if row.get('signal_activity') is True:
            add(key, 'signal_periods')
        elif row.get('signal_activity') is False and key not in partial:
            add(key, 'no_signal_periods')
        else:
            add(key, 'signal_state_unknown_periods')

    fields = ('processed_periods', 'verified_periods', 'failed_periods',
              'policy_unavailable_periods', 'evaluation_failed_periods',
              'data_failed_periods', 'source_waiting_periods', 'partial_periods', 'signal_periods',
              'no_signal_periods', 'signal_state_unknown_periods')
    finished = (payload.get('status') not in {None, 'idle', 'starting', 'running'}
                and not payload.get('results_loading'))

    def project(counts):
        state = ('running' if not finished else
                 'incomplete' if payload.get('status') != 'completed'
                 or counts['failed_periods'] or counts['source_waiting_periods'] or counts['partial_periods']
                 or counts['verified_periods'] < counts['processed_periods'] else 'complete')
        return {**{field: counts[field] for field in fields}, 'state': state}

    return {**project(counters), 'by_frequency': {
        frequency: project(counts) for frequency, counts in sorted(periods.items())}}
