"""压缩较大的 JSON 状态快照并校验摘要，同时兼容旧版普通 JSON。

调用者仍原子性提交两个独立文件。编码每次提交发生一次；没有异步缓冲区可以暴露未提交的事件。
"""
import base64
import hashlib
import os
from uuid import uuid4
import json
from pathlib import Path
import time

import msgspec

SCHEMA = 'chanlun-state-snapshot-v1'
MAX_BYTES = 256 * 1024 * 1024


def decode_json(raw):
    """保留普通 Python 值和大整数，旧文件的特殊字面量或编码交给原解析器。"""
    try:
        return msgspec.json.decode(raw)
    except (msgspec.DecodeError, UnicodeError, RecursionError):
        return json.loads(raw)


def json_bytes(value):
    """传输和持久化共用同一份 UTF-8 表示，拒绝非有限数值。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")


def write_json(path: Path, value, *, durable=False) -> None:
    write_snapshot_bytes(path, json_bytes(value), durable=durable)


def write_snapshot_bytes(path: Path, raw: bytes, *, durable=False) -> None:
    """完整写入同目录的独立临时文件，再原子替换共享状态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("wb") as stream:
            stream.write(raw)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        for attempt in range(20):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(min(0.025 * 2 ** attempt, 0.4))
    finally:
        temporary.unlink(missing_ok=True)


def compact_state(value, *, encoded=False):
    """小状态沿用普通 JSON，大状态压缩并记录未压缩内容的长度和摘要。"""
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if not 65536 <= len(raw) <= MAX_BYTES:
        return raw if encoded else value
    from pyarrow import compress

    envelope = {
        "schema": SCHEMA, "codec": "json-zstd", "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "payload": base64.b64encode(compress(raw, codec="zstd", asbytes=True)).decode("ascii"),
    }
    return json_bytes(envelope) if encoded else envelope


def write_state_copies(root: Path, value):
    """主文件和备份使用同一份冻结字节，分别刷盘并原子替换。"""
    raw = compact_state(value, encoded=True)
    for name in ("state.json", "state.backup.json"):
        write_snapshot_bytes(root / name, raw, durable=True)


def expand_state(value):
    if not isinstance(value,dict) or value.get('schema')!=SCHEMA:
        return value
    try:
        if (set(value)!={'schema','codec','bytes','sha256','payload'} or value['codec']!='json-zstd'
                or type(value['bytes']) is not int
                or not 0<value['bytes']<=MAX_BYTES or not isinstance(value['sha256'],str)):
            raise ValueError('Invalid state snapshot envelope')
        packed=base64.b64decode(value['payload'],validate=True)
        from pyarrow import decompress
        raw=decompress(packed,decompressed_size=value['bytes'],codec='zstd',asbytes=True)
        if len(raw)!=value['bytes'] or hashlib.sha256(raw).hexdigest()!=value['sha256']:
            raise ValueError('State snapshot content differs from its checksum')
        result=decode_json(raw)
        if not isinstance(result,dict):
            raise ValueError('State snapshot must contain an object')
        return result
    except (OSError,TypeError,ValueError,KeyError,UnicodeError) as exc:
        raise ValueError('Unreadable state snapshot') from exc


def read_state_json(path):
    """读取已发布的快照，遇到 Windows 原子替换造成的短暂占用时重试。"""
    for attempt in range(15):
        try:
            return expand_state(decode_json(Path(path).read_bytes()))
        except PermissionError:
            if attempt == 14:
                raise
            time.sleep(min(0.05 * 2 ** attempt, 0.5))
