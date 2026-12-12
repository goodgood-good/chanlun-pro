# -*- coding: utf-8 -*-
"""K 线反构建 + 合并 + 缠论全量重算 服务。

设计目标:
  把 chart_data_cache 当作 L2(缠论结果层)使用,L1(原始 K 线集合)由
  chart_data 中的 t/o/h/l/c/v 字段反构建。每次范围请求(向左滚动)时:
    1. extract_klines_df_from_chart_data:从 L2 反构建出当前已缓存的 L1 K 线
    2. merge_klines_df:把新拉取的窄范围 K 线合并进去(按 date 去重 + 排序)
    3. recompute_chart_data_from_klines:用合并后的完整 K 线集走 cl.CL.process_klines
       全量重算,生成新的 chart_data dict
  调用方(tv_history)拿到新 chart_data 后,**整体替换** chart_data_cache。

状态:extract/merge 为纯函数;另有进程级持久 CL 实例池(_cl_pool, LRU)承载增量
重算状态——recompute_chart_data_from_klines 传 cache_key 时复用持久 CL, 让盘中
末根刷新/新增根只算增量而非每次全量重建。复用判定见该函数与 _cl_pool 注释。
"""
import hashlib
import json
import threading
import time
from collections import OrderedDict
from copy import deepcopy
from typing import Optional

import numpy as np
import pandas as pd

from chanlun.exchange.kline_completion import bar_epoch_seconds, frame_time_metadata, frequency_to_minutes
from chanlun.exchange.price_basis import (
    PriceBasisMismatchError,
    copy_price_basis_metadata,
    merge_price_basis_metadata,
)
from chanlun.cl_utils.price_metadata import (
    strict_snapshot_price_metadata,
)
from chanlun.tools.log_util import LogUtil
from .chart_bar_time import align_value_columns_to_t, chart_bar_time_fields

# 限制并发"全量重算"数量：缠论重算 CPU 密集，多窗口同时全量重算争 CPU/GIL。曾试 1=
# 完全串行, 但日志证明适得其反——一个慢 full(拉取期 52s)会把后续重算堵在队列上
# (实测 wait=39969ms)。回 2: 配合 1m lookback 降到 20 天(full 根数减 2/3、单次更快),
# 2 并发不再互拖。真正治本是减 CPU 负载(lookback/SSE 降频)而非调这个值。
_RECOMPUTE_MAX_CONCURRENCY = 2
_recompute_sem = threading.Semaphore(_RECOMPUTE_MAX_CONCURRENCY)


def extract_klines_df_from_chart_data(chart_data: dict) -> pd.DataFrame:
    """从 chart_data 中的 t/o/h/l/c/v 列反构建 K 线 DataFrame。

    chart_data["t"] 是 unix 秒时间戳(int 列表),与 cl_data_to_tv_chart 输出对齐。
    返回的 DataFrame 列与 ex.klines() 一致:date / open / high / low / close / volume。
    若任一关键列缺失或长度不一致,返回空 DataFrame(调用方据此回退到全量拉取)。

    ``date`` 列必须带 UTC tz——ex.klines() 返回的 ``new_klines["date"]`` 是 tz-aware
    (alpaca 直接 UTC,cq 转 Asia/Shanghai),后续 ``merge_klines_df`` 的 sort_values
    会比较两边;一边 naive 一边 aware 会抛 ``TypeError: Cannot compare tz-naive
    and tz-aware timestamps``。这里直接用 ``utc=True`` 让反构建结果带 UTC tz,
    pandas 跨 tz 比较时会内部对齐到 UTC,不影响排序/去重正确性。
    """
    if not isinstance(chart_data, dict):
        return pd.DataFrame()
    ts = chart_data.get("t") or []
    o = chart_data.get("o") or []
    h = chart_data.get("h") or []
    low_arr = chart_data.get("l") or []
    c = chart_data.get("c") or []
    v = chart_data.get("v") or []
    n = len(ts)
    if n == 0:
        return pd.DataFrame()
    if not (len(o) == len(h) == len(low_arr) == len(c) == len(v) == n):
        # 列长度不一致说明 chart_data 内部不一致（上游 bug 或磁盘半态读取），
        # 静默返回空 DF 让调用方回退到全量，日志留痕便于排查。
        LogUtil.warning(
            f"[kline_recompute] chart_data 列长度不一致, 回退到全量拉取: "
            f"t={n} o={len(o)} h={len(h)} l={len(low_arr)} c={len(c)} v={len(v)}"
        )
        return pd.DataFrame()
    frame = pd.DataFrame({
        "date": pd.to_datetime(ts, unit="s", utc=True),
        "open": o,
        "high": h,
        "low": low_arr,
        "close": c,
        "volume": v,
    })
    try:
        frame.attrs.update(chart_bar_time_fields(chart_data))
    except ValueError as exc:
        raise PriceBasisMismatchError("invalid cached bar time label") from exc
    strict_structure = chart_data.get("strict_structure")
    strict_basis = strict_structure if (
        chart_data.get("strict_structure_mode") == "replace"
        and isinstance(strict_structure, dict)
    ) else None
    timing = strict_basis if strict_basis is not None else chart_data.get("_source_time_metadata", {})
    if not isinstance(timing, dict):
        raise PriceBasisMismatchError("invalid cached source time metadata")
    for field in ("source_time_contract", "source_auxiliary_events"):
        if field in timing:
            frame.attrs[field] = deepcopy(timing[field])
    if (chart_data.get("strict_structure_error") or {}).get("code") == "listing_metadata_conflict":
        frame.attrs["qmt_listing_history_conflict"] = True
    # 即使结构暂不可用，仍按行情自身的价格基准显示 K 线。
    basis = chart_data.get("price_basis", strict_basis)
    if basis is not None:
        if not isinstance(basis, dict):
            raise PriceBasisMismatchError("invalid cached chart price basis")
        source = pd.DataFrame()
        source.attrs.update(basis)
        copy_price_basis_metadata(source, frame)
        try:
            recovered = strict_snapshot_price_metadata(frame)
            for name in ("price_basis_provider", "price_basis_adjustment"):
                if name in frame.attrs:
                    value = frame.attrs[name]
                    if not isinstance(value, str) or not value or value != value.strip():
                        raise ValueError(f"invalid {name}")
            if "price_basis" in chart_data and strict_basis is not None:
                source.attrs.clear()
                source.attrs.update(strict_basis)
                if recovered != strict_snapshot_price_metadata(source):
                    raise ValueError("display and structure price basis differ")
        except ValueError as exc:
            raise PriceBasisMismatchError(
                f"invalid cached chart price basis: {exc}"
            ) from exc
    return frame


def _ensure_tz_aware(df: pd.DataFrame) -> pd.DataFrame:
    """把 ``date`` 列统一规范成 ``datetime64[ns, UTC]``。

    pandas 不允许 naive 和 aware 的 Timestamp 互相比较 / sort,所以两个数据源
    的 ``date`` 列必须 tz 一致才能 concat → drop_duplicates → sort_values。

    更进一步:``pd.concat`` 两个 *不同 tz* 的 ``datetime64`` 列会降级到 ``object``
    dtype(每行变成带各自 tzinfo 的 Python datetime)。下游 ``KlineDataProcessor.
    _preprocess`` 用 ``is_datetime64_any_dtype`` 判断后会走 ``pd.to_datetime``
    fallback,而该调用没传 ``utc=True``,遇到混合 tz 会抛
    ValueError: 时区 aware 的 datetime.datetime 无法转换为 datetime64
    unless utc=True``(2026-05-15 在用户 ``EXCHANGE_US='cq'`` 路由 QQQ.US 到长桥
    分支时复现:cached 是 UTC、new 是 Asia/Shanghai)。

    因此这里同时处理两种情形:
      - naive → ``tz_localize("UTC")`` 贴 UTC 标签(``extract_klines_df_from_chart_data``
        与 ``ex.klines()`` 的 epoch 语义一致,无时区偏移)。
      - 非 UTC 的 tz-aware → ``tz_convert("UTC")`` 转换到 UTC(不改变 epoch,
        只是统一时区标签,保证 ``concat`` 后 dtype 仍是 ``datetime64[ns, UTC]``)。
    """
    if df is None or len(df) == 0 or "date" not in df.columns:
        return df
    tz = getattr(df["date"].dt, "tz", None)
    if tz is None:
        df = df.copy()
        df["date"] = df["date"].dt.tz_localize("UTC")
        return df
    if str(tz) != "UTC":
        df = df.copy()
        df["date"] = df["date"].dt.tz_convert("UTC")
    return df


def merge_klines_df(cached: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    """合并两段 K 线 DataFrame,按 date 去重 + 升序排序。

    重叠优先级:new > cached。
      - new 是刚从交易所(ex.klines)拉取的数据,反映该 bar 的最新/最完整状态;
      - cached 那根往往是"分钟刚开始时被算进缓存的进行中 bar"——此刻只有第一笔
        成交,o=h=l=c=开盘价、量极小。若让 cached 赢,这根 bar 会被永久冻结在
        开盘瞬间快照,web 上每根 K 线 OHLC 全塌缩、量只剩第一笔。
      - 对已收盘的 bar,new 与 cached 等值,new 覆盖是幂等的;对进行中的 bar,
        new 覆盖正是实时刷新所需。下游 recompute 本就全量 process_klines,
        不存在"避免末根更新路径"的收益。
    入参为空时直接返回另一边的副本(始终按 date 升序)。
    """
    if cached is None or len(cached) == 0:
        if new is None or len(new) == 0:
            return pd.DataFrame()
        target = _ensure_tz_aware(new).sort_values("date").reset_index(drop=True)
        return copy_price_basis_metadata(new, target)
    if new is None or len(new) == 0:
        target = _ensure_tz_aware(cached).sort_values("date").reset_index(drop=True)
        return copy_price_basis_metadata(cached, target)

    # 两边 tz 状态对齐(各自 naive 则补 UTC 标签),否则 sort_values 会抛
    # 即“无法比较无时区与带时区的时间戳”。
    cached = _ensure_tz_aware(cached)
    new = _ensure_tz_aware(new)
    old_label = cached.attrs.get("bar_time_label")
    new_label = new.attrs.get("bar_time_label")
    if old_label != new_label:
        raise PriceBasisMismatchError("chart bar time label changed or is unknown")
    if cached.attrs.get("source_time_contract") != new.attrs.get("source_time_contract"):
        raise PriceBasisMismatchError("chart source time contract changed or is unknown")

    # 此版本确认了源价格时代的真实性。任何与该时代不符的元数据仍然无效，即使复制了此版本也无法改变这一点。
    for name in (
        "structure_price_quantum", "price_basis_provider", "price_basis_adjustment",
    ):
        old_value, new_value = cached.attrs.get(name), new.attrs.get(name)
        if old_value is not None and new_value is not None and old_value != new_value:
            if name == "structure_price_quantum":
                try:
                    if (strict_snapshot_price_metadata(cached).structure_price_quantum
                            == strict_snapshot_price_metadata(new).structure_price_quantum):
                        continue
                except ValueError:
                    pass
            raise PriceBasisMismatchError(f"price basis metadata changed: {name}")

    # new 后到,使其在 drop_duplicates(keep='last') 下覆盖 cached 的同 date 行
    combined = pd.concat([cached, new], ignore_index=True)
    combined = combined.drop_duplicates(subset=["date"], keep="last")
    combined = combined.sort_values("date").reset_index(drop=True)
    merged = merge_price_basis_metadata(cached, new, combined)
    merged.attrs.update(chart_bar_time_fields(new.attrs))
    metadata = frame_time_metadata(new)
    if cached.attrs.get("source_auxiliary_events"):
        # 新行覆盖同一时刻的旧行，辅助事件也应随对应行一起被替换或撤销。
        replaced = set(bar_epoch_seconds(new["date"]))
        events = [event for event in frame_time_metadata(cached)["source_auxiliary_events"]
                  if event["time"] not in replaced]
        events.extend(metadata.get("source_auxiliary_events", ()))
        metadata["source_auxiliary_events"] = sorted(events, key=lambda event: event["time"])
    merged.attrs.update(metadata)
    if cached.attrs.get("qmt_listing_history_conflict") or new.attrs.get("qmt_listing_history_conflict"):
        merged.attrs["qmt_listing_history_conflict"] = True
    return merged


# ── 持久 CL 实例池(增量重算) ──────────────────────────────────────────
# CL.process_klines 自带增量(对比 K 线数量+末根状态、各持久 calculator identity-LCP),
# 但每次"新建空 CL"会丢弃增量状态、退化成全量重算。按 cache_key 复用持久 CL, 让
# SSE/轮询的末尾刷新只算增量(盘中全量重算 ~1.8s → 末根增量 ~ms, 多标的不再抢爆 CPU)。
# 复用条件保守: config 一致 + 首根 date 不变 + 根数不减(= 末尾追加/末根更新, 前缀稳定);
# 向左滚动(首根变早)/config 变/symbol 切换 → 新建全量, 不踩"前缀变"风险。
# 线程安全: 同 cache_key 由调用方 chart_calc_locks 串行; _cl_pool_lock 仅护池字典本身。
_CL_POOL_MAX = 64
_cl_pool: "OrderedDict[str, dict]" = OrderedDict()
_cl_pool_lock = threading.Lock()




def reset_cl_pool() -> None:
    """清空 CL 池(测试隔离 / 手动失效)。"""
    with _cl_pool_lock:
        _cl_pool.clear()


def _klines_prefix_fp(klines, upto: int) -> str:
    """认证前 ``upto`` 根完整 OHLCV 与时间事实，检测历史回填/订正。

    持久 CL 增量摄入假设"历史(末根之前)K 线永不变",一旦数据源订正中间某根,增量会
    丢弃该变更 → 增量 != 全量(审计 H1,已由 test_..._mid_bar_revision 实证)。复用前用
    本指纹比对"不可变前缀",变了就放弃复用、重建全量;只追加新根 / 末根更新则前缀不变、
    指纹一致, 照常增量(不伤性能)。upto<=0 表示无历史前缀需校验, 返回固定值。
    时间或成交量也是已认证行情事实：即使 OHLC 未变，它们发生修订也必须重建，
    否则增量状态与全量图表可能携带不同的时序或成交量。取指纹失败返回空串，触发
    保守重建。
    """
    if upto <= 0:
        return "0"
    try:
        required = ("date", "open", "high", "low", "close", "volume")
        if upto > len(klines) or any(column not in klines for column in required):
            return ""
        prefix = klines if upto == len(klines) else klines.iloc[:upto]
        raw = prefix["date"]
        dates = pd.DatetimeIndex(raw) if pd.api.types.is_datetime64_any_dtype(raw) else pd.to_datetime(
            raw, errors="coerce", utc=True,
        ).array
        values = prefix[list(required[1:])].to_numpy(dtype="float64")
        if dates.isna().any() or not np.isfinite(values).all():
            return ""
        digest = hashlib.md5()
        digest.update(dates.as_unit("ns").asi8.tobytes())
        digest.update(values.tobytes())
        return digest.hexdigest()
    except Exception:
        return ""


def _source_identity(attrs):
    """即便价格和成交量未变，来源、时间口径或集合竞价标记变化也须重建。"""
    keys = (
        "price_basis_revision", "structure_price_quantum", "price_basis_provider",
        "price_basis_adjustment", "bar_time_label", "qmt_listing_date",
        "qmt_listing_history_conflict", "source_time_contract", "source_auxiliary_events",
    )
    return json.dumps({key: attrs[key] for key in keys if key in attrs}, sort_keys=True, default=str)


def recompute_chart_data_from_klines(
    market: str,
    code: str,
    frequency: str,
    cl_config: dict,
    klines: pd.DataFrame,
    cache_key: Optional[str] = None,
) -> Optional[dict]:
    """通过单个严格递增的CL重新计算图表数据。"""

    if klines is None or len(klines) == 0:
        return None
    if "date" not in klines.columns:
        raise ValueError("chart K lines require a date column")
    if not pd.api.types.is_datetime64_any_dtype(klines["date"]):
        klines = klines.copy()
        klines["date"] = pd.to_datetime(klines["date"], utc=True)

    from chanlun.cl_utils.strict_chart_runtime import StrictChartRuntimeResult
    from . import chart_compute as _chart_compute

    display_frequency = frequency
    display_klines = _chart_compute._completed_chart_bars(klines, market, code, frequency)
    if display_klines is None:
        return None
    source_attrs = display_klines.attrs
    completed_input = frequency_to_minutes(display_frequency) is not None

    runtime_key = (market, code, display_frequency, _source_identity(source_attrs))
    first_date = int(display_klines.iloc[0]["date"].timestamp())
    n = len(display_klines)
    fingerprint_started = time.perf_counter()
    full_fp = _klines_prefix_fp(display_klines, n)
    cd = None
    reused = False
    unchanged = False
    if cache_key is not None:
        with _cl_pool_lock:
            entry = _cl_pool.get(cache_key)
        # 调用者持有每张图表的锁。对大量历史数据进行哈希处理时，不得持有池字典锁，并应避免延迟其他符号。
        if (
            entry is not None
            and entry["config_key"] == runtime_key
            and entry["first_date"] == first_date
            and n >= entry["n"]
        ):
            unchanged = bool(n == entry["n"] and full_fp and full_fp == entry.get("full_fp"))
            # 所有被保留的当日K线都已经关闭。对于旧的K线进行修正时，必须重新构建其相关的确认记录，以形成完整的历史记录。
            stable_count = entry["n"] if completed_input else entry["n"] - 1
            stable_fp = entry.get("full_fp" if completed_input else "prefix_fp")
            if unchanged or (stable_count < n and stable_fp and _klines_prefix_fp(display_klines, stable_count) == stable_fp):
                cd = entry["cl"]
                reused = True
                with _cl_pool_lock:
                    if _cl_pool.get(cache_key) is entry:
                        _cl_pool.move_to_end(cache_key)
    fingerprint_ms = (time.perf_counter() - fingerprint_started) * 1000
    serialization_key = json.dumps({
        "config": cl_config,
        "price_basis": copy_price_basis_metadata(display_klines, pd.DataFrame()).attrs,
        "bar_time": chart_bar_time_fields(display_klines.attrs),
    }, sort_keys=True, default=str)
    if unchanged and reused and entry.get("serialization_key") == serialization_key:
        from .chart_cache import _get_chart_cache_entry_ram_only
        published = _get_chart_cache_entry_ram_only(cache_key)
        if (published is not None and entry.get("payload_token")
                and published["data"].get("_chart_payload_token") == entry["payload_token"]):
            LogUtil.info(f"[recompute] {market}:{code} {frequency} klines={n} "
                         f"same payload=reused fingerprint={fingerprint_ms:.0f}ms")
            return _chart_compute._with_history_source_deadline(published["data"], source_attrs)

    wait_started = time.time()
    with _recompute_sem:
        calc_started = time.time()
        if cd is None:
            strict_runtime = _chart_compute.build_strict_chart_cd(
                market=market,
                code=code,
                frequency=display_frequency,
                frame=display_klines,
                last_bar_closed=completed_input,
            )
            cd = strict_runtime.cd
        elif unchanged:
            # 重新处理未更改的K线将清除原生中枢记忆并重复结构分析 during an idle refresh.
            strict_runtime = StrictChartRuntimeResult.success(cd)
        else:
            # 不可变前缀已在上方通过精确时间戳/OHLCV指纹认证。使用核心的认证快速路径，使得每个完成分钟后的更高时间周期MACD计算器无需再次比较上万条历史数据。
            # 该路径保持K线、包含、笔、线段及严格结构语义与``process_klines``一致。
            validated_incremental = getattr(
                cd,
                "process_validated_incremental_klines",
                None,
            )
            if callable(validated_incremental):
                validated_incremental(display_klines, last_bar_closed=completed_input)
            else:
                cd.process_klines(display_klines, last_bar_closed=completed_input)
            strict_runtime = StrictChartRuntimeResult.success(cd)

        process_done = time.time()
        result = _chart_compute.serialize_chart_data_with_strict_runtime(
            market=market,
            code=code,
            display_frequency=display_frequency,
            display_klines=display_klines,
            chart_config=cl_config,
            strict_runtime=strict_runtime,
        )
    done_at = time.time()
    payload_token = None
    if isinstance(result, dict) and full_fp:
        payload_token = hashlib.sha256(json.dumps(
            (runtime_key, full_fp, serialization_key), separators=(",", ":"),
        ).encode()).hexdigest()
        result["_chart_payload_token"] = payload_token

    if cache_key is not None and cd is not None:
        # 日内输入只保留已收盘的 K 线，整帧指纹就是下次追加时的历史前缀。
        prefix_fp = full_fp if completed_input else (
            entry["prefix_fp"] if unchanged else _klines_prefix_fp(display_klines, n - 1)
        )
        with _cl_pool_lock:
            _cl_pool[cache_key] = {
                "cl": cd,
                "config_key": runtime_key,
                "first_date": first_date,
                "n": n,
                "prefix_fp": prefix_fp,
                "full_fp": full_fp,
                "serialization_key": serialization_key,
                "payload_token": payload_token,
            }
            _cl_pool.move_to_end(cache_key)
            while len(_cl_pool) > _CL_POOL_MAX:
                _cl_pool.popitem(last=False)

    LogUtil.info(
        f"[recompute] {market}:{code} {display_frequency} klines={n} "
        f"{'same' if unchanged else 'inc' if reused else 'full'} "
        f"wait={(calc_started - wait_started) * 1000:.0f}ms "
        f"calc={(done_at - calc_started) * 1000:.0f}ms "
        f"fingerprint={fingerprint_ms:.0f}ms "
        f"process={(process_done - calc_started) * 1000:.0f}ms "
        f"serialize={(done_at - process_done) * 1000:.0f}ms"
    )
    return result


def prepend_klines_and_replace_cache(
    market: str,
    code: str,
    frequency: str,
    cl_config: dict,
    new_klines: pd.DataFrame,
    cache_key: str,
) -> Optional[dict]:
    """范围请求(向左滚动)主入口。

    流程:
      1. 从 chart_data_cache 取既有 entry,反构建已缓存 K 线 DataFrame
      2. 与 new_klines 合并(cached 优先 + 去重 + 升序)
      3. 用合并后的"完整连续 K 线集"重新构造空 CL,跑 process_klines,产出新 chart_data
      4. **整体替换** chart_data_cache(is_full_snapshot=True)

    调用方(tv_history)在 chart_calc_locks.get(cache_key) 持锁期间调用本函数,
    保证"反构建 → 合并 → 重算 → 写回"原子性,前端不会读到中间态。

    返回新 chart_data;若 new_klines 为空且无缓存,返回 None。
    """
    # 局部 import 避免和 chart_compute 形成 import 链
    from . import chart_cache as _chart_cache

    try:
        cached_df = pd.DataFrame()
        cached_entry = _chart_cache._get_chart_cache_entry(cache_key)
        if cached_entry is not None:
            _cached_data = cached_entry.get("data") or {}
            cached_df = extract_klines_df_from_chart_data(_cached_data)
            # 不可用简单的刷新来替代一个完整的、被损坏的缓存。
            if _cached_data.get("t") and len(cached_df) == 0:
                LogUtil.warning(
                    f"[prepend] cached entry 反构建失败(疑列长不一致半坏), 拒绝窄数据覆盖 {cache_key}"
                )
                return None
        merged = merge_klines_df(cached_df, new_klines)
        # A range/tail merge 仍保留旧源前缀。它无法更新该前缀的全历史验证截止时间。
        deadline_field = "_history_source_valid_until"
        deadlines = [value for value in (
            (cached_entry.get("data") or {}).get(deadline_field) if cached_entry else None,
            getattr(new_klines, "attrs", {}).get(deadline_field),
        ) if isinstance(value, (int, float))]
        if deadlines and merged is not None:
            merged.attrs[deadline_field] = min(deadlines)
    except PriceBasisMismatchError as exc:
        LogUtil.warning(
            f"[prepend] price basis mismatch; invalidate cache "
            f"market={market} code={code} frequency={frequency} "
            f"cache_key={cache_key} error={type(exc).__name__}: {exc}"
        )
        _chart_cache._delete_chart_cache_entry(cache_key)
        with _cl_pool_lock:
            _cl_pool.pop(cache_key, None)
        return None
    if merged is None or len(merged) == 0:
        return None

    # H2 纵深防御闸门:merge_klines_df 是并集,正常追加/末根更新 len(merged) >= len(cached) 恒成立。
    # 若 merged 反而比 cached 缩水,只可能来自带洞数据覆盖(cq 漏网 / 未来其它源回归) → 拒绝替换,
    # 保留旧完整缓存,绝不让好缓存被带洞结果覆盖(主修已由 C1 源级完整性闸门覆盖,此为纵深防御)。
    if len(cached_df) > 0 and len(merged) < len(cached_df):
        LogUtil.warning(
            f"[prepend] 合并后根数缩水 {len(cached_df)}->{len(merged)}, 拒绝覆盖 {cache_key}"
        )
        return cached_entry.get("data") if cached_entry is not None else None

    # 成交量也是结构输入摘要的一部分。指纹缺失或任一根修订时必须重新发布完整快照。
    if (cached_entry is not None and len(cached_df) == len(merged)
            and _source_identity(cached_df.attrs) == _source_identity(merged.attrs)):
        cached_fp = _klines_prefix_fp(cached_df, len(cached_df))
        if cached_fp and cached_fp == _klines_prefix_fp(merged, len(merged)):
            from .chart_compute import _with_history_source_deadline
            data = _with_history_source_deadline(cached_entry["data"], merged.attrs)
            if data is cached_entry["data"]:
                _chart_cache._mark_chart_cache_validated(cache_key, cached_entry)
            else:
                _chart_cache._set_chart_cache_entry(
                    cache_key, data, is_full_snapshot=cached_entry.get("is_full_snapshot", True),
                )
            return data

    new_chart_data = recompute_chart_data_from_klines(
        market, code, frequency, cl_config, merged,
        cache_key=cache_key,
    )
    if new_chart_data is None:
        return None

    # 写入前统一数值列长度，防止缓存和推送中的指标错位。
    align_value_columns_to_t(new_chart_data, code, frequency)

    _chart_cache._set_chart_cache_entry(cache_key, new_chart_data, is_full_snapshot=True)
    return new_chart_data
