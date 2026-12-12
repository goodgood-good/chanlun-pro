"""QMT 行情下载与读取使用的统一时间边界契约。"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import re


_SHANGHAI = ZoneInfo("Asia/Shanghai")


def qmt_exclusive_download_end(inclusive_end: datetime | str) -> str:
    """把业务侧包含端点的时刻转换为 QMT 下载接口的不包含端点。"""

    boundary = pd.Timestamp(inclusive_end)
    if pd.isna(boundary):
        raise ValueError("QMT 下载结束时刻无效")
    if boundary.tzinfo is not None:
        boundary = boundary.tz_convert(_SHANGHAI).tz_localize(None)
    return (boundary + pd.Timedelta(seconds=1)).strftime("%Y%m%d%H%M%S")


def attach_qmt_source_time_metadata(frame, frequency):
    """标注一个实际的适配器响应，而不更改任何行或价格。

    QMT 分钟K线使用结束标签，而保留的09:25/09:30 开盘打印是辅助拍卖事件，不是封闭的连续交易K线。
    此代码仅在适配器输出时运行。旧文件从未因价格元数据提及QMT而被推断或升级。
    """
    if not re.fullmatch(r'[1-9][0-9]*m', str(frequency)):
        return frame
    rules = ([{'local_time': clock, 'kind': 'opening_auction', 'continuous_bar': False}
              for clock in ('09:25:00', '09:30:00')] if frequency == '1m' else [])
    frame.attrs['source_time_contract'] = {
        'schema': 'source-time-contract-v1', 'provider': 'qmt',
        'source_frequency': frequency, 'time_label': 'end',
        'timezone': 'Asia/Shanghai', 'auxiliary_event_rules': rules,
    }
    events = []
    if frequency == '1m' and 'date' in frame and isinstance(frame.date.dtype, pd.DatetimeTZDtype):
        local = frame.date.dt.tz_convert(_SHANGHAI)
        mask = local.dt.hour.eq(9) & local.dt.minute.isin((25, 30)) & local.dt.second.eq(0)
        mask &= local.dt.microsecond.eq(0) & local.dt.nanosecond.eq(0)
        events = [{'time': int(stamp.timestamp()), 'kind': 'opening_auction', 'continuous_bar': False}
                  for stamp in local[mask]]
    frame.attrs['source_auxiliary_events'] = events
    return frame


__all__ = ("qmt_exclusive_download_end", "attach_qmt_source_time_metadata")
