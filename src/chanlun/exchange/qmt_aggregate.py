"""发现 QMT 的 30 分钟聚合结果确有矛盾时，用组成它的六根真实 5 分钟 K 线重建。"""
import hashlib
import json

import numpy as np
import pandas as pd


_VALUES = ['open', 'high', 'low', 'close', 'volume']
_BASIS = ('structure_price_quantum', 'price_basis_revision',
          'price_basis_provider', 'price_basis_adjustment')
_MAX_RECONSTRUCTIONS = 8  # 绑定可选的本地读取；较大失败仍被拒绝。


def _valid_source(frame, code, *, geometry=True, frequency=None):
    if (not isinstance(frame, pd.DataFrame) or frame.empty
            or not set(['code', 'date', *_VALUES]).issubset(frame.columns)
            or not isinstance(frame.date.dtype, pd.DatetimeTZDtype)
            or not frame.index.is_unique
            or frame.date.isna().any() or frame.date.duplicated().any() or frame.index.has_duplicates
            or not frame.date.is_monotonic_increasing or not frame.code.eq(code).all()
            or frame.attrs.get('bar_time_label') not in (None, 'end')
            or frequency and 'frequency' in frame and not frame.frequency.eq(frequency).all()
            or frame.attrs.get('qmt_listing_history_conflict') is True):
        return False
    values = frame[_VALUES].to_numpy(dtype=float)
    if (not np.isfinite(values).all() or (values[:, :4] <= 0).any()
            or (values[:, 4] < 0).any()):
        return False
    return not geometry or not _bad_geometry(frame).any()


def _bad_geometry(frame):
    return ((frame.high < frame[['open', 'close', 'low']].max(axis=1))
            | (frame.low > frame[['open', 'close', 'high']].min(axis=1)))


def _record(row):
    return {'time': pd.Timestamp(row.date).isoformat(),
            **{name: float(getattr(row, name)) for name in _VALUES}}


def reconstruct_thirty_minute(frame, code, read_five):
    """仅接受观察到的零成交量极值遗漏，绝不进行任意修复。

    原始的开、关以及音量值必须总计等于六行的总和；原始数据中的high/low值必须等于正数值子集。如果基础数据发生更改、网格不完整、来源数据无效，
    或者存在其他相关差异，那么原始数据将被拒绝处理。每次替换时，都会保留原有的数据及其来源行，这些数据会在冻结证据和输入指纹的确定性元数据中得到体现。
    """
    if not _valid_source(frame, code, geometry=False, frequency='30m'):
        return frame
    invalid = frame.loc[_bad_geometry(frame)]
    if invalid.empty or len(invalid) > _MAX_RECONSTRUCTIONS:
        return frame
    if any(frame.attrs.get(key) in (None, '') for key in _BASIS):
        return frame
    corrections = []
    for index, original in invalid.iterrows():
        closing = pd.Timestamp(original.date).tz_convert('Asia/Shanghai')
        if (closing.second or closing.microsecond or closing.nanosecond
                or closing.hour * 60 + closing.minute not in (600, 630, 660, 690, 810, 840, 870, 900)):
            return frame
        opening = closing - pd.Timedelta(minutes=30)
        try:
            source = read_five(opening, closing)
        except Exception:
            # 可选的重建失败不能授权修改原始行或隐藏其现有的INVALID_BARS拒绝。
            return frame
        if not _valid_source(source, code, frequency='5m'):
            return frame
        if any(source.attrs.get(key) != frame.attrs[key] for key in _BASIS):
            return frame
        expected = pd.date_range(opening + pd.Timedelta(minutes=5), closing, freq='5min')
        if len(source) != 6 or list(source.date) != list(expected):
            return frame
        traded = source.loc[source.volume > 0]
        if traded.empty or len(traded) == len(source):
            return frame
        derived = {'open': source.open.iloc[0], 'high': source.high.max(),
                   'low': source.low.min(), 'close': source.close.iloc[-1],
                   'volume': source.volume.sum()}
        if (any(float(derived[key]) != float(original[key]) for key in ('open', 'close', 'volume'))
                or float(traded.high.max()) != float(original.high)
                or float(traded.low.min()) != float(original.low)):
            return frame
        source_rows = [_record(row) for row in source.itertuples(index=False)]
        corrections.append((index, derived, {'original': _record(original), 'source_5m': source_rows,
            'source_sha256': hashlib.sha256(json.dumps(source_rows, sort_keys=True,
                                                     allow_nan=False).encode()).hexdigest()}))
    result = frame.copy()
    for index, derived, _proof in corrections:
        for name, value in derived.items():
            result.at[index, name] = value
    result.attrs['qmt_30m_reconstruction'] = {
        'schema': 'qmt-complete-5m-aggregate-v1', 'source_frequency': '5m',
        'bar_time_label': 'end', 'price_basis_revision': frame.attrs['price_basis_revision'],
        'reason': 'native_extrema_omitted_zero_volume_source_rows',
        'rows': [proof for _index, _derived, proof in corrections],
    }
    return result
