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

SCHEMA = 'chanlun-state-snapshot-v1'
MAX_BYTES = 256 * 1024 * 1024


def write_json(path: Path, value, *, durable=False) -> None:
    """完整写入同目录的独立临时文件，再原子替换共享状态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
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


def compact_state(value):
    # 用 JSON 编码一次保留原始类型和整数精度，并拒绝非有限数值。
    packed=json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')
    if len(packed)<65536 or len(packed)>MAX_BYTES:
        return value
    from pyarrow import compress
    return {'schema':SCHEMA,'codec':'json-zstd','bytes':len(packed),'sha256':hashlib.sha256(packed).hexdigest(),
            'payload':base64.b64encode(compress(packed,codec='zstd',asbytes=True)).decode('ascii')}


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
        result=json.loads(raw)
        if not isinstance(result,dict):
            raise ValueError('State snapshot must contain an object')
        return result
    except (OSError,TypeError,ValueError,KeyError,UnicodeError) as exc:
        raise ValueError('Unreadable state snapshot') from exc


def read_state_json(path):
    """读取已发布的快照，遇到 Windows 原子替换造成的短暂占用时重试。"""
    for attempt in range(15):
        try:
            return expand_state(json.loads(Path(path).read_text(encoding='utf-8')))
        except PermissionError:
            if attempt == 14:
                raise
            time.sleep(min(0.05 * 2 ** attempt, 0.5))
