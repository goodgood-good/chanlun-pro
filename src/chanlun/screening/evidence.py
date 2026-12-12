"""发布和读取冻结的行情及结构证据，按摘要核验文件与标的归属。"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import pickle
import shutil
import threading
import zlib
from collections import OrderedDict
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pandas as pd

from chanlun.cl_utils.point_exits import build_point_exit_plans
from chanlun.screening.cache import input_fingerprint
from chanlun.screening.confirmation import confirmation_catalog
from chanlun.screening.consolidation import native_consolidation_source_valid
from chanlun.screening.markets import FREQUENCIES
from chanlun.screening.rules import PointSourceValidator


try:
    from msgspec import DecodeError as _FastDecodeError
    from msgspec.json import decode as _fast_json_decode
except ImportError:
    _fast_json_decode = None
    _fast_decode_errors = ()
else:
    _fast_decode_errors = (_FastDecodeError, UnicodeError, RecursionError)


def evidence_paths(directory, code, frequency, market="a", namespace=None):
    from chanlun.screening.markets import storage_symbol
    if frequency not in FREQUENCIES:
        raise ValueError("选股证据的标的或周期无效")
    if namespace not in (None, 'trade_5m'):
        raise ValueError('选股证据用途无效')
    suffix = '' if namespace is None else '.' + namespace
    stem = Path(directory) / "evidence" / f"{storage_symbol(code, market)}_{frequency}{suffix}"
    return Path(str(stem) + ".parquet"), Path(str(stem) + ".json.gz")


@lru_cache(maxsize=512)
def _file_digest(path, size, mtime_ns, ctime_ns):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def evidence_health(directory, code, frequency, manifest):
    verified = True
    try:
        for path, name in zip(evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace")), ("parquet", "snapshot")):
            stat = path.stat()
            expected_size = manifest.get(name + "_bytes")
            if stat.st_size <= 0 or (expected_size is not None and stat.st_size != expected_size):
                return {"complete": False, "verified": False}
            expected_digest = manifest.get(name + "_sha256")
            if expected_digest is None:
                verified = False  # “遗产”结果的唯一特征就是文件大小。
                if name == "snapshot":
                    symbol, interval, _ = _selection_catalog(
                        str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, None,
                    )
                    if symbol != code or interval != frequency:
                        return {"complete": False, "verified": False}
            elif expected_digest != _file_digest(str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns):
                return {"complete": False, "verified": False}
    except (OSError, ValueError):
        return {"complete": False, "verified": False}
    return {"complete": True, "verified": verified}


def evidence_version(directory):
    """廉价轮询令牌；文件损坏/删除必须刷新空闲工作台。"""
    directory = Path(directory)
    try:
        # 在Windows上，DirEntry保留目录枚举返回的大小/时间元数据，避免为每个文件单独调用stat函数。
        with os.scandir(directory / 'evidence') as stream:
            entries = sorted(stream, key=lambda entry: Path(entry.name))
    except (FileNotFoundError, NotADirectoryError):
        entries = []
    paths = [directory / 'results.jsonl', directory / 'universe.json', *entries]
    states = []
    for path in paths:
        try:
            stat = path.stat()
            states.append((path.name, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        except FileNotFoundError:
            if path.name != 'universe.json':
                states.append((path.name, None))
    return hashlib.sha256(json.dumps(states).encode()).hexdigest()


class _SnapshotDecodeCache:
    """Bounded, 过程级加速已验证的 JSON 字节。

    仅保留从解析的JSON中生成的pickle流。不接受来自文件或调用者的pickle，且不共享任何可变解码对象。
    Content keys 刻意不依赖文件名、时间戳或清单。
    """

    def __init__(self, *, max_bytes=32 * 1024 * 1024, max_entries=64):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self._entries = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def decode(self, raw, parse):
        key = hashlib.sha256(raw).digest()
        with self._lock:
            packed = self._entries.get(key)
            if packed is not None:
                self._entries.move_to_end(key)
        if packed is not None:
            return pickle.loads(packed)
        snapshot = parse(raw)
        try:
            packed = pickle.dumps(snapshot, protocol=5)
        except (pickle.PickleError, RecursionError, OverflowError, MemoryError):
            # 此优化不得拒绝读者已接受的JSON。
            return snapshot
        if len(packed) <= self.max_bytes and self.max_entries > 0:
            with self._lock:
                previous = self._entries.pop(key, None)
                if previous is not None:
                    self._bytes -= len(previous)
                while self._entries and (self._bytes + len(packed) > self.max_bytes
                                         or len(self._entries) >= self.max_entries):
                    _, evicted = self._entries.popitem(last=False)
                    self._bytes -= len(evicted)
                self._entries[key] = packed
                self._bytes += len(packed)
        return snapshot

    def clear(self):
        with self._lock:
            self._entries.clear()
            self._bytes = 0


_SNAPSHOT_DECODE_CACHE = _SnapshotDecodeCache()


def _decode_snapshot(raw):
    return _SNAPSHOT_DECODE_CACHE.decode(raw, _parse_snapshot)


def _parse_snapshot(raw):
    """将损坏或无法支持的保存结构正常化，使其呈现为可阅读的错误信息。"""
    try:
        snapshot = _snapshot_json(gzip.decompress(raw))
    except (OSError, EOFError, ValueError, zlib.error) as exc:
        raise ValueError("本次筛选的结构证据损坏，请重新进行小范围验证") from exc
    if (not isinstance(snapshot, dict) or not isinstance(snapshot.get("symbol"), str)
            or not isinstance(snapshot.get("source_frequency"), str)
            or not isinstance(snapshot.get("levels"), list)):
        raise ValueError("本次筛选的结构证据格式无效")
    for level in snapshot["levels"]:
        if not isinstance(level, dict):
            raise ValueError("本次筛选的结构层级格式无效")
        for collection, identity in (("points", "point_id"), ("centers", "center_id")):
            items = level.get(collection, [])
            if (not isinstance(items, list) or any(
                not isinstance(item, dict) or not isinstance(item.get(identity), str) or not item[identity]
                for item in items
            )):
                raise ValueError("本次筛选的买点或中枢证据格式无效")
    return snapshot


def _snapshot_json(raw):
    """解码为普通 Python 值；保留旧版 JSON 兼容性。

    非类型解码方式将dates/IDs保留为字符串形式，而将任意大小的整数视为普通整数进行处理。对于非标准的旧式字面量或编码方式，
    则使用原有的解析器进行处理。
    哈希、结构、标识、时钟和输入检查保留在调用者中。
    """
    if _fast_json_decode is not None:
        try:
            return _fast_json_decode(raw)
        except _fast_decode_errors:
            pass
    return json.loads(raw)


@lru_cache(maxsize=4)
def _catalog_snapshot(path, size, mtime_ns, ctime_ns, expected_digest):
    """在具有相同不可变字节的目录之间共享只读解码功能。"""
    raw = Path(path).read_bytes()
    if expected_digest and hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ValueError("选股结构证据校验失败")
    return _decode_snapshot(raw)


@lru_cache(maxsize=512)
def _selection_catalog(path, size, mtime_ns, ctime_ns, expected_digest):
    # 保持每个点的选取生命周期，而非完整的历史几何结构。
    snapshot = _catalog_snapshot(path,size,mtime_ns,ctime_ns,expected_digest)
    catalog = confirmation_catalog(snapshot)
    return snapshot["symbol"], snapshot["source_frequency"], catalog


def evidence_confirmation_catalog(directory, code, frequency, manifest):
    """重新检查已保存的候选点，符合当前生命周期规则，不进行扫描。"""
    _, path = evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace"))
    stat = path.stat()
    symbol, interval, catalog = _selection_catalog(
        str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, manifest.get("snapshot_sha256"),
    )
    if symbol != code or interval != frequency:
        raise ValueError("选股结构证据的标的或周期不匹配")
    return catalog


def _current_level_catalog(snapshot):
    level = next((item for item in snapshot["levels"] if item.get("structural_level", 0) == 0), {})
    return ({p["point_id"]: p for p in level.get("points", ())},
            {c["center_id"]: c for c in level.get("centers", ())})


@lru_cache(maxsize=128)
def _semantic_catalog(path, size, mtime_ns, ctime_ns, expected_digest):
    snapshot = _catalog_snapshot(path, size, mtime_ns, ctime_ns, expected_digest)
    return snapshot["symbol"], snapshot["source_frequency"], *_current_level_catalog(snapshot)


def evidence_semantic_catalog(directory, code, frequency, manifest):
    """读取保存的本级点和中枢；绝不重新计算K线。"""
    _, path = evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace"))
    stat = path.stat()
    symbol, interval, points, centers = _semantic_catalog(
        str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
        manifest.get("snapshot_sha256"),
    )
    if symbol != code or interval != frequency:
        raise ValueError("选股结构证据的标的或周期不匹配")
    return points, centers


@lru_cache(maxsize=64)
def _nested_snapshot(path, size, mtime_ns, ctime_ns, expected_digest):
    if not expected_digest:
        raise ValueError("区间内结构确认证据校验失败")
    snapshot = _catalog_snapshot(path,size,mtime_ns,ctime_ns,expected_digest)
    return {k: snapshot[k] for k in ("symbol", "source_frequency", "source_closed_at", "source_started_at",
                                    "analysis_scope", "native_member_policy", "center_view_selections",
                                    "source_engine", "source_engine_revision", "signal_policy_complete",
                                    "source_market", "unconfirmed_segment_tail",
                                    "source_timezone", "signal_certificate_policy", "signal_policy_status",
                                    "source_time_contract", "source_auxiliary_events",
                                    "native_result", "source_causal_evidence",
                                    "signal_policy_error", "signal_type_status",
                                   "price_basis_revision", "structure_price_quantum", "levels",
                                   "screening_segments", "screening_strokes", "interval_stroke_alerts", "interval_stroke_error",
                                   "native_consolidation_alerts", 'native_consolidation_error',
                                   "screening_interval_signals", "screening_interval_divergences", "segment_construction",
                                    "unresolved_segment_ranges", "macd_zero_axis_operational_state", "history_repair") if k in snapshot}


@lru_cache(maxsize=128)
def _native_signal_catalog(path, size, mtime_ns, ctime_ns, expected_digest):
    snapshot = _nested_snapshot(path, size, mtime_ns, ctime_ns, expected_digest)
    units = snapshot.get("screening_segments")
    if snapshot.get("analysis_scope") != "native_centers" or not isinstance(units, list):
        raise ValueError("本周期买卖点缺少完整线段来源证据")
    points, centers = _current_level_catalog(snapshot)
    check = PointSourceValidator(snapshot, centers, units).valid
    valid = {point_id: check(point)
             for point_id, point in points.items()}
    return (snapshot["symbol"], snapshot["source_frequency"], snapshot["source_closed_at"],
            points, centers, valid)


def evidence_native_signal_catalog(directory, code, frequency, manifest, *, source_closed_at):
    """检查冻结的本地信号时钟和源链，无需重新计算。"""
    _, path = evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace"))
    stat = path.stat()
    symbol, interval, cutoff, points, centers, valid = _native_signal_catalog(
        str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
        manifest.get("snapshot_sha256"),
    )
    if symbol != code or interval != frequency:
        raise ValueError("本周期买卖点来源证据的标的或周期不匹配")
    if type(source_closed_at) is not int or cutoff != source_closed_at:
        raise ValueError("本周期买卖点记录与保存图表的行情截止时刻不匹配")
    return points, centers, valid


@lru_cache(maxsize=128)
def _consolidation_catalog(path, size, mtime_ns, ctime_ns, expected_digest):
    snapshot = _nested_snapshot(path, size, mtime_ns, ctime_ns, expected_digest)
    if snapshot.get("analysis_scope") != "native_centers":
        raise ValueError("盘整背驰来源范围错误")
    alerts = snapshot.get("native_consolidation_alerts", [])
    catalog = {alert["alert_id"]: alert for alert in alerts}
    if len(catalog) != len(alerts):
        raise ValueError("盘整背驰身份重复")
    valid = {identity: native_consolidation_source_valid(snapshot, alert) for identity, alert in catalog.items()}
    return snapshot["symbol"], snapshot["source_frequency"], snapshot["source_closed_at"], catalog, valid


def evidence_consolidation_catalog(directory, code, frequency, manifest, *, source_closed_at):
    _, path = evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace"))
    stat = path.stat()
    symbol, interval, cutoff, catalog, valid = _consolidation_catalog(
        str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, manifest.get("snapshot_sha256"))
    if symbol != code or interval != frequency or type(source_closed_at) is not int or source_closed_at != cutoff:
        raise ValueError("盘整背驰的标的、周期或截止时间不匹配")
    return catalog, valid


def evidence_consolidation_lifetimes(directory, code, frequency, manifest, *, source_closed_at):
    from chanlun.screening.confirmation import consolidation_lifetime_reasons
    _, path = evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace"))
    stat = path.stat()
    snapshot = _nested_snapshot(str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
                                manifest.get("snapshot_sha256"))
    if (snapshot.get("symbol") != code or snapshot.get("source_frequency") != frequency
            or snapshot.get("source_closed_at") != source_closed_at):
        raise ValueError("盘整背驰时效证据不匹配")
    return {alert["alert_id"]: consolidation_lifetime_reasons(snapshot, alert)
            for alert in snapshot.get("native_consolidation_alerts", [])}


def _risk_fields(value):
    """历史记录只比较可复核的周期、行情和风险状态。"""
    if not isinstance(value, dict):
        return {}
    fields = ("physical_frequency", "declared_minimum_frequency", "indicator_state",
              "risk_filter_state", "bar_market_at", "known_at", "dif", "dea",
              "zero_axis_boundary", "formal_structure_independent", "tradable")
    return {key: value[key] for key in fields if key in value}


def _risk_on_declared_period(
    saved_fact: dict, *, physical_frequency: str,
    minimum_frequency: str, source_closed_at: int,
) -> dict:
    """复核冻结的周期、收盘时间及 DIF、DEA 后，按指定最低操作周期计算风险状态。"""

    if (not isinstance(saved_fact, dict)
            or type(minimum_frequency) is not str or not minimum_frequency
            or type(source_closed_at) is not int
            or saved_fact.get("physical_frequency") != physical_frequency
            or saved_fact.get("declared_minimum_frequency") is not None
            or saved_fact.get("risk_filter_state") != "not_applied_without_declared_minimum_period"
            or saved_fact.get("formal_structure_independent") is not True
            or saved_fact.get("tradable") is not False):
        raise ValueError("frozen MACD observation is missing or already policy-modified")
    indicator = saved_fact.get("indicator_state")
    if indicator in {"both_below_zero", "both_above_zero", "mixed_or_on_zero"}:
        market_at, known_at = saved_fact.get("bar_market_at"), saved_fact.get("known_at")
        if (type(market_at) is not int or type(known_at) is not int
                or not market_at <= known_at <= source_closed_at):
            raise ValueError("frozen MACD observation used a future or invalid clock")
        try:
            dif, dea = float(saved_fact["dif"]), float(saved_fact["dea"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("frozen MACD observation lacks DIF or DEA") from exc
        if not math.isfinite(dif) or not math.isfinite(dea):
            raise ValueError("frozen MACD observation contains a nonfinite indicator")
        expected = ("both_below_zero" if dif < 0 and dea < 0 else
                    "both_above_zero" if dif > 0 and dea > 0 else
                    "mixed_or_on_zero")
        boundary = indicator == "mixed_or_on_zero"
        if expected != indicator or saved_fact.get("zero_axis_boundary", boundary) is not boundary:
            raise ValueError("frozen MACD indicator state contradicts DIF/DEA")
    elif indicator not in {"closed_bar_unavailable", "indicator_alignment_unavailable",
                           "indicator_unavailable"}:
        raise ValueError("frozen MACD indicator state is unknown")

    if minimum_frequency != physical_frequency:
        policy = "not_applicable_to_other_period"
    elif indicator == "both_below_zero":
        policy = "basic_avoid_on_selected_period"
    elif indicator == "both_above_zero":
        policy = "basic_zero_axis_risk_not_triggered"
    elif indicator == "mixed_or_on_zero":
        policy = "selected_period_zero_axis_boundary_pending"
    else:
        policy = "pending_indicator_evidence"
    return {**_risk_fields(saved_fact), "declared_minimum_frequency": minimum_frequency,
            "risk_filter_state": policy}


def evidence_operational_macd_risk(directory, code, frequency, manifest, minimum_frequency, reported):
    """读取已校验的 MACD 零轴事实及对应行情周期的收盘截止时刻。"""

    _, path = evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace"))
    stat = path.stat()
    snapshot = _nested_snapshot(
        str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
        manifest.get("snapshot_sha256"),
    )
    if snapshot["symbol"] != code or snapshot["source_frequency"] != frequency:
        raise ValueError("冻结的MACD风险证据标的或物理周期不匹配")
    verified = _risk_on_declared_period(
        snapshot.get("macd_zero_axis_operational_state"), physical_frequency=frequency,
        minimum_frequency=minimum_frequency, source_closed_at=snapshot["source_closed_at"],
    )
    if verified != _risk_fields(reported):
        raise ValueError("保存的风险状态与冻结行情不一致")
    return verified


def evidence_nested_snapshots(directory, code, main_manifest, lower_manifest):
    snapshots = []
    for frequency, manifest in (("5m", main_manifest), ("1m", lower_manifest)):
        health = evidence_health(directory, code, frequency, manifest)
        if not health["complete"] or not health["verified"]:
            raise ValueError("组合确认需要完整且经过校验的 5m 与 1m 证据")
        _, path = evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace"))
        stat = path.stat()
        snapshot = _nested_snapshot(str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
                                    manifest.get("snapshot_sha256"))
        if snapshot["symbol"] != code or snapshot["source_frequency"] != frequency:
            raise ValueError("组合确认证据的标的或周期不一致")
        snapshots.append(snapshot)
    return snapshots


@lru_cache(maxsize=128)
def _exit_catalog(path, size, mtime_ns, ctime_ns, expected_digest):
    snapshot = _nested_snapshot(path, size, mtime_ns, ctime_ns, expected_digest)
    valid = (_native_signal_catalog(path, size, mtime_ns, ctime_ns, expected_digest)[-1]
             if snapshot.get("analysis_scope") == "native_centers" else None)
    return snapshot["symbol"], snapshot["source_frequency"], build_point_exit_plans(snapshot, native_source_valid=valid)


def evidence_exit_catalog(directory, code, frequency, manifest):
    """根据已验证的保存结构推导显示引用，无需扫描。"""
    _, path = evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace"))
    stat = path.stat()
    symbol, interval, plans = _exit_catalog(str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
                                            manifest.get("snapshot_sha256"))
    if symbol != code or interval != frequency:
        raise ValueError("退出价格依据的标的或周期不匹配")
    return plans


def load_evidence(directory, code, frequency, manifest):
    health = evidence_health(directory, code, frequency, manifest)
    if not health["complete"]:
        raise ValueError("本次筛选证据缺失或校验失败，请重新进行小范围验证")
    parquet, packed = evidence_paths(directory, code, frequency, manifest.get("market", "a"), manifest.get("namespace"))
    raw_frame, raw_snapshot = parquet.read_bytes(), packed.read_bytes()
    # 对此次请求实际使用的字节数据进行计算哈希处理。缓存的stat/hash仅是一种优化手段，并不能保证在多个文件同时写入时的稳定性。
    for raw, name in ((raw_frame, "parquet"), (raw_snapshot, "snapshot")):
        expected = manifest.get(name + "_sha256")
        if expected is not None and hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("本次筛选证据在读取时发生变化，请刷新后重试")
    frame = pd.read_parquet(BytesIO(raw_frame))
    snapshot = _decode_snapshot(raw_snapshot)
    fingerprint = input_fingerprint(frame, code, frequency)
    if (frame.empty or snapshot["symbol"] != code or snapshot["source_frequency"] != frequency
            or int(frame.date.iloc[-1].timestamp()) != snapshot["source_closed_at"]
            or ("code" in frame and set(frame.code) != {code})
            or (manifest.get("input_fingerprint") is not None and manifest["input_fingerprint"] != fingerprint)):
        raise ValueError("本次筛选的行情与结构证据不一致")
    return frame, snapshot, {**health, "input_fingerprint": fingerprint}


def verified_minute_buy_points(directory, code, row):
    """用冻结行情和快照核对 1 分钟买点。当前批次只存点位标识，旧批次存完整记录。"""
    from chanlun.screening.confirmation import confirmed_minute_buy_points

    if "lower_buy_point_ids" in row:
        identifiers = row["lower_buy_point_ids"]
        if not isinstance(identifiers, list) or not all(isinstance(key, str) and key for key in identifiers):
            raise ValueError("保存的 1 分钟点位标识无效")
        if not identifiers:
            return ()
        legacy = None
        known_from = row["lower_witness_known_from"]
    else:
        # 已保存批次沿用写入时的字段名，只在这里读取。
        legacy = row.get("u295_lower_structural_witnesses")
        if legacy is None or legacy == []:
            return ()
        if not isinstance(legacy, list) or not all(isinstance(value, dict) for value in legacy):
            raise ValueError("保存的 1 分钟点位记录无效")
        identifiers = [value.get("point_id") for value in legacy]
        known_from = row["u295_witness_known_from"]

    _frame, snapshot, health = load_evidence(directory, code, "1m", row.get("evidence", {}))
    if not health["complete"] or not health["verified"]:
        raise ValueError("1 分钟点位的冻结证据未通过校验")
    verified = confirmed_minute_buy_points(snapshot, known_from=known_from)
    if [point["point_id"] for point in verified] != identifiers:
        raise ValueError("1 分钟点位清单与冻结快照不一致")
    if legacy is not None and any(
        any(key not in saved or saved[key] != value for key, value in point.items())
        for point, saved in zip(verified, legacy)
    ):
        raise ValueError("1 分钟点位的价格或确认时刻与冻结快照不一致")
    return verified


MAX_REFERENCES = 128
_references = OrderedDict()
_lock = threading.Lock()
_stripes = tuple(threading.Lock() for _ in range(32))


def _identity(frame, fingerprint, snapshot_bytes):
    # 冻结证据包含可序列化的全部行情元数据，采集诊断变更后也需重新发布。
    try:
        attributes = json.dumps(frame.attrs, sort_keys=True, ensure_ascii=False,
                                allow_nan=False).encode('utf-8')
    except (TypeError, ValueError):
        return None
    digest = hashlib.sha256(fingerprint.encode())
    digest.update(attributes)
    digest.update(snapshot_bytes)
    return digest.hexdigest()


def _verified_copy(source, temporary, checksum):
    try:
        if source.is_symlink() or not source.is_file():
            return False
        # 已发布的文件会被原子级替换，而不会被就地编辑。硬链接可以保留文件的数据，即使旧版本的文件被删除了也是如此。
        try:
            os.link(source, temporary)
        except OSError:
            shutil.copyfile(source, temporary)
        # 核对临时文件的摘要，避免复用期间源文件被替换。
        return hashlib.sha256(temporary.read_bytes()).hexdigest() == checksum
    except OSError:
        return False


def save_evidence(run_dir, code, frequency, frame, snapshot, *, namespace=None):

    market = frame.attrs.get('screening_market', 'a')
    directory = Path(run_dir).resolve()
    parquet, packed = evidence_paths(directory, code, frequency, market, namespace)
    parquet.parent.mkdir(parents=True, exist_ok=True)
    nonce = f'.{os.getpid()}.{uuid4().hex}.tmp'
    temporary = (Path(str(parquet) + nonce), Path(str(packed) + nonce))
    fingerprint = input_fingerprint(frame, code, frequency)
    snapshot_bytes = json.dumps(snapshot, ensure_ascii=False, allow_nan=False).encode('utf-8')
    identity = _identity(frame, fingerprint, snapshot_bytes)
    slot = (os.getpid(), str(directory.parent), market, code, frequency, namespace)
    with _stripes[hash(slot) % len(_stripes)]:
        with _lock:
            previous = _references.pop(slot, None)
        try:
            reusable = previous is not None and identity is not None and previous['identity'] == identity
            if reusable:
                metadata = previous['metadata']
                reusable = all(_verified_copy(source, target, checksum)
                    for source, target, checksum in zip(previous['paths'], temporary,
                        (metadata['parquet_sha256'], metadata['snapshot_sha256'])))
            if not reusable:
                for path in temporary:
                    path.unlink(missing_ok=True)
                frame.to_parquet(temporary[0], index=False)
                temporary[1].write_bytes(gzip.compress(snapshot_bytes, compresslevel=3, mtime=0))
                metadata = {
                    'status': 'complete', 'market': market, 'chart_saved': bool(snapshot.get('chart')),
                    'parquet_bytes': temporary[0].stat().st_size, 'snapshot_bytes': temporary[1].stat().st_size,
                    'parquet_sha256': hashlib.sha256(temporary[0].read_bytes()).hexdigest(),
                    'snapshot_sha256': hashlib.sha256(temporary[1].read_bytes()).hexdigest(),
                    'input_fingerprint': fingerprint,
                    **({'namespace': namespace} if namespace is not None else {}),
                }
            os.replace(temporary[0], parquet)
            os.replace(temporary[1], packed)
            if identity is not None:
                with _lock:
                    _references[slot] = {'identity': identity, 'paths': (parquet, packed),
                                         'metadata': dict(metadata)}
                    while len(_references) > MAX_REFERENCES:
                        _references.popitem(last=False)
            return dict(metadata)
        finally:
            for path in temporary:
                path.unlink(missing_ok=True)
