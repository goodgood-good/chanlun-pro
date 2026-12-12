"""用经过校验的小消息和文件在工作进程之间传递任务、结果和限时交接请求。"""

from __future__ import annotations

import hashlib
import json
import math
import pickle
import re
import time
import zlib
from copy import deepcopy
from multiprocessing.connection import BUFSIZE
from pathlib import Path

from chanlun.persistence.state_snapshot import read_state_json


SCHEMA = 'screening-worker-inputs-v1'
TIMING_SCOPE = 'screening-period-task-v1'
MAX_CONTROL_BYTES = min(4096, BUFSIZE // 2)
MAX_INLINE_BYTES = 64 * 1024


def bounded_message(value):
    # 每个工作进程中的未处理消息可舒适地放入管道中。
    # 较大的日历数组和结果通过文件传递，此通道只承载短消息。
    if len(pickle.dumps(value)) > MAX_CONTROL_BYTES:
        raise ValueError('Worker control message exceeds its bounded size')
    return value


def _store(directory, prefix, value):
    from chanlun.persistence.state_snapshot import write_json
    directory = Path(directory).resolve()
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
    digest = hashlib.sha256(raw).hexdigest()
    path = directory/f'{prefix}.{digest}.json'
    if not path.exists():
        write_json(path, value)
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError('Immutable worker transport file changed')
    return {'file': str(path), 'sha256': digest}


def _read(reference, directory, prefix):
    digest = reference.get('sha256')
    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('Invalid worker transport digest')
    path = Path(reference['file'])
    expected = Path(directory).resolve()/f'{prefix}.{digest}.json'
    if path.is_symlink() or path.resolve() != expected:
        raise ValueError('Worker transport file escaped its task directory')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Worker transport checksum mismatch')
    return json.loads(raw), path


def store_job(stocks, settings, contexts, run_dir, revision, request):
    directory = str(Path(run_dir).resolve())
    return _store(directory, 'worker_inputs', {'schema': SCHEMA, 'run_dir': directory,
                  'revision': revision, 'stocks': stocks, 'settings': settings,
                  'contexts': contexts, 'request': request})


class JobInputReader:
    def __init__(self):
        self.key = None
        self.value = None

    def load(self, message):
        reference = message['inputs']
        key = (reference['file'], reference['sha256'], message['revision'])
        if key != self.key:
            directory = Path(reference['file']).parent
            value, _ = _read(reference, directory, 'worker_inputs')
            if (value.get('schema') != SCHEMA or value.get('revision') != message['revision']
                    or value.get('run_dir') != str(directory.resolve())):
                raise ValueError('Worker inputs belong to another run or revision')
            self.value, self.key = value, key
        index = message['index']
        if type(index) is not int or not 0 <= index < len(self.value['stocks']):
            raise ValueError('Worker symbol index is invalid')
        return {**self.value, 'ticket': message['ticket'], 'stock': self.value['stocks'][index]}


def store_reply(task, result, *, prefer_inline=False):
    ticket = task['ticket']
    if not re.fullmatch(r'[a-f0-9]{32}_\d+', ticket):
        raise ValueError('Invalid worker reply ticket')
    if prefer_inline:
        raw = json.dumps(result, ensure_ascii=False, allow_nan=False).encode('utf-8')
        if len(raw) <= MAX_INLINE_BYTES:
            message = {'ticket':ticket, 'result_inline':{
                'schema':'screening-inline-result-v1', 'bytes':len(raw),
                'sha256':hashlib.sha256(raw).hexdigest(), 'data':zlib.compress(raw, level=1)}}
            try:
                return bounded_message(message)
            except ValueError:
                pass  # 大型回复保留认证文件协议。
    reference = _store(task['run_dir'], f'worker_reply.{ticket}', result)
    return bounded_message({'ticket': ticket, 'result_file': reference})


def read_reply(message, ticket, run_dir):
    if not isinstance(message, dict) or message.get('ticket') != ticket:
        raise ValueError('Worker response belongs to another task')
    if 'result_inline' in message:
        if set(message) != {'ticket','result_inline'}:
            raise ValueError('Ambiguous inline worker response')
        value = message['result_inline']
        if (not isinstance(value, dict) or set(value) != {'schema','bytes','sha256','data'}
                or value['schema'] != 'screening-inline-result-v1'
                or type(value['bytes']) is not int or not 0 <= value['bytes'] <= MAX_INLINE_BYTES
                or not isinstance(value['data'], bytes)):
            raise ValueError('Invalid inline worker response')
        bounded_message(message)
        try:
            decoder = zlib.decompressobj()
            raw = decoder.decompress(value['data'], value['bytes'] + 1)
            if (len(raw) != value['bytes'] or not decoder.eof or decoder.unconsumed_tail or decoder.unused_data
                    or hashlib.sha256(raw).hexdigest() != value['sha256']):
                raise ValueError('Inline worker response checksum mismatch')
            return json.loads(raw)
        except (zlib.error, UnicodeError) as exc:
            raise ValueError('Damaged inline worker response') from exc
    value, _ = _read(message['result_file'], run_dir, f'worker_reply.{ticket}')
    return value


def discard_reply(message, ticket, run_dir):
    """尽力在接收后进行清理；从不撤销有效结果。

    在重试之前，请重新检查目录和文件字节数，因为文件可能在某个scanner/indexer持有期间被替换了。运行保留功能可以处理任何剩余的问题。
    """
    try:
        if isinstance(message, dict) and 'result_inline' in message:
            read_reply(message, ticket, run_dir)
            return True
        if not isinstance(message, dict) or message.get('ticket') != ticket:
            return False
        _, path = _read(message['result_file'], run_dir, f'worker_reply.{ticket}')
        path.unlink(missing_ok=True)
        return True
    except FileNotFoundError:
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


HANDOFF_FILE = 'priority_handoff.json'
HANDOFF_SCHEMA = 'monitor-priority-handoff-v1'
MAX_GRACE_SECONDS = .25


def read_handoff(directory, request, revision):
    directory = Path(directory)
    path = directory / HANDOFF_FILE
    if not path.exists():
        return None
    value = read_state_json(path)
    runtime = request.get('worker_runtime') or {}
    control = value.get('control') if isinstance(value, dict) else None
    if (not isinstance(value, dict)
            or set(value) != {'schema', 'run_id', 'source_revision', 'generation', 'requested_at', 'control'}
            or value['schema'] != HANDOFF_SCHEMA or value['run_id'] != directory.name
            or value['run_id'] != request.get('run_id')
            or value['source_revision'] != revision or runtime.get('source_revision') != revision
            or not value['generation'] or value['generation'] != runtime.get('generation')
            or runtime.get('schema') != 'monitor-worker-runtime-v1'
            or type(value['requested_at']) not in (int, float) or not math.isfinite(value['requested_at'])
            or not 0 < value['requested_at'] <= time.time()
            or not isinstance(control, dict) or control.get('enabled') is not True
            or control.get('schema') != 'monitor-source-prefetch-v1'
            or control.get('generation') != value['generation']
            or read_state_json(directory.parent / 'source_prefetch_control.json') != control
            or read_state_json(directory.parent / 'latest.json') != {'run_id': directory.name}):
        raise ValueError('Priority handoff does not belong to the current monitor owner')
    return value


def publish_handoff(directory, request, control):
    from chanlun.persistence.state_snapshot import write_json
    directory = Path(directory)
    runtime = request.get('worker_runtime') or {}
    if (not isinstance(control, dict) or control.get('enabled') is not True
            or control.get('generation') != runtime.get('generation')
            or read_state_json(directory.parent / 'source_prefetch_control.json') != control):
        raise ValueError('Priority handoff control is not durably published')
    existing = read_handoff(directory, request, runtime.get('source_revision'))
    if existing is not None:
        return existing  # 重复轮询不能延长短期宽限期。
    value = {'schema': HANDOFF_SCHEMA, 'run_id': directory.name,
             'source_revision': runtime['source_revision'], 'generation': runtime['generation'],
             'requested_at': time.time(), 'control': deepcopy(control)}
    write_json(directory / HANDOFF_FILE, value, durable=True)
    return read_handoff(directory, request, runtime['source_revision'])
