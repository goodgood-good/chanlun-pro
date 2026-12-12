"""在相邻美股交易时段之间，限量复用长桥已完整获取的日内历史行情。

这是一个显示历史数据的缓存机制，其完整验证的截止时间为一小时。不过，这并不表示经过调整的历史价格永远不会改变。
活跃的会话、历史价格范围查询以及强制更新操作始终会使用该提供程序来获取数据。
"""

from datetime import timedelta
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import threading
import time
import weakref

import pandas as pd

from chanlun.exchange._lookback import get_lookback_timedelta
from chanlun.persistence.file_lock import interprocess_file_lock
from chanlun.tools.log_util import LogUtil


_MAX_AGE = 3600
_META = "longbridge_closed_history_cache"
_NAMESPACE = "longbridge_history"
_registry_lock = threading.Lock()
_locks = weakref.WeakValueDictionary()


def closed_us_session(observed):
    """保守的常规交易日边界，带有发布/开盘宽限期。

    调用方仅请求TradeSessions.Intraday。节假日可能导致未命中，绝不会跨可能的交易时段延长复用。
    """
    local = pd.Timestamp(observed).tz_convert("America/New_York")
    minutes = local.hour * 60 + local.minute
    if local.weekday() < 5 and 9 * 60 + 20 <= minutes <= 16 * 60 + 20:
        return None
    day = local.date()
    if local.weekday() < 5 and minutes < 9 * 60 + 20:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day.isoformat()


@lru_cache(maxsize=1)
def _source_revision():
    root = Path(__file__).parent
    digest = hashlib.sha256()
    for name in ("closed_history_cache.py", "exchange_cq.py", "_lookback.py",
                 "price_basis.py", "kline_precision.py"):
        digest.update(name.encode())
        digest.update((root / name).read_bytes())
    return digest.hexdigest()


def _fingerprint(frame):
    values = frame[["date", "open", "high", "low", "close", "volume"]]
    digest = hashlib.sha256(pd.util.hash_pandas_object(values, index=False).values.tobytes())
    attrs = {key: value for key, value in frame.attrs.items() if key != _META}
    digest.update(json.dumps(attrs, sort_keys=True, separators=(",", ":")).encode())
    return digest.hexdigest()


def _chart_frame(frame, valid_until=None):
    result = frame.copy(deep=True)
    result.attrs = {key: value for key, value in frame.attrs.items() if key != _META}
    if valid_until is not None:
        result.attrs["_history_source_valid_until"] = valid_until
    return result


def load_closed_us_history(*, code, frequency, observed, end, canonical, loader, storage=None, force=False):
    """仅重用来自此 exact closed-session epoch 的最近完整 frame。"""
    session = closed_us_session(observed)
    if (session is None or abs((observed - end).total_seconds()) > 600
            or closed_us_session(end) != session):
        return loader()
    if storage is None:
        from chanlun.persistence.file_db import fdb
        storage = fdb
    storage_code = hashlib.sha256(code.encode()).hexdigest()[:32]
    storage_frequency = frequency + ("_canonical" if canonical else "")
    key = (storage_code, storage_frequency)
    lock_path = storage._kline_parquet_path(_NAMESPACE, *key).with_suffix(".parquet.lock").resolve()
    with _registry_lock:
        lock = _locks.get(lock_path)
        if lock is None:
            lock = threading.RLock()
            _locks[lock_path] = lock
    started = time.perf_counter()
    # 持有一次共享文件事务通过获取和发布完成。仅凭原子替换无法阻止先前进程发布最后的。
    with lock, interprocess_file_lock(lock_path):
        revision = _source_revision()
        # 人工核验时还须替换或作废持久化的行情来源，以免以后重算时重新读出旧价格。
        if force:
            invalidated = storage.save_klines_parquet(_NAMESPACE, *key, pd.DataFrame())
            if invalidated is not True:
                raise OSError("历史缓存失效写入未成功，请待存储恢复后重试强制刷新")
        cached = None if force else storage.load_klines_parquet(_NAMESPACE, *key)
        if cached is not None and not cached.empty:
            meta = cached.attrs.get(_META) or {}
            try:
                age = observed.timestamp() - float(meta["validated_at"])
                valid = (
                    0 <= age < _MAX_AGE and meta["session"] == session
                    and meta["revision"] == revision and meta["code"] == code
                    and meta["frequency"] == frequency and meta["canonical"] is canonical
                    and cached.attrs.get("price_basis_provider") == "longbridge"
                    and cached.attrs.get("price_basis_adjustment") == "forward"
                    and meta["fingerprint"] == _fingerprint(cached)
                )
                if valid:
                    if not canonical:
                        # 在关闭状态下，时间回溯功能仍然会移动其左边缘；而标准的分钟窗口则会根据实际最后一个完成的蜡烛线来定位。
                        start = end - get_lookback_timedelta(frequency, market="us")
                        if start.timestamp() < meta["requested_start"]:
                            valid = False
                        else:
                            cached = cached.loc[cached.date >= start].reset_index(drop=True)
                    if valid and not cached.empty:
                        LogUtil.info(f"[history_source] {code} {frequency} cache=disk "
                                     f"rows={len(cached)} age={age:.0f}s "
                                     f"elapsed={(time.perf_counter() - started) * 1000:.0f}ms")
                        return _chart_frame(cached, float(meta["validated_at"]) + _MAX_AGE)
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        frame = loader()
        if (frame is None or frame.empty or frame.attrs.get("fetch_incomplete")
                or frame.attrs.get("price_basis_provider") != "longbridge"
                or frame.attrs.get("price_basis_adjustment") != "forward"):
            return frame
        snapshot = _chart_frame(frame)
        try:
            snapshot.attrs[_META] = {
                "session": session, "revision": revision, "code": code,
                "frequency": frequency, "canonical": canonical,
                "validated_at": observed.timestamp(),
                "requested_start": (end - get_lookback_timedelta(frequency, market="us")).timestamp(),
                "fingerprint": _fingerprint(snapshot),
            }
            storage.save_klines_parquet(_NAMESPACE, *key, snapshot)
        except (TypeError, ValueError, OSError) as exc:
            LogUtil.warning(f"[history_source] cache write skipped {code} {frequency}: {type(exc).__name__}")
        return _chart_frame(frame, observed.timestamp() + _MAX_AGE)
