"""图表数据缓存层（service，cache 全链路）。

L1 Phase 2 + Tier 4 P1 重构：把 tv.py 里 chart cache 相关的状态 + 函数集中迁出，
形成完整的 cache 层（读 + 写 + 异步落盘 + 负缓存），让 tv.py 真正回归"路由层"。

状态：
- ``chart_data_cache``: RAM 热层（TTLCache）；与 fdb.get_chart_cache 的磁盘冷层
  组成两层缓存（RAM miss → disk → 回填 RAM）。
- ``cache_lock``: RLock；多线程读写 chart_data_cache 时的粗粒度互斥。
- ``_CACHE_REVALIDATION_INTERVAL``: 30s，缓存在此时间内被验证过则视为有效。
- ``_chart_cache_disk_executor``: 异步落盘线程池（4 worker）。
- ``_negative_cache``: 空数据 cache_key 短期负缓存（5 min TTL），防新上市标的反复拉空。

工具函数（纯）：
- ``_stable_hash`` / ``_build_cache_key``: 跨进程稳定的 cache_key 构造
- ``_build_chart_cache_entry`` / ``_normalize_cache_entry``: entry 字段规范化
- ``_cache_entry_recently_validated``: 验证时间戳判断

业务函数：
- ``_get_chart_cache_entry``: 两层读取（RAM → disk → warm RAM）
- ``_set_chart_cache_entry``: 两层写入（RAM 立即可见 + 异步落盘）
- ``_mark_chart_cache_validated``: 更新 entry.validated_at
- ``_persist_chart_cache_async``: 限额内冻结快照，同键仅保留最新待写版本
- ``_is_negatively_cached`` / ``_mark_negative_cache``: 空数据负缓存
"""
import hashlib
import json
import math
import os
import random
import threading
import time
import weakref
from concurrent.futures import Future
from threading import RLock
from typing import Optional

import msgspec
from cachetools import TLRUCache, TTLCache

from chanlun.file_db_mixins.chart_data import ChartCacheSnapshot
from chanlun.persistence.file_db import fdb
from chanlun.tools.daemon_executor import DaemonExecutor
from chanlun.tools.cache_identity import source_fingerprint
from chanlun.core.centers import chart_core_contract_valid
from chanlun.tools.log_util import LogUtil
from .chart_producer_identity import chart_producer_revision

# ---------------- 状态 ----------------

# 图表数据计算结果缓存（RAM 热层）。
# RAM 仅做热点加速，持久化由 fdb.set/get_chart_cache 兜底（RAM 淘汰后磁盘仍可命中）。
#
# 单条 1m 图表的 JSON 往往超过 1MB，而 Python 容器实际占用更高。只按 512 个
# key 限制会让热层轻易膨胀到数 GB，因此这里同时用“估算字节权重”和“最小条目
# 权重”约束总内存与最大条目数。淘汰只影响 RAM，磁盘冷层仍可恢复。


def _positive_env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


_CHART_CACHE_MAX_BYTES = max(
    16 * 1024 * 1024,
    # 保留最近浏览过的“目标”信息，以及那些在字节权重限制内的内容。
    _positive_env_int("CHANLUN_CHART_CACHE_MAX_BYTES", 768 * 1024 * 1024),
)
_CHART_CACHE_MAX_ENTRIES = _positive_env_int(
    "CHANLUN_CHART_CACHE_MAX_ENTRIES",
    1024,
)
_CHART_CACHE_MEMORY_FACTOR = _positive_env_int(
    "CHANLUN_CHART_CACHE_MEMORY_FACTOR",
    3,
)
_CHART_CACHE_MIN_ENTRY_WEIGHT = max(
    1,
    _CHART_CACHE_MAX_BYTES // _CHART_CACHE_MAX_ENTRIES,
)
_CHART_CACHE_RAM_TTL_SECONDS = _positive_env_int(
    "CHANLUN_CHART_CACHE_RAM_TTL_SECONDS",
    12 * 60 * 60,
)
_RESIDENT_WEIGHT_FIELD = "resident_weight"


def _chart_cache_entry_weight(value: object) -> int:
    """根据 UTF-8 JSON 数据估算驻留权重，保守缩放。"""

    if isinstance(value, dict):
        persisted = value.get(_RESIDENT_WEIGHT_FIELD)
        if isinstance(persisted, int) and not isinstance(persisted, bool) and persisted > 0:
            return persisted
    try:
        serialized_bytes = len(msgspec.json.encode(value, enc_hook=str))
    except (TypeError, ValueError, OverflowError, RecursionError):
        serialized_bytes = len(repr(value).encode("utf-8", errors="replace"))
    return max(
        _CHART_CACHE_MIN_ENTRY_WEIGHT,
        serialized_bytes * _CHART_CACHE_MEMORY_FACTOR,
    )


class _WeightedTTLCache(TTLCache):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.capacity_evictions = 0

    def popitem(self):
        item = super().popitem()
        self.capacity_evictions += 1
        return item


chart_data_cache: TTLCache = _WeightedTTLCache(
    maxsize=_CHART_CACHE_MAX_BYTES,
    # 新鲜度的维护是由``validated_at``独立执行的；字节预算限制了内存的使用，而最近浏览过的图表则会在整个会话期间保持驻留状态。
    ttl=_CHART_CACHE_RAM_TTL_SECONDS,
    getsizeof=_chart_cache_entry_weight,
)

cache_lock: RLock = RLock()


class _ChartCacheOperation:
    """短时共享所有权，用于同一键上重叠操作。"""

    def __init__(self):
        self.generation = 0
        self.committed_generation = 0
        self.invalidating = False
        self.disk_invalidated = False
        self.io_lock = threading.Lock()


_chart_cache_operations = weakref.WeakValueDictionary()
# 保留拒绝状态仅当文件系统无法持久化其标记。
# 验证替换后释放它；普通操作仍使用弱引用。
_failed_chart_cache_invalidations = {}


def _chart_cache_operation(cache_key):
    """在cache_lock下调用；活跃的读者/写者保留返回的状态。"""
    state = _chart_cache_operations.get(cache_key)
    if state is None:
        state = _ChartCacheOperation()
        _chart_cache_operations[cache_key] = state
    return state


def chart_cache_metrics() -> dict[str, int]:
    """返回 RAM 缓存的有上限容量指标，不暴露数据载荷。"""

    with cache_lock:
        entry_count = len(chart_data_cache)
        return {
            "entries": entry_count,
            "estimated_bytes": int(chart_data_cache.currsize),
            "max_bytes": int(chart_data_cache.maxsize),
            "max_entries": _CHART_CACHE_MAX_ENTRIES,
            "capacity_evictions": int(
                getattr(chart_data_cache, "capacity_evictions", 0)
            ),
        }


def _put_chart_cache_ram(cache_key: str, entry: dict) -> None:
    """调用方已在锁外算好 resident_weight，超预算的条目只保存到磁盘。"""
    try:
        chart_data_cache[cache_key] = entry
    except ValueError:
        LogUtil.warning(f"[chart_cache] RAM entry exceeds byte budget, skip key={cache_key}")


# 每份缓存记录最近的核验时刻，供非交易时段的重复查询使用。
_CACHE_REVALIDATION_INTERVAL = 30  # 秒，缓存在此时间内被验证过则视为有效

# firstDataRequest=true 路径下 is_full_snapshot 快照的过期阈值 (远大于 polling 30s,
# 远小于"停机数天"; 重启后磁盘冷层旧 entry 能识别为过期, 强制 cache miss 拉新数据)。
_SNAPSHOT_STALE_AFTER = 3600  # 秒


def _cfg_int(name: str, default: int) -> int:
    """从 chanlun.config 读 int 配置, 缺失/异常回退 default(不让坏 config 炸 import)。"""
    try:
        from chanlun import config
        return int(getattr(config, name, default))
    except Exception:
        return default


# 方向2: firstDataRequest 全量快照的过期阈值, 按交易时段区分。
# - 盘中 (market_now_trading=True): 数据每根 K 线在变, 用短阈值 → 尽快后台刷新到最新
#   (serve-stale 已先秒显, 刷新在后台; 短阈值只是让缓存更快追平实时)。
# - 收盘/非交易时段: 数据静止, 用长阈值 → 避免对不变数据反复重算 (省 QMT/CPU)。
# 两个阈值都只决定"是否派后台刷新", 任一情况都先返回旧快照秒显, 绝不阻塞用户 (方向1)。
_SNAPSHOT_STALE_AFTER_TRADING = _cfg_int("CHART_SNAPSHOT_STALE_AFTER_TRADING", 300)
_SNAPSHOT_STALE_AFTER_CLOSED = _cfg_int("CHART_SNAPSHOT_STALE_AFTER_CLOSED", 3600)

# serve-stale 过期上限：超过上限后同步重算。
# 根因(2026-06-29): 上面两个阈值只决定"是否 serve-stale", serve-stale 本身**无上限**——
# 非活跃周期的缓存(1m 隔午休/隔夜、30m 隔日)会停更几小时~几天, firstDataRequest 仍把那份
# 旧快照原样返回, 其"未完成笔"是几小时/几天前的(用户报"未完成笔滞后/该实仍虚")。
# serve-stale 只在"只差几根 bar"时有意义(秒显近似正确、悄悄自愈); 差到几小时/几天时
# 必须回退阻塞重算保证新鲜。窗口语义:
#   age < STALE_AFTER          → fresh    (直接返回, 不刷新)
#   STALE_AFTER ≤ age < MAX    → serve_stale (秒显旧 + 后台刷新)
#   age ≥ MAX (或 validated_at 未知) → too_stale (MISS → 阻塞重算, 必新鲜)
# 盘中 MAX 取 30min: 既保留"差几~30min"的 serve-stale 秒显, 又拦住隔午休/隔夜的重度过期;
# 收盘 MAX 取 1 天: 收盘数据静止、serve-stale 无滞后, 仅拦"隔多日缺整段交易日"的缓存。
_SNAPSHOT_SERVE_STALE_MAX_TRADING = _cfg_int("CHART_SERVE_STALE_MAX_TRADING", 1800)
_SNAPSHOT_SERVE_STALE_MAX_CLOSED = _cfg_int("CHART_SERVE_STALE_MAX_CLOSED", 86400)
# 不可用的严格结构不是有效的长期图表快照。
# 允许短暂的重试间隔，以便持久化计算失败不会导致每次打开图表时都重新构建整个图表。
_STRICT_UNAVAILABLE_RETRY_SECONDS = 30


# ---------------- 工具函数 ----------------

def _stable_hash(obj) -> str:
    """
    生成稳定的 hash（不受 PYTHONHASHSEED 影响，跨进程/重启一致）。
    这样多 worker 部署、进程重启后 cache_key 仍然稳定，缓存命中率不会被打穿。
    """
    try:
        s = json.dumps(obj, sort_keys=True, default=str)
    except Exception:
        s = str(obj)
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _build_cache_key(market: str, code: str, frequency: str, cl_config: dict) -> str:
    """统一构造 chart_data_cache 的 key,确保所有调用方一致。

    源码指纹覆盖当前计算与序列化实现，字段或语义变化都会自然生成
    新 key；无需维护第二套手工版本号。
    """
    provider = ""
    if market == "us":
        from chanlun import config
        source = (getattr(config, "EXCHANGE_US", None),
                  getattr(config, "US_HISTORY_KLINE_SOURCE", "usmart"))
        provider = f"_provider{_stable_hash(source)[:8]}"
    return (f"{source_fingerprint()}_chart{chart_producer_revision()}{provider}_{market}_{code}_{frequency}"
            f"_{_stable_hash(cl_config)}")


def _terminal_strict_unavailable(data: dict) -> bool:
    if data.get("strict_structure_mode") != "unavailable":
        return False
    error = data.get("strict_structure_error")
    code = error.get("code") if isinstance(error, dict) else None
    return code not in {"strict_structure_pending", "strict_initial_build_busy"}


def _build_chart_cache_entry(cl_chart_data: dict, is_full_snapshot: bool, validated_at: float = None):
    validated_at = time.time() if validated_at is None else validated_at
    if _terminal_strict_unavailable(cl_chart_data) and "_strict_failure_at" not in cl_chart_data:
        cl_chart_data = {**cl_chart_data, "_strict_failure_at": validated_at}
    bar_times = cl_chart_data.get("t", []) if isinstance(cl_chart_data, dict) else []
    return {
        "data": cl_chart_data,
        "min_time": bar_times[0] if len(bar_times) > 0 else None,
        "max_time": bar_times[-1] if len(bar_times) > 0 else None,
        "validated_at": validated_at,
        "is_full_snapshot": bool(is_full_snapshot),
    }


def _finite_cache_time(value) -> bool:
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except (OverflowError, TypeError):
        return False


def _normalize_cache_entry(cached) -> Optional[dict]:
    """验证唯一的生产环境图表缓存条目模式。"""
    required = {"data", "min_time", "max_time", "validated_at", "is_full_snapshot"}
    allowed = required | {_RESIDENT_WEIGHT_FIELD}
    if (
        not isinstance(cached, dict)
        or not required.issubset(cached)
        or not set(cached).issubset(allowed)
    ):
        return None
    if not isinstance(cached["data"], dict):
        return None
    if not chart_core_contract_valid(cached["data"]):
        return None
    if not _finite_cache_time(cached["validated_at"]):
        return None
    if type(cached["is_full_snapshot"]) is not bool:
        return None
    resident_weight = cached.get(_RESIDENT_WEIGHT_FIELD)
    if resident_weight is not None and (
        not isinstance(resident_weight, int)
        or isinstance(resident_weight, bool)
        or resident_weight <= 0
    ):
        return None
    return cached


def _get_chart_cache_entry_ram_only(cache_key: str):
    """校验不可变快照时不占用全局锁，期间若同键被替换就核验新版本。"""
    while True:
        with cache_lock:
            cached = chart_data_cache.get(cache_key)
        if cached is None:
            return None
        entry = _normalize_cache_entry(cached)
        with cache_lock:
            if chart_data_cache.get(cache_key) is not cached:
                continue
            if entry is None:
                chart_data_cache.pop(cache_key, None)
            return entry


def _is_current_chart_entry(cache_key: str, expected: dict) -> bool:
    """已校验并编码过的内存条目，发送前只需确认尚未替换。"""
    with cache_lock:
        return chart_data_cache.get(cache_key) is expected


def _get_chart_cache_entry(cache_key: str):
    """优先读内存。磁盘读取期间如遇更新或失效，放弃回填旧版本。"""
    resident = _get_chart_cache_entry_ram_only(cache_key)
    if resident is not None:
        return resident
    with cache_lock:
        operation = _chart_cache_operation(cache_key)
        if operation.invalidating or operation.disk_invalidated:
            return None
        generation = operation.generation

    try:
        disk_entry = fdb.get_chart_cache(cache_key)
    except Exception as exc:
        LogUtil.warning(f"[chart_cache] disk read failed key={cache_key} err={exc}")
        disk_entry = None
    entry = _normalize_cache_entry(disk_entry)
    if entry is None:
        return _get_chart_cache_entry_ram_only(cache_key)
    entry[_RESIDENT_WEIGHT_FIELD] = _chart_cache_entry_weight(entry)
    with cache_lock:
        superseded = (cache_key in chart_data_cache or operation.invalidating
                      or operation.disk_invalidated or operation.generation != generation)
        if not superseded:
            _put_chart_cache_ram(cache_key, entry)
    if superseded:
        return _get_chart_cache_entry_ram_only(cache_key)

    if random.randint(0, 2000) <= 1:
        try:
            fdb.maybe_cleanup_chart_cache()
        except Exception:
            pass
    return entry


def _source_history_expired(cache_entry, now):
    data = cache_entry.get("data") or {}
    field = "_history_source_valid_until"
    if field not in data:
        return False
    deadline = data[field]
    return not _finite_cache_time(deadline) or not now < deadline


def _entry_freshness(cache_entry: dict, mode: str) -> str:
    """统一的 cache entry 新鲜度判定。

    参数
        cache_entry: chart_data_cache 条目，含 ``validated_at`` 浮点字段。
        mode: ``"polling"``（30s 阈值，TV polling 路径）或
              ``"first_request"``（3600s 阈值，firstDataRequest=true 路径，
              用于重启后识别停机期间过期的磁盘快照）。

    返回值
        ``"fresh"`` / ``"stale"`` / ``"unknown"``（缺字段时按 stale 处理）。
    """
    if not isinstance(cache_entry, dict):
        return "unknown"
    now = time.time()
    validated_at = cache_entry.get("validated_at")
    if (not _finite_cache_time(now) or now <= 0 or not _finite_cache_time(validated_at)
            or validated_at <= 0 or validated_at > now):
        return "unknown"
    if _source_history_expired(cache_entry, now):
        return "stale"

    threshold = (
        _CACHE_REVALIDATION_INTERVAL if mode == "polling" else _SNAPSHOT_STALE_AFTER
    )
    return "fresh" if (now - validated_at) < threshold else "stale"


def _cache_entry_recently_validated(cache_entry: dict) -> bool:
    """polling 路径专用: 30s 内验证过即视为有效。委托给 _entry_freshness。"""
    return _entry_freshness(cache_entry, mode="polling") == "fresh"


def _first_request_freshness(
    cache_entry: dict, market_is_trading: bool, now: float = None
) -> str:
    """firstDataRequest 路径: 全量快照的新鲜度分档。

    返回三态之一(见上方常量块的窗口语义):
    - ``"fresh"``: 足够新鲜, 直接返回, 不必后台刷新;
    - ``"serve_stale"``: 小幅过期, 秒显旧快照 + 派后台重验证(方向1);
    - ``"too_stale"``: 重度过期(超 ``_SNAPSHOT_SERVE_STALE_MAX_*`` 上限, 或
      validated_at 缺失/<=0、时效无法验证), 不能 serve-stale(会把几小时/几天前
      的旧未完成笔发给前端), 交由调用方走 MISS-阻塞重算保证新鲜。

    阈值按交易时段区分(方向2): 盘中短/收盘长。重度过期上限同样按时段区分:
    盘中拦截隔午休/隔夜, 收盘拦截隔多日缺整段交易日。

    参数
        cache_entry: chart_data_cache 条目(含 ``validated_at``)。
        market_is_trading: 当前该 market 是否处交易时段(由调用方算好传入,
            保持本函数纯净可测)。
        now: 当前时间戳(秒); None 时取 ``time.time()``(单测可注入固定时钟)。
    """
    now = time.time() if now is None else now
    validated_at = cache_entry.get("validated_at")
    if (not _finite_cache_time(now) or now <= 0 or not _finite_cache_time(validated_at)
            or validated_at <= 0 or validated_at > now):
        # 时效无法验证：保守走同步重算。
        return "too_stale"
    # 一个从 59 分钟旧源重建的图表不得再接收另一小时的更新。仅尾部刷新无法验证调整后的历史数据。
    if _source_history_expired(cache_entry, now):
        return "too_stale"
    age = now - validated_at
    if market_is_trading:
        soft, hard = _SNAPSHOT_STALE_AFTER_TRADING, _SNAPSHOT_SERVE_STALE_MAX_TRADING
    else:
        soft, hard = _SNAPSHOT_STALE_AFTER_CLOSED, _SNAPSHOT_SERVE_STALE_MAX_CLOSED
    if age < soft:
        return "fresh"
    if age < hard:
        return "serve_stale"
    return "too_stale"


def evaluate_cache_for_tv_history(
    cache_entry: Optional[dict],
    from_ts: int,
    to_ts: int,
    is_range_request: bool,
    *,
    market_is_trading: bool = True,
    now: float = None,
    force_refresh: bool = False,
    refresh_if_stale: bool = False,
) -> tuple:
    """评估 chart_data_cache entry 是否能满足 tv_history 当前请求。

    P5 (2026-05-15): 从 ``tv.py::tv_history`` 内嵌 ``_evaluate_cache`` 闭包提取
    成 module-level 纯函数。原内嵌实现依赖 ``_from``/``_to``/``is_range_request``
    三个 outer var; 提取后通过参数显式传递, 不再隐式依赖 closure 状态, 单测可独立。

    2026-06-27 (方向1+2): firstDataRequest 全量快照小幅过期不再 MISS-阻塞重算, 改为
    serve-stale(立即返回旧快照秒显)+ ``needs_refresh=True`` 让调用方派后台重验证。
    过期阈值按交易时段区分(``market_is_trading``)。range(polling)路径不变。

    2026-06-29 (过期上限): serve-stale 加幅度上限。重度过期(超
    ``_SNAPSHOT_SERVE_STALE_MAX_*``, 或 validated_at 未知)回退 MISS-阻塞重算 ——
    否则非活跃周期停更几小时/几天的旧快照会被原样返回, 其"未完成笔"是几小时/几天前的
    (用户报"未完成笔滞后/该实仍虚")。见 ``_first_request_freshness`` 三态语义。

    参数
        cache_entry: chart_data_cache 中的 entry (None 表示 cache miss)
        from_ts: 请求 from 时间戳 (unix 秒, 0/负数表示未指定)
        to_ts: 请求 to 时间戳 (unix 秒)
        is_range_request: 是否窄范围请求 (firstDataRequest=false 且 from/to 都 >0)
        market_is_trading: 当前该 market 是否处交易时段(决定 serve-stale 的过期阈值)。
        now: 当前时间戳(秒); None 取 ``time.time()`` (单测可注入)。仅作用于
            firstDataRequest 过期判定; range 路径的 recently_validated 仍用真实时钟。

    返回值
        (is_hit, cached_data, miss_reason, needs_refresh):
        - is_hit=True: 命中, cached_data 为 chart_data dict 可直接返回前端;
          needs_refresh=True 表示这是"过期快照即时返回", 调用方应派后台重验证。
        - is_hit=False: cache miss, miss_reason 是字符串原因 ("cache_empty" /
          "cache_partial_snapshot" / "cache_stale_snapshot"(重度过期回退阻塞重算)/
          "cache_no_coverage" / "cache_head_gap" / "cache_tail_gap"); needs_refresh 恒 False。
    """
    # H1(阶段E): 前端断档 gap-reset 主动要求绕过缓存重算 —— 无条件 MISS,让调用方重拉+重算。
    # 绕过而非删除缓存:重算失败时旧 entry 仍在(下次正常请求仍可 serve),符合 C1"绝不丢好缓存"。
    if cache_entry is None:
        return False, None, "cache_empty", False
    pending_data = cache_entry.get("data", {})
    if pending_data.get("_initial_structure_build_id"):
        from .chart_initial_build import is_initial_build_active

        if is_initial_build_active(pending_data.get("_initial_structure_cache_key")):
            return True, pending_data, None, False
        return False, None, "cache_pending_abandoned", False
    # H1(阶段E,F-2):force_refresh 无条件 MISS,放在 cache_entry is None 之后——空缓存仍报
    # cache_empty(语义更准),有缓存才报 cache_force_refresh。绕过而非删缓存(符合 C1"绝不丢好缓存")。
    if force_refresh or (refresh_if_stale and not _cache_entry_recently_validated(cache_entry)):
        return False, None, "cache_force_refresh", False
    cached_data = cache_entry.get("data", {})
    if not is_range_request and _terminal_strict_unavailable(cached_data):
        failed_at = cached_data.get("_strict_failure_at")
        observed_at = time.time() if now is None else now
        if (not isinstance(failed_at, (int, float)) or failed_at <= 0
                or observed_at < failed_at
                or observed_at - failed_at >= _STRICT_UNAVAILABLE_RETRY_SECONDS):
            return False, None, "cache_strict_unavailable", False
    cache_min_time = cache_entry.get("min_time")
    cache_max_time = cache_entry.get("max_time")
    if not is_range_request:
        if not cache_entry.get("is_full_snapshot", False):
            # 部分快照(可能只有几根 K 线)不能冒充全量返回, 仍走同步 MISS 重算。
            return False, None, "cache_partial_snapshot", False
        # 小幅过期可先展示并后台校验；重度过期或时效不明则同步重算。
        freshness = _first_request_freshness(cache_entry, market_is_trading, now)
        if freshness == "too_stale":
            return False, None, "cache_stale_snapshot", False
        if freshness == "serve_stale":
            return True, cached_data, None, True
        return True, cached_data, None, False
    if cache_min_time is None or cache_max_time is None:
        return False, None, "cache_no_coverage", False
    if from_ts < cache_min_time:
        return False, None, "cache_head_gap", False
    if to_ts > cache_max_time:
        if _cache_entry_recently_validated(cache_entry):
            return True, cached_data, None, False
        return False, None, "cache_tail_gap", False
    return True, cached_data, None, False


# ---------------- 写入：RAM + 异步落盘 ----------------

# 前台只冻结快照，后台按键合并写入，写盘失败不影响已发布的内存快照。
_CHART_CACHE_DISK_WORKERS = 4
_CHART_CACHE_MAX_PENDING_WRITES = 64
_chart_cache_disk_lock = threading.Lock()
_chart_cache_disk_condition = threading.Condition(_chart_cache_disk_lock)
_chart_cache_disk_closed = True
_chart_cache_accepting_writes = True
_chart_cache_disk_futures = set()
_chart_cache_disk_slots = threading.BoundedSemaphore(_CHART_CACHE_MAX_PENDING_WRITES)
_chart_cache_disk_executor = None
_chart_cache_disk_shutdown_executor = None
_chart_cache_disk_groups = {}


class _ChartCacheDiskGroup:
    """一个图表键最多一个工作者和一个待处理的快照。"""

    def __init__(self):
        self.pending = None


class _ChartCacheDiskSlot:
    """容量可以从一个过时的待定快照移动到其替代品。"""

    def __init__(self, semaphore, owner):
        self.semaphore = semaphore
        self.owner = owner


def _write_chart_cache_until_complete(cache_key, snapshot, operation, generation):
    """序列化一个键并保留所有权，直到实际写入完成。"""
    with operation.io_lock:
        with cache_lock:
            if operation.generation != generation:
                return
        completion = fdb.set_chart_cache(cache_key, snapshot)
        if isinstance(completion, Future):
            completion.result()
            with cache_lock:
                operation.committed_generation = generation
                if operation.generation == generation:
                    operation.disk_invalidated = False
                    _failed_chart_cache_invalidations.pop(cache_key, None)


def _chart_cache_write_completed(cache_key, slot, done_future):
    """释放容量仅在快照编码、取消或实际磁盘工作结束之后。"""
    try:
        error = None if done_future.cancelled() else done_future.exception()
        if error is not None:
            LogUtil.error(
                f"[chart_cache] async write failed key={cache_key} err={error}"
            )
    except Exception as exc:
        LogUtil.warning(
            f"[chart_cache] async write completion failed key={cache_key} err={exc}"
        )
    finally:
        with _chart_cache_disk_condition:
            _chart_cache_disk_futures.discard(done_future)
            release_slot = slot.owner is done_future
            if release_slot:
                slot.owner = None
            _chart_cache_disk_condition.notify_all()
        if release_slot:
            slot.semaphore.release()


def _drain_chart_cache_group(cache_key, group):
    while True:
        with _chart_cache_disk_condition:
            pending = group.pending
            group.pending = None
            if pending is None:
                if _chart_cache_disk_groups.get(cache_key) is group:
                    del _chart_cache_disk_groups[cache_key]
                _chart_cache_disk_condition.notify_all()
                return
        snapshot, operation, generation, completion, _slot = pending
        try:
            _write_chart_cache_until_complete(cache_key, snapshot, operation, generation)
        except BaseException as exc:
            completion.set_exception(exc)
        else:
            completion.set_result(None)


def _chart_cache_group_completed(cache_key, group, driver):
    # 被取消的队列驱动程序永远不会进入排水循环。旧的驱动程序回调方法不应移除那些现在拥有相同键的新组。
    with _chart_cache_disk_condition:
        orphan = None
        if _chart_cache_disk_groups.get(cache_key) is group:
            del _chart_cache_disk_groups[cache_key]
            orphan, group.pending = group.pending, None
        _chart_cache_disk_condition.notify_all()
    if orphan is not None:
        error = None if driver.cancelled() else driver.exception()
        if error is None:
            orphan[3].set_result(None)
        else:
            orphan[3].set_exception(error)


def _persist_chart_cache_async(cache_key: str, entry: dict, ownership=None) -> None:
    """限制排队容量，同一张图只保留最新的待写快照。"""
    with cache_lock:
        if ownership is None:
            operation = _chart_cache_operation(cache_key)
            operation.generation += 1
            operation.invalidating = False
            generation = operation.generation
        else:
            operation, generation = ownership
        if operation.generation != generation:
            return
    with _chart_cache_disk_lock:
        global _chart_cache_disk_closed, _chart_cache_disk_executor
        if _chart_cache_disk_closed:
            if not _chart_cache_accepting_writes:
                return
            _chart_cache_disk_executor = DaemonExecutor(
                max_workers=_CHART_CACHE_DISK_WORKERS,
                max_pending=_CHART_CACHE_MAX_PENDING_WRITES,
                thread_name_prefix="ChartCacheDisk",
            )
            _chart_cache_disk_closed = False
        executor = _chart_cache_disk_executor
        slots = _chart_cache_disk_slots
        group = _chart_cache_disk_groups.get(cache_key)
        previous = group.pending if group is not None else None
        if previous is not None and previous[2] > generation:
            return
        if previous is None and not slots.acquire(blocking=False):
            LogUtil.warning(
                f"[chart_cache] pending write limit reached, skip key={cache_key}"
            )
            return
        completion = Future()
        completion.set_running_or_notify_cancel()
        if previous is not None:
            slot = previous[4]
            slot.owner = completion
            group.pending = None
        else:
            slot = _ChartCacheDiskSlot(slots, completion)
        _chart_cache_disk_futures.add(completion)
    completion.add_done_callback(
        lambda done: _chart_cache_write_completed(cache_key, slot, done)
    )
    if previous is not None:
        previous[3].set_result(None)
        previous = None
    try:
        # 先取得写入名额，再在共享锁外冻结快照。旧图不会占用额外的对象副本。
        snapshot = ChartCacheSnapshot(entry)
    except BaseException as exc:
        completion.set_exception(exc)
        return
    with cache_lock:
        obsolete = operation.generation != generation
    if obsolete:
        completion.set_result(None)
        return

    replaced = None
    driver = None
    skipped = False
    submission_error = None
    with _chart_cache_disk_lock:
        if _chart_cache_disk_closed or executor is not _chart_cache_disk_executor:
            skipped = True
        else:
            group = _chart_cache_disk_groups.get(cache_key)
            create_driver = group is None
            if create_driver:
                group = _ChartCacheDiskGroup()
                _chart_cache_disk_groups[cache_key] = group
            previous = group.pending
            if previous is not None and previous[2] > generation:
                skipped = True
            else:
                group.pending = (snapshot, operation, generation, completion, slot)
                replaced = previous
                if create_driver:
                    try:
                        driver = executor.submit(_drain_chart_cache_group, cache_key, group)
                    except Exception as exc:
                        submission_error = exc
                        group.pending = None
                        del _chart_cache_disk_groups[cache_key]
    # 完成预订会触发回调；不要在队列锁下执行此操作，因为这些回调会释放它们自己跟踪的容量。
    if replaced is not None:
        replaced[3].set_result(None)
    if submission_error is not None:
        completion.set_exception(submission_error)
    elif skipped:
        completion.set_result(None)
    elif driver is not None:
        driver.add_done_callback(lambda done: _chart_cache_group_completed(cache_key, group, done))


def start_chart_cache_runtime():
    global _chart_cache_disk_closed, _chart_cache_disk_executor
    global _chart_cache_accepting_writes, _chart_cache_disk_slots
    global _chart_cache_disk_shutdown_executor
    with _chart_cache_disk_lock:
        if not _chart_cache_disk_closed:
            return
        if _chart_cache_disk_futures or _chart_cache_disk_groups:
            raise RuntimeError("cannot restart chart cache writer with active writes")
        _chart_cache_disk_executor = DaemonExecutor(
            max_workers=_CHART_CACHE_DISK_WORKERS,
            max_pending=_CHART_CACHE_MAX_PENDING_WRITES,
            thread_name_prefix="ChartCacheDisk",
        )
        _chart_cache_disk_slots = threading.BoundedSemaphore(
            _CHART_CACHE_MAX_PENDING_WRITES
        )
        _chart_cache_accepting_writes = True
        _chart_cache_disk_closed = False
        _chart_cache_disk_shutdown_executor = None


def allow_lazy_chart_cache_writes():
    """允许新创建的应用在首次使用时打开写入器。"""
    global _chart_cache_accepting_writes
    with _chart_cache_disk_lock:
        if (_chart_cache_disk_closed and not _chart_cache_disk_futures
                and not _chart_cache_disk_groups):
            _chart_cache_accepting_writes = True


def shutdown_chart_cache_runtime(wait=False):
    """拒绝新写入并取消排队的磁盘缓存工作。"""
    global _chart_cache_accepting_writes, _chart_cache_disk_closed
    global _chart_cache_disk_executor
    global _chart_cache_disk_shutdown_executor
    with _chart_cache_disk_lock:
        _chart_cache_accepting_writes = False
        if not _chart_cache_disk_closed:
            _chart_cache_disk_closed = True
            _chart_cache_disk_shutdown_executor = _chart_cache_disk_executor
            _chart_cache_disk_executor = None
        executor = _chart_cache_disk_shutdown_executor
        canceled = []
        for group in _chart_cache_disk_groups.values():
            if group.pending is not None:
                canceled.append(group.pending[3])
                group.pending = None
    for completion in canceled:
        completion.set_result(None)
    if executor is not None:
        executor.shutdown(wait=bool(wait), cancel_futures=True)
    with _chart_cache_disk_condition:
        if wait:
            _chart_cache_disk_condition.wait_for(
                lambda: not _chart_cache_disk_futures and not _chart_cache_disk_groups
            )
        return not _chart_cache_disk_futures and not _chart_cache_disk_groups

def _set_chart_cache_entry(cache_key: str, cl_chart_data: dict, is_full_snapshot: bool):
    """两层缓存写入：RAM 立即可见，磁盘异步持久化。

    本函数自带 ``cache_lock``（可重入 RLock），调用方无需持锁。RAM 发布只在
    临界区内做 O(1) 赋值；大图的持久化快照在锁外编码，避免一个
    后台缓存写入把所有交互式 ``/tv/history`` 命中串行阻塞。
    """
    with cache_lock:
        current = chart_data_cache.get(cache_key)
    if (isinstance(current, dict) and current.get("data") is cl_chart_data
            and current.get("is_full_snapshot") == is_full_snapshot
            and _normalize_cache_entry(current) is not None):
        return _mark_chart_cache_validated(cache_key, current)
    entry = _build_chart_cache_entry(cl_chart_data, is_full_snapshot=is_full_snapshot)
    prepared_weight = _chart_cache_entry_weight(entry)
    if prepared_weight > getattr(chart_data_cache, "maxsize", _CHART_CACHE_MAX_BYTES):
        # 超大替代项不能进入 RAM。先失效旧副本，避免异步写入完成前命中旧图。
        _delete_chart_cache_entry(cache_key)
    # 保存权重，后续从磁盘回填时无需再次序列化整张图。
    entry[_RESIDENT_WEIGHT_FIELD] = prepared_weight
    with cache_lock:
        operation = _chart_cache_operation(cache_key)
        operation.generation += 1
        operation.invalidating = False
        ownership = (operation, operation.generation)
        _negative_cache.pop(cache_key, None)
        _put_chart_cache_ram(cache_key, entry)
    # 尚在构建的快照仅驻留内存，重启后重新计算。
    if not cl_chart_data.get("_initial_structure_build_id"):
        _persist_chart_cache_async(cache_key, entry, ownership)
    return entry


def _delete_chart_cache_entry(cache_key: str) -> None:
    """当某个RAM/disk条目的价格基础变得不可靠时，请将其失效。"""

    with cache_lock:
        operation = _chart_cache_operation(cache_key)
        operation.generation += 1
        operation.invalidating = True
        operation.disk_invalidated = True
        generation = operation.generation
        _failed_chart_cache_invalidations[cache_key] = operation
        chart_data_cache.pop(cache_key, None)
        _negative_cache.pop(cache_key, None)

    # 等待实际的相同键写入。排队或仍在复制旧快照的已失去生成并会跳过磁盘发布。
    try:
        with operation.io_lock:
            with cache_lock:
                newer_committed = operation.committed_generation > generation
            if not newer_committed:
                fdb.delete_chart_cache(cache_key)
            with cache_lock:
                if operation.generation == generation:
                    _failed_chart_cache_invalidations.pop(cache_key, None)
    except Exception as exc:
        LogUtil.warning(
            f"[chart_cache] disk delete failed key={cache_key} "
            f"error={type(exc).__name__}: {exc}"
        )
    finally:
        with cache_lock:
            if operation.generation == generation:
                operation.invalidating = False


def _mark_chart_cache_validated(cache_key: str, expected: dict):
    """只延长刚刚核验过的版本。校验期间被淘汰或替换时不复活旧数据。"""
    weight = _chart_cache_entry_weight(expected)
    with cache_lock:
        if chart_data_cache.get(cache_key) is not expected:
            return None
        refreshed = {**expected, "validated_at": time.time(), _RESIDENT_WEIGHT_FIELD: weight}
        _negative_cache.pop(cache_key, None)
        _put_chart_cache_ram(cache_key, refreshed)
        return refreshed


# 未上市或无历史的标的退避五分钟，临时数据缺口仅退避三十秒。
_NEGATIVE_CACHE_TTL_SECONDS = 300.0
_TRANSIENT_NEGATIVE_TTL_SECONDS = 30.0
_NEGATIVE_CACHE_MAX_SIZE = 500
_negative_cache = TLRUCache(maxsize=_NEGATIVE_CACHE_MAX_SIZE, ttu=lambda key, ttl, now: now + ttl)


def _is_negatively_cached(cache_key: str) -> bool:
    with cache_lock:
        return cache_key in _negative_cache


def _mark_negative_cache(cache_key: str, ttl: float = _NEGATIVE_CACHE_TTL_SECONDS) -> None:
    """按单调时钟为每个键单独退避，和成功发布共用同一把锁。"""
    with cache_lock:
        _negative_cache[cache_key] = ttl


def _klines_fetch_incomplete(klines) -> bool:
    """cq 源级完整性闸门信号：拉取带洞时返回空 DataFrame 且 attrs['fetch_incomplete']=True(C1)。

    web 层据此走短退避(_TRANSIENT_NEGATIVE_TTL_SECONDS)而非真空 5min 负缓存,避免数据源暂时失败
    被当作真实空数据抑制五分钟而无法自愈。
    """
    attrs = getattr(klines, "attrs", None)
    return bool(attrs) and attrs.get("fetch_incomplete") is True
