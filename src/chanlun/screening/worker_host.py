"""在私有监听任务目录下管理一个可复用的 Windows 工作进程池。"""
from pathlib import Path
import os
import re
import time

from chanlun.persistence.file_lock import interprocess_file_lock, InterprocessLockTimeout
from chanlun.screening.runner import run_screening
from chanlun.screening.calculation_revision import source_revision
from chanlun.persistence.state_snapshot import write_json
from .worker_pool import ReusableWorkerPool
from .compute_capacity import idle_worker_limit
from .worker_lifetime import process_identity
from chanlun.persistence.state_snapshot import read_state_json

SCHEMA = 'monitor-worker-runtime-v1'
HOST_FILE = 'worker_host.json'
HOST_LOCK = 'worker_host.lock'
DISPATCH_LOCK = 'worker_dispatch.lock'
STOP_FILE = 'worker_stop.json'
IDLE_SECONDS = 35 * 60
IDLE_REVISION_SECONDS = 5


def read_optional(path):
    try:
        return read_state_json(path)
    except FileNotFoundError:
        return None


def pending_run(root):
    latest = read_optional(root/'latest.json')
    if latest is None:
        return None
    identity = latest.get('run_id')
    if not isinstance(identity, str) or not re.fullmatch(r'[0-9a-f]{32}', identity):
        raise ValueError('Invalid monitor run identity')
    directory = root/identity
    if directory.is_symlink() or directory.resolve().parent != root.resolve():
        raise ValueError('Monitor run directory escaped its owner')
    state = read_optional(directory/'status.json')
    if state is None or state.get('run_id') != identity:
        raise ValueError('Monitor run state does not match its directory')
    if state.get('status') != 'starting':
        return None
    request = read_optional(directory/'request.json')
    if request is None or request.get('run_id') != identity:
        raise ValueError('Monitor run request does not match its directory')
    return directory, request


def serve(root, generation, *, idle_seconds=IDLE_SECONDS, poll_seconds=0.5,
          revision_reader=source_revision, pool_factory=ReusableWorkerPool, run=run_screening):
    if os.name != 'nt':
        raise RuntimeError('Reusable monitor workers require Windows process lifetime protection')
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    revision = revision_reader()
    try:
        with interprocess_file_lock(root/HOST_LOCK, timeout_seconds=30):
            identity = process_identity(os.getpid())
            if identity['alive'] is not True or not identity['birth']:
                raise RuntimeError('Cannot establish the monitor coordinator process identity')
            process_birth = identity['birth']
            pool = pool_factory(revision)
            last_work = time.monotonic()
            next_revision_check = last_work + IDLE_REVISION_SECONDS
            last_budget = None
            next_reclaim = last_work
            last_heartbeat = 0.0

            def publish(status, run_id=None, *, force=False):
                nonlocal last_heartbeat
                tick = time.monotonic()
                if not force and tick-last_heartbeat < 1:
                    return
                write_json(root/HOST_FILE, {
                    'schema': SCHEMA, 'pid': os.getpid(), 'process_birth': process_birth, 'generation': generation,
                    'source_revision': revision, 'status': status, 'run_id': run_id,
                    'updated_at': time.time(), 'monotonic_at': tick, **pool.snapshot(),
                })
                last_heartbeat = tick

            try:
                publish('idle', force=True)
                while True:
                    keep = None
                    # 空闲检查不占用分发锁。接单时仍须在锁内即时核验，不能依赖上次轮询。
                    retired = False
                    if time.monotonic() >= next_revision_check:
                        retired = revision_reader() != revision
                        next_revision_check = time.monotonic() + IDLE_REVISION_SECONDS
                    if last_budget and pool.slots and time.monotonic() >= next_reclaim:
                        keep = idle_worker_limit(last_budget)
                        next_reclaim = time.monotonic() + 1
                    with interprocess_file_lock(root/DISPATCH_LOCK, timeout_seconds=15):
                        if retired or read_optional(root/STOP_FILE) is not None:
                            publish('stopping', force=True)
                            break
                        candidate = pending_run(root)
                        if candidate is None and time.monotonic() - last_work >= idle_seconds:
                            publish('stopping', force=True)
                            break
                        if candidate is not None:
                            directory, request = candidate
                            if request.get('worker_runtime') != {
                                'schema': SCHEMA, 'generation': generation, 'source_revision': revision,
                            } or revision_reader() != revision:
                                publish('stopping', force=True)
                                break
                            next_revision_check = time.monotonic() + IDLE_REVISION_SECONDS
                            if pool.busy:
                                raise RuntimeError('Monitor coordinator still owns an active worker batch')
                            if pool.closed:
                                # 失败的释放不是空闲可重用的池。
                                # 在替换之前，先收获所有之前的子节点。
                                pool.close()
                                pool = pool_factory(revision)
                            # 调度器在释放此同一锁之前发布所有者。准备好的主机是唯一的写入者。
                            initial = read_optional(directory/'status.json')
                            write_json(directory/'status.json', {**initial, 'worker_pid': os.getpid(),
                                                                'worker_process_birth': process_birth,
                                                                'updated_at': time.time()})
                            publish('running', directory.name, force=True)
                    if candidate is None:
                        if keep is not None:
                            pool.release_one_idle(keep)
                        publish('idle')
                        time.sleep(poll_seconds)
                        continue
                    run(directory, worker_pool=pool, pinned_revision=revision,
                        heartbeat=lambda run_id=directory.name: publish('running', run_id))
                    last_work = time.monotonic()
                    publish('idle', force=True)
                    from .source_prefetch import run_idle_prefetch
                    run_idle_prefetch(root, directory, request, pool, revision, generation,
                                      revision_reader=revision_reader)
                    last_budget = request.get('compute_budget')
                    next_reclaim = last_work + 2
            finally:
                try:
                    pool.close()
                finally:
                    publish('stopped', force=True)
    except InterprocessLockTimeout:
        # 该目录仍然由某个现有的协调器管理着。请不要运行第二个池，也不要将当前由该协调器管理的批次标记为失败。
        return


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--generation', required=True)
    args = parser.parse_args()
    serve(args.root, args.generation)
