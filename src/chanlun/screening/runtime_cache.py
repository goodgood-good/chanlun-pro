"""管理一次选股中的实时续算、按需补全图表以及独立冷启动复核。"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from chanlun.screening.cache import input_fingerprint


# 限制每个进程常驻的行情数量，淘汰后的结果仍可从已验证的磁盘缓存读取。
MAX_ENTRIES = 12
MAX_SOURCE_BARS = 40_000
_entries = OrderedDict()
_registry_lock = threading.RLock()
_stripes = tuple(threading.RLock() for _ in range(32))
_pid = os.getpid()
_runtime_scope = ContextVar("screening_incremental_runtime", default=None)


@dataclass
class _Entry:
    cd: object
    fingerprint: str
    bars: int
    priority: bool = False


@contextmanager
def incremental_snapshot_scope(namespace, revision, *, enabled=True, priority=False):
    """限制实时续算的范围，并记录实际复用和追加的 K 线数。"""
    metrics = {"mode": "cold", "reused_bars": 0, "appended_bars": 0}
    scope = (str(Path(namespace).resolve()), revision, metrics, priority) if enabled and namespace is not None else None
    token = _runtime_scope.set(scope)
    try:
        yield metrics
    finally:
        _runtime_scope.reset(token)


@contextmanager
def runtime_for_snapshot(frame, code, frequency):
    """按标的和规则版本借出 CL。只有已验证的行情前缀才能续算，渲染失败的对象退出缓存。"""
    from chanlun.cl_utils.strict_chart_runtime import build_strict_chart_cd, StrictChartRuntimeResult

    market = frame.attrs.get("screening_market", "a")
    scope = _runtime_scope.get()
    if scope is None:
        yield build_strict_chart_cd(market=market, code=code, frequency=frequency,
                                   frame=frame, last_bar_closed=True)
        return
    namespace, revision, metrics, priority = scope
    global _pid
    with _registry_lock:
        if _pid != os.getpid():
            _entries.clear()
            _pid = os.getpid()
    identity = (namespace, market, code, frequency, revision)
    with _stripes[hash(identity) % len(_stripes)]:
        # 先从缓存取出待更新对象；同一标的由同一把锁串行更新。
        with _registry_lock:
            entry = _entries.pop(identity, None)
        fingerprint = input_fingerprint(frame, code, frequency)
        reusable = entry is not None and (
            (entry.bars == len(frame) and entry.fingerprint == fingerprint) or
            (entry.bars < len(frame) and
             input_fingerprint(frame.iloc[:entry.bars], code, frequency) == entry.fingerprint)
        )
        if reusable:
            if entry.bars < len(frame):
                entry.cd.process_validated_incremental_klines(frame, last_bar_closed=True)
                metrics.update(mode="append", reused_bars=entry.bars,
                               appended_bars=len(frame) - entry.bars)
            else:
                metrics.update(mode="unchanged", reused_bars=entry.bars)
            runtime = StrictChartRuntimeResult.success(entry.cd)
        else:
            runtime = build_strict_chart_cd(market=market, code=code, frequency=frequency,
                                           frame=frame, last_bar_closed=True)
        # 从渲染器中排除的异常情况不会留下任何可能被污染的状态。
        yield runtime
        if runtime.cd is not None and len(frame) <= MAX_SOURCE_BARS:
            with _registry_lock:
                _entries[identity] = _Entry(runtime.cd, fingerprint, len(frame), priority)
                while len(_entries) > MAX_ENTRIES or sum(item.bars for item in _entries.values()) > MAX_SOURCE_BARS:
                    # 优先淘汰非持仓标的；持仓同样遵守总容量限制。
                    victim = next((key for key, item in _entries.items() if not item.priority), next(iter(_entries)))
                    del _entries[victim]


PRESENTATION_PENDING = "_screening_chart_deferred"
_presentation_scope = ContextVar("screening_chart_plans", default=None)
_presentation_mode = ContextVar("screening_chart_mode", default=None)


@contextmanager
def presentation_scope():
    if _presentation_scope.get() is not None:
        yield
        return
    token = _presentation_scope.set({})
    try:
        yield
    finally:
        _presentation_scope.reset(token)


@contextmanager
def facts_only():
    token = _presentation_mode.set("replay")
    try:
        yield
    finally:
        _presentation_mode.reset(token)


@contextmanager
def defer_presentation(cache_root, revision, *, enabled, eager=False, priority=False):
    # 监听通常要发布证据，直接渲染；全市场筛选等出现候选后再补图。
    token = _presentation_mode.set(None if eager else (cache_root, revision, enabled, priority))
    try:
        yield
    finally:
        _presentation_mode.reset(token)


def presentation_mode():
    return _presentation_mode.get()


def register_presentation(snapshot):
    settings = _presentation_mode.get()
    if not isinstance(settings, tuple):
        return
    snapshot[PRESENTATION_PENDING] = True
    plans = _presentation_scope.get()
    if plans is not None:
        plans[id(snapshot)] = (snapshot, settings)


def materialize(snapshot, frame, code, frequency):
    if snapshot.get(PRESENTATION_PENDING) is not True:
        return snapshot
    from chanlun.cl_utils.tv_chart import cl_data_to_tv_chart

    plans = _presentation_scope.get()
    saved = plans.get(id(snapshot)) if plans is not None else None
    root, revision, enabled, priority = (
        saved[1] if saved is not None and saved[0] is snapshot else (None, None, False, False)
    )
    # 缓存重新获取自己的锁并在借出运行时前验证完整的输入。被驱逐/更改的运行时安全地重建。
    with (
        incremental_snapshot_scope(root, revision, enabled=enabled, priority=priority),
        runtime_for_snapshot(frame, code, frequency) as runtime,
    ):
        if runtime.cd is None:
            raise ValueError("Frozen evidence runtime is unavailable")
        chart = cl_data_to_tv_chart(
            frame,
            {"chart_show_bi": "1", "chart_show_xd": "1", "chart_show_fx": "1"},
            market=frame.attrs.get("screening_market", "a"),
            code=code,
            frequency=frequency,
            strict_runtime=runtime,
        )
    if chart.get("strict_structure_mode") != "replace":
        raise ValueError("Frozen evidence presentation is unavailable")
    rebuilt = chart["strict_structure"]
    # 比较完整的 JSON 表示，兼容元组写入磁盘后按列表读回。
    stored = {key: snapshot.get(key) for key in rebuilt}
    if json.dumps(stored, sort_keys=True, allow_nan=False) != json.dumps(
        rebuilt, sort_keys=True, allow_nan=False
    ):
        raise ValueError("Structure changed while materializing frozen evidence")
    presentation = {
        key: value
        for key, value in chart.items()
        if key in ("fxs", "bis", "xds") or key.startswith(("macd_", "higher_macd_"))
    }
    # 沿用原字段位置写入图表，使立即渲染与延迟渲染得到相同的证据。
    ordered = {
        ("chart" if key == PRESENTATION_PENDING else key): (
            presentation if key == PRESENTATION_PENDING else value
        )
        for key, value in snapshot.items()
    }
    snapshot.clear()
    snapshot.update(ordered)
    if plans is not None:
        plans.pop(id(snapshot), None)
    return snapshot


_MAX_REPLAYS = 8
_MAX_REPLAY_BARS = 80000
_replay_scope = ContextVar("screening_independent_replays", default=None)


@contextmanager
def replay_scope():
    if _replay_scope.get() is not None:
        yield
        return
    token = _replay_scope.set(OrderedDict())
    try:
        yield
    finally:
        _replay_scope.reset(token)


def replay_snapshot(builder, frame, code, frequency, *, include_consolidation=False):
    cache = _replay_scope.get()

    def build():
        # 回放即使嵌套在实时续算中，也从冻结行情重新创建 CL。
        with facts_only(), incremental_snapshot_scope(None, None, enabled=False):
            if include_consolidation:
                return builder(frame, code, frequency, include_consolidation=True)
            return builder(frame, code, frequency)

    if cache is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return build()
    try:
        raw = json.dumps(
            {
                "code": code,
                "frequency": frequency,
                "attrs": frame.attrs,
                "columns": list(frame.columns),
                "dtypes": [str(t) for t in frame.dtypes],
            },
            sort_keys=True,
            allow_nan=False,
        ).encode()
        digest = hashlib.sha256(raw)
        digest.update(pd.util.hash_pandas_object(frame, index=True).values.tobytes())
        key = builder, digest.digest(), include_consolidation
    except (TypeError, ValueError, OverflowError):
        return build()
    if key in cache:
        cache.move_to_end(key)
        return deepcopy(cache[key][1])
    value = build()
    if len(frame) <= _MAX_REPLAY_BARS:
        cache[key] = (len(frame), deepcopy(value))
        while (
            len(cache) > _MAX_REPLAYS
            or sum(item[0] for item in cache.values()) > _MAX_REPLAY_BARS
        ):
            cache.popitem(last=False)
    return value
