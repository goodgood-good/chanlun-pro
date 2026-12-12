"""每个标的和周期保留一份可替换的已核验计算结果，与图表缓存独立。"""

from __future__ import annotations

from copy import deepcopy
import gzip
import hashlib
import json
import os
from pathlib import Path
import zlib
from uuid import uuid4

import msgspec
import pandas as pd

from chanlun.persistence.state_snapshot import decode_json
from chanlun.screening.cache_retention import file_version, save_reference


REPLAY_CHECKS = ("cold_rebuild", "confirmation_replay", "confirmation_boundary")


def calculation_attrs(frame):
    """保持语义元数据；仅移除已知的采集进度字段。

    每次扫描都会重新验证覆盖范围和暂停资格。提供商进度在收盘K线之间推进，且不得修改这些K线的CL身份。
    未知字段、源/时间合同和价格元数据仍属于身份的一部分，因此添加新的提供商合同将默认失败。
    """
    attrs = {k: v for k, v in frame.attrs.items()
             if not k.startswith("_screening_") and k not in {
                 "qmt_history_read_mode", "screening_suspensions",
                 "canonical_source_progress", "canonical_minute_cutoff", "source_minute_count",
             }}
    coverage = attrs.get("canonical_history_coverage")
    if isinstance(coverage, dict):
        coverage = {k: v for k, v in coverage.items() if k not in {
            "source_origin", "target_reached", "can_resume", "complete", "reason",
            "progress_token", "available_rows", "required_rows", "retry_after",
            "raw_minute_rows", "requested_from", "requested_to", "available_from", "available_to",
        }}
        diagnostics = coverage.get("diagnostics")
        if isinstance(diagnostics, dict):
            coverage["diagnostics"] = {k: v for k, v in diagnostics.items() if k != "expected_cutoff"}
        attrs["canonical_history_coverage"] = coverage
    return attrs


def input_fingerprint(frame, code, frequency):
    digest = hashlib.sha256()
    digest.update(pd.util.hash_pandas_object(frame, index=False).values.tobytes())
    # 检查每根K线（包括成交量），不仅检查长度和最后收盘价。
    # 请包含价格基准信息。读取模式和诊断时间戳并不会改变输入数据。每次扫描都会再次检查资格窗口的相关信息。
    payload = {"code": code, "frequency": frequency,
               "columns": list(frame.columns), "dtypes": [str(t) for t in frame.dtypes],
               "attrs": calculation_attrs(frame)}
    digest.update(json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str, allow_nan=False).encode())
    return digest.hexdigest()


def published_input_matches(path, fingerprint, *, allow_unknown=False):
    """索引仅用于跳过不同输入。普通扫描在索引缺失、过期时仍核验完整文件。"""
    try:
        ref = decode_json(path.with_suffix('.input-ref.json').read_bytes())
        name = ref.get('file')
        if isinstance(name, str) and name.startswith(f'inputs/{fingerprint}.'):
            return True
        if not allow_unknown:
            return False
        if not isinstance(name, str) or not name.startswith("inputs/"):
            return True
        stat = path.stat()
        return not stat.st_ino or ref.get('version') != file_version(stat)
    except (OSError, ValueError, AttributeError):
        return allow_unknown


def calculation_key(fingerprint, revision):
    return hashlib.sha256(f"{fingerprint}:{revision}".encode()).hexdigest()


def candidate_signature(candidate):
    proof = {k: candidate.get(k) for k in ("point", "center")}
    return hashlib.sha256(json.dumps(proof, sort_keys=True, allow_nan=False).encode()).hexdigest()


def read_cache_payload(path, *, max_bytes=None):
    """读取并验证计算缓存的完整 JSON 载荷，大小限制作用于解压后的内容。"""
    try:
        with gzip.open(path, "rb") as stream:
            raw = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
    except zlib.error as exc:
        raise ValueError("计算缓存压缩内容无效") from exc
    if max_bytes is not None and len(raw) > max_bytes:
        raise ValueError("计算缓存超过读取上限")
    wrapper = decode_json(raw)
    if not isinstance(wrapper, dict) or not isinstance(wrapper.get("payload"), str):
        raise ValueError("计算缓存载荷格式无效")
    encoded = wrapper["payload"].encode("utf-8")
    if hashlib.sha256(encoded).hexdigest() != wrapper.get("sha256"):
        raise ValueError("计算缓存内容与摘要不一致")
    value = decode_json(encoded)
    if not isinstance(value, dict):
        raise ValueError("计算缓存缺少结果对象")
    return value


def read_calculation(path: Path, key: str, *, code, frequency, cutoff, price_basis, market, fingerprint=None):
    try:
        value = read_cache_payload(path)
        if value.get("schema") != "screening-structure-v2" or value["key"] != key:
            return None
        from chanlun.core import STRUCTURE_ENGINE
        snapshot = value["snapshot"]
        if (not isinstance(snapshot, dict) or not isinstance(snapshot.get("levels"), list)
                or snapshot.get("analysis_scope") != "native_centers" or snapshot.get("source_engine") != STRUCTURE_ENGINE
                or snapshot.get("symbol") != code or snapshot.get("source_frequency") != frequency
                or snapshot.get("source_closed_at") != cutoff or snapshot.get("source_market") != market
                or not isinstance(snapshot.get("price_basis_revision"), str)
                or not snapshot["price_basis_revision"]
                or price_basis is not None and snapshot["price_basis_revision"] != price_basis):
            return None
        for identity, checks in value["reviewed"].items():
            required = ("cold_rebuild", "closed_bar_replay") if identity.startswith(("consolidation-preview:", "point-preview:")) else REPLAY_CHECKS
            if not all(checks.get(k) is True for k in required):
                return None
        source = value.get("source_input")
        if source:
            if (source["code"] != code or source["frequency"] != frequency
                    or fingerprint is not None and source["fingerprint"] != fingerprint):
                return None
            original = (path.parent / source["file"]).resolve()
            if not original.is_relative_to((path.parent / "inputs").resolve()):
                return None
            if hashlib.sha256(original.read_bytes()).hexdigest() != source["sha256"]:
                return None
        return value
    except (OSError, EOFError, UnicodeError, ValueError, KeyError, TypeError, AttributeError, zlib.error):
        return None


def read_append_proofs(path, frame, code, frequency, revision, *, contract_revision=None):
    """核对旧输入的完整前缀和版本后复用确认证明，当前点位仍须重新审核有效期。"""
    try:
        value = read_cache_payload(path)
        source=value.get('source_input') or {}
        count=source.get('bars')
        revision_matches=(value.get('calculation_revision')==revision or contract_revision is not None
                          and value.get('calculation_contract_revision')==contract_revision)
        if (value.get('schema') not in {'screening-structure-v2', 'screening-rolling-proofs-v1'} or not revision_matches or type(count) is not int or not 0<count<len(frame)
                or source.get('code')!=code or source.get('frequency')!=frequency):
            return {}
        if value.get('schema') == 'screening-rolling-proofs-v1' and value.get('window_start') != int(frame.date.iloc[0].timestamp()):
            return {}
        original=(path.parent/source['file']).resolve()
        if original.parent!=(path.parent/'inputs').resolve() or hashlib.sha256(original.read_bytes()).hexdigest()!=source['sha256']:
            return {}
        if input_fingerprint(frame.iloc[:count],code,frequency)!=source['fingerprint']:
            return {}
        return {key:dict(checks) for key,checks in value['reviewed'].items()
                if not key.startswith(('consolidation-preview:', 'point-preview:')) and all(checks.get(k) is True for k in REPLAY_CHECKS)}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,EOFError,zlib.error):
        return {}


def _save_source_input(path, frame, code, frequency):
    """保持每个缓存计算的精确输入，即使没有信号。

    不可变输入文件通过其指纹/内容哈希共享。被input_fingerprint排除的诊断检查也排除在这些回放文件之外。绝不应静默替换现有快照的输入。
    """
    folder=path.parent/'inputs'
    folder.mkdir(parents=True,exist_ok=True)
    data=frame.copy(deep=False)
    data.attrs={k:v for k,v in frame.attrs.items()
                if not k.startswith('_screening_') and k not in {'qmt_history_read_mode','screening_suspensions'}}
    fingerprint=input_fingerprint(data,code,frequency)
    temporary=folder/f'.input.{os.getpid()}.{uuid4().hex}.tmp'
    try:
        data.to_parquet(temporary,index=False)
        restored=pd.read_parquet(temporary)
        if input_fingerprint(restored,code,frequency)!=fingerprint:
            raise OSError('Calculation input did not survive the replay-file round trip')
        checksum=hashlib.sha256(temporary.read_bytes()).hexdigest()
        original=folder/f'{fingerprint}.{checksum[:16]}.parquet'
        if original.exists() and hashlib.sha256(original.read_bytes()).hexdigest()==checksum:
            temporary.unlink()
        else:
            os.replace(temporary,original)
        os.utime(original,None)  # 保护已复用的输入直到其新引用被发布。
        return {'file':original.relative_to(path.parent).as_posix(),'sha256':checksum,
                'fingerprint':fingerprint,'bars':len(data),'code':code,'frequency':frequency}
    finally:
        temporary.unlink(missing_ok=True)


def write_calculation(path: Path, key: str, row: dict, snapshot, reviewed, *, source_frame=None, calculation_revision=None,
                      selection=None, contract_revision=None):
    # 未解析的数据或结构回放失败必须进行另一次冷检查。
    if row.get("data_errors") or any(row["reason_counts"].get(reason) for reason in (
        "DATA_GAPS", "DEPENDENCY_MISSING", "CALENDAR_COVERAGE_UNKNOWN",
        "CONFIRMATION_REPLAY_FAILED", "CONFIRMATION_TIME_MISMATCH", "REBUILD_MISMATCH",
    )):
        return
    payload={"schema": "screening-structure-v2", "key": key,
             "snapshot": snapshot, "reviewed": reviewed}
    if selection is not None:
        payload['selection'] = selection
    if calculation_revision is not None:
        payload['calculation_revision']=calculation_revision
    if contract_revision is not None:
        payload['calculation_contract_revision']=contract_revision
    if source_frame is not None:
        payload['source_input']=_save_source_input(
            path,source_frame,snapshot.get('symbol',row.get('code')),
            snapshot.get('source_frequency',row.get('frequency')),
        )
    _write_calculation_payload(path,payload)


def refresh_runtime_revision(path,cached,revision,contract_revision):
    if cached.get('calculation_revision')==revision:
        return cached
    if cached.get('calculation_contract_revision')!=contract_revision:
        raise ValueError('Unverified calculation contract cannot be relabelled')
    current={**cached,'calculation_revision':revision}
    _write_calculation_payload(path,current)
    return current


def _write_calculation_payload(path,payload):
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    wrapper = {"payload": raw, "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest()}
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".{os.getpid()}.{uuid4().hex}.tmp")
    try:
        temp.write_bytes(gzip.compress(msgspec.json.encode(wrapper), compresslevel=3, mtime=0))
        written = temp.stat()
        os.replace(temp, path)
        published = path.stat()
        # 若另一个写者已经发布新版，旧写者不能替它登记输入文件。
        if written.st_ino and os.path.samestat(written, published):
            save_reference(path, payload.get("source_input"), version=file_version(published))
    finally:
        temp.unlink(missing_ok=True)


_TRANSIENT = frozenset({
    "code", "market", "name", "frequency", "bars", "source_closed_at",
    "data_errors", "data_quality", "processing_timeline", "timings_ms",
    "evidence", "calculation_reused", "structure_calculation", "replays_reused",
    "selection_reused", "consolidation_checked", "consolidation_error",
    'closing_bar_refresh',
    'history_refresh',
    'period_timings_ms',
    'diagnostic_sample',
})


def selection_key(settings, context, quality):
    from chanlun.screening import SELECTION_POLICY_VERSION

    # 未知设置仍具有重要意义。仅排除执行和标的范围设置；上下文已锁定此符号、周期和日历。
    policy = {k: v for k, v in settings.items()
              if k not in {"workers", "scope", "codes", "symbols", "frequencies", "watch_groups"}}
    try:
        value = json.dumps({"selection_version": SELECTION_POLICY_VERSION, "policy": policy, "context": {k:v for k,v in context.items() if k != '_screening_tail_prepared'}, "quality": quality},
                           sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(value.encode()).hexdigest()


def saved_selection(row, key):
    if key is None or row.get("data_errors") or row.get("error"):
        return None
    return {"schema": "screening-selection-v1", "key": key,
            "needs_evidence": bool(row.get("evidence")),
            "row": {k: v for k, v in row.items() if k not in _TRANSIENT}}


def read_selection(calculation, key):
    # 包裹的计算已验证了整个数据载荷和原始输入，并匹配了当前完整输入的哈希值。
    value = calculation.get("selection") if calculation and key is not None else None
    if (not isinstance(value, dict) or value.get("schema") != "screening-selection-v1"
            or value.get("key") != key or type(value.get("needs_evidence")) is not bool
            or not isinstance(value.get("row"), dict)):
        return None
    row = value["row"]
    if (set(row) & _TRANSIENT or row.get("error")
            or any(not isinstance(row.get(k), list) for k in ("selected", "observations", "recent_rejections"))
            or not isinstance(row.get("reason_counts"), dict)):
        return None
    return deepcopy(value)
