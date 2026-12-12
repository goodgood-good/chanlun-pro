"""共享已收盘的美股行情，仅在限定范围内复用日内前缀。

仅显式筛选路径生效。每个较新的截止时间会刷新重叠部分和尾部。会话变化、任何修正、源合同变更或自上次完整读取已过去五分钟，需进行完整历史验证。刷新失败时，
从未返回旧帧作为当前帧。
"""
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import threading
import weakref

import pandas as pd

from chanlun.exchange._lookback import get_lookback_timedelta
from chanlun.persistence.file_lock import interprocess_file_lock
from chanlun.tools.log_util import LogUtil
from chanlun.exchange.errors import SourcePreparationPending

FULL_RECHECK_SECONDS = 300
META = '_screening_history_cache'
NAMESPACE = 'longbridge_screening_history'
_guard = threading.Lock()
_locks = weakref.WeakValueDictionary()


def _transport_failure(error):
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    # 不要导入可选的SDK仅仅为了检查其公共错误。观察到的套接字令牌连接失败没有API/业务错误代码。
    message = str(getattr(error, 'message', None) or error)
    return (type(error).__name__ == 'OpenApiException' and getattr(error, 'code', None) is None
            and 'error sending request for url' in message and 'client error (Connect)' in message)


def _refresh_pending(code, frequency, end, reason):
    identity = {'provider':'longbridge', 'code':code, 'frequency':frequency,
                'cutoff':int(end.timestamp()), 'reason':reason}
    token = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return SourcePreparationPending({'progress_token':token, 'retry_after':3, 'reason':reason},
                                    code='longbridge_history_refresh_pending')


@lru_cache(maxsize=1)
def source_revision():
    root=Path(__file__).parent
    digest=hashlib.sha256()
    for name in ('screening_history_cache.py','exchange_cq.py','_lookback.py','kline_completion.py',
                 'price_basis.py','kline_precision.py'):
        digest.update(name.encode())
        digest.update((root/name).read_bytes())
    return digest.hexdigest()


def _source_attrs(frame):
    return {k: v for k, v in frame.attrs.items() if k != META}


def _fingerprint(frame):
    digest=hashlib.sha256(pd.util.hash_pandas_object(frame,index=False).values.tobytes())
    digest.update(json.dumps(_source_attrs(frame),sort_keys=True,default=str,allow_nan=False).encode())
    return digest.hexdigest()


def _completed(frame,frequency,end):
    if frame is None or frame.empty or frame.attrs.get('fetch_incomplete'):
        return None
    if (not {'date','open','high','low','close','volume'}.issubset(frame.columns)
            or not isinstance(frame.date.dtype,pd.DatetimeTZDtype) or frame.date.duplicated().any()
            or not frame.date.is_monotonic_increasing
            or frame.attrs.get('price_basis_provider')!='longbridge'
            or frame.attrs.get('price_basis_adjustment')!='forward'):
        return None
    # 供应商标记开盘时刻，只有恰好收于截止点的有序前缀才能写入缓存。
    last_open = end - pd.Timedelta(minutes=int(frequency[:-1]))
    stop = frame.date.searchsorted(last_open, side="right")
    if not stop or frame.date.iloc[stop - 1] != last_open:
        return None
    value = frame.iloc[:stop].copy(deep=False)
    value.attrs = _source_attrs(frame)
    value["date"] = value.date.dt.tz_convert("Asia/Shanghai")
    return value


def _window(frame, start, end, frequency):
    first = frame.date.searchsorted(start)
    stop = frame.date.searchsorted(end - pd.Timedelta(minutes=int(frequency[:-1])), side="right")
    result = frame.iloc[first:stop].reset_index(drop=True)
    result.attrs = _source_attrs(frame)
    return result


def _published(frame, meta):
    frame.attrs[META] = {key: meta[key] for key in ("full_checked_at", "checked_at", "through", "mode")}
    return frame


def load_screening_history(*,code,frequency,end,observed,loader,start=None,storage=None,force=False):
    end,observed=pd.Timestamp(end),pd.Timestamp(observed)
    start=end-get_lookback_timedelta(frequency,market='us') if start is None else pd.Timestamp(start)
    if end>observed or start>=end:
        return loader(None)
    def read(overlap):
        try:
            result = loader(overlap)
        except Exception as exc:
            # 容量等待和取消已有一份明确的合同；保留这些异常类型，而不是重新分类它们。
            from chanlun.exchange.quote_capacity import QuoteConnectionBusy, QuoteConnectionCancelled
            from chanlun.exchange.longbridge_history_limit import LongbridgeHistoryBusy
            if isinstance(exc, (QuoteConnectionBusy, QuoteConnectionCancelled, LongbridgeHistoryBusy,
                                SourcePreparationPending)):
                raise
            if _transport_failure(exc):
                raise _refresh_pending(code, frequency, end, 'transport_unavailable') from exc
            raise
        if (getattr(result, 'attrs', {}) or {}).get('fetch_incomplete'):
            # 不完整的传输数据并不能证明已验证的旧前缀已经发生了变化。切勿将失败的尾部数据升级为完整的读取操作，也切勿将旧前缀作为当前请求的窗口来发布。
            raise _refresh_pending(code, frequency, end, 'incomplete_response')
        return result
    if storage is None:
        from chanlun.persistence.file_db import fdb
        storage=fdb
    key=(hashlib.sha256(code.encode()).hexdigest()[:32],frequency)
    path=storage._kline_parquet_path(NAMESPACE,*key).with_suffix('.parquet.lock').resolve()
    with _guard:
        lock=_locks.get(path)
        if lock is None:
            lock=threading.RLock()
            _locks[path]=lock
    with lock,interprocess_file_lock(path):
        cached=storage.load_klines_parquet(NAMESPACE,*key)
        meta = cached.attrs.get(META) if cached is not None and not cached.empty else None
        previous_through = 0
        valid = False
        if isinstance(meta, dict):
            try:
                through = cached.date.iloc[-1] + pd.Timedelta(minutes=int(frequency[:-1]))
                if through.timestamp() == meta["through"]:
                    previous_through = meta["through"]
                    valid = (
                        not force and through <= end and meta["schema"] == 1
                        and meta["code"] == code and meta["frequency"] == frequency
                        and meta["revision"] == source_revision() and meta["mode"] in ("full", "tail")
                        and 0 <= observed.timestamp() - meta["full_checked_at"] < FULL_RECHECK_SECONDS
                        and meta["full_checked_at"] <= meta["checked_at"] <= observed.timestamp()
                        and meta["requested_start"] <= start.timestamp()
                        and through.tz_convert("America/New_York").date() == end.tz_convert("America/New_York").date()
                        and meta["fingerprint"] == _fingerprint(cached)
                    )
            except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
                valid = False

        def invalidate():
            nonlocal cached
            if cached is None or previous_through > end.timestamp():
                return
            if storage.save_klines_parquet(NAMESPACE,*key,pd.DataFrame()) is not True:
                raise OSError('Cannot invalidate corrected screening history')
            cached = None

        if force:
            invalidate()
        if valid and through == end:
            LogUtil.info(f'[screening_history] {code} {frequency} mode=shared cutoff={int(end.timestamp())}')
            return _published(_window(cached,start,end,frequency),meta)
        value=None
        mode='full'
        full_checked=observed.timestamp()
        if valid:
            old = cached.tail(64).reset_index(drop=True)
            tail=_completed(read(old.date.iloc[0]),frequency,end)
            if tail is not None:
                boundary = tail.date.searchsorted(old.date.iloc[-1], side="right")
                same = tail.iloc[:boundary].reset_index(drop=True)
                if _source_attrs(old) == same.attrs and old.equals(same):
                    value = pd.concat([cached, tail.iloc[boundary:]], ignore_index=True)
                    value.attrs = same.attrs
                    mode='tail'
                    full_checked=meta['full_checked_at']
                else:
                    invalidate()
        if value is None:
            raw=read(None)
            value=_completed(raw,frequency,end)
            if value is None:
                # 使被拒绝的刷新操作无效，这样后续的调用者就无法恢复刚刚未能通过源验证的前缀了。
                invalidate()
                return raw
        value=_window(value,start,end,frequency)
        if value.empty:
            return value
        current={'schema':1,'code':code,'frequency':frequency,'revision':source_revision(),
                 'requested_start':start.timestamp(),'full_checked_at':full_checked,
                 'checked_at':observed.timestamp(),'through':end.timestamp(),'mode':mode,
                 'fingerprint':_fingerprint(value)}
        # 历史请求不可覆盖更新的截止点。返回帧不共享缓存中的行情或内部元数据。
        if end.timestamp()>=previous_through:
            stored = value.copy()
            stored.attrs[META] = current
            storage.save_klines_parquet(NAMESPACE,*key,stored)
        LogUtil.info(f'[screening_history] {code} {frequency} mode={mode} rows={len(value)}')
        return _published(value, current)
