import json

from chanlun.screening import runner
from chanlun.screening.cache import input_fingerprint, published_input_matches
from chanlun.screening.markets import market_context, storage_symbol
from tests.test_structure_pipeline import sample_frame


def test_discovery_only_reads_a_verified_exact_snapshot(tmp_path):
    code, period = 'FIXTURE', '5m'
    frame = sample_frame().iloc[:240].copy()
    stock = {'code':code, 'name':code, 'market':'currency'}
    context = market_context('currency', code, frame.date.iloc[-1].to_pydatetime(), period, 20, 30)
    settings = {'strategy':'direct_structural', 'alert_mode':'native_center_signals',
                'frequencies':[period], 'point_types':list(runner.POINT_TYPES), 'structural_levels':[0]}
    folder = tmp_path / 'cache'
    def scan(data, **options):
        row, = runner.scan_symbol(stock, {**settings, **options}, {period:context}, tmp_path, cache_root=folder,
                                  revision='offline', _frozen_frames={period:data}, _publish_evidence=False)['rows']
        assert not row.get('error') and not row.get('data_errors')
        return row
    assert not scan(frame)['calculation_reused']
    path = folder / (storage_symbol(code, 'currency')+'_5m.json.gz')
    contents, stamp = path.read_bytes(), path.stat().st_mtime_ns
    fingerprint = input_fingerprint(frame,code,period)
    assert published_input_matches(path,fingerprint)
    found = scan(frame, _discovery_read_only=True, point_types=['3buy'])
    assert found['calculation_reused'] and not found['selection_reused']
    revised = frame.copy()
    revised.iloc[-1,revised.columns.get_loc('volume')] += 1
    assert not scan(revised, _discovery_read_only=True)['calculation_reused']
    # 错误的侧边文件即使声称命中，也不能授权使用不同内容的计算结果。
    query = input_fingerprint(revised,code,period)
    path.with_suffix('.input-ref.json').write_text(json.dumps({'file':f'inputs/{query}.invalid.parquet'}))
    assert published_input_matches(path,query)
    assert not scan(revised, _discovery_read_only=True)['calculation_reused']
    assert (path.read_bytes(), path.stat().st_mtime_ns) == (contents, stamp)
