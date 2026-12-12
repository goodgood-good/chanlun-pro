from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from chanlun.screening import compute_capacity, source_prefetch, worker_host, worker_pool


def test_idle_limit_uses_fresh_memory_and_never_writes_a_compute_lease(tmp_path, monkeypatch):
    gib = compute_capacity.GIB
    mib = gib // 1024
    budget = {'limit': 16}
    memory = {'reserve': 2 * gib, 'available': 1966 * mib}
    monkeypatch.setattr(compute_capacity, 'memory_status', lambda: memory)
    monkeypatch.setattr(compute_capacity, '_budget_root', lambda _: tmp_path)
    monkeypatch.setattr(compute_capacity, '_resource_read', lambda *args: {'limit': 1, 'changed_at': 0})
    assert compute_capacity.idle_worker_limit(budget) == 1
    memory['available'] = 2181 * mib
    assert compute_capacity.idle_worker_limit(budget) == 1
    memory['available'] = 2560 * mib
    assert compute_capacity.idle_worker_limit(budget) is None
    memory['available'] = 400 * mib
    assert compute_capacity.idle_worker_limit(budget) == 0
    assert not list(tmp_path.iterdir())


def test_idle_pool_retires_one_child_preferring_hot_holdings(monkeypatch):
    monkeypatch.setattr(worker_pool, 'WindowsWorkerJob', lambda: None)
    pool = worker_pool.ReusableWorkerPool('r')
    pool.slots = [{'affinity_id': str(i), 'stock': None} for i in range(4)]
    pool._affinity.update({'holding-old': ('0', True, 2), 'holding-new': ('1', True, 8),
                           'ordinary': ('2', False, 9)})
    monkeypatch.setattr(pool, '_discard', pool._forget)
    pool.busy = True
    pool.release_one_idle(0)
    pool.busy = False
    with pool._batch_lock:
        pool.release_one_idle(0)
    pool.slots[-1]['stock'] = {'code': 'SH.600000'}
    pool.release_one_idle(0)
    assert len(pool.slots) == 4
    pool.slots[-1]['stock'] = None
    pool.release_one_idle(1)
    assert len(pool.slots) == 3
    pool.release_one_idle(1)
    assert [s['affinity_id'] for s in pool.slots] == ['0', '1']
    pool.release_one_idle(1)
    pool.release_one_idle(1)
    assert [s['affinity_id'] for s in pool.slots] == ['1']
    pool.release_one_idle(0)
    assert pool.slots == []


def test_idle_host_samples_then_gives_new_runs_priority(tmp_path, monkeypatch):
    clock = [0.0]
    def sleep(delay):
        clock[0] += delay

    monkeypatch.setattr(worker_host, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(worker_host, 'os', SimpleNamespace(name='nt', getpid=lambda: 123))
    monkeypatch.setattr(worker_host, 'process_identity', lambda _: {'alive': True, 'birth': 'test'})
    monkeypatch.setattr(source_prefetch, 'run_idle_prefetch', lambda *args, **kwargs: None)
    active_locks = set()

    @contextmanager
    def lock(path, **kwargs):
        active_locks.add(path.name)
        try:
            yield
        finally:
            active_locks.remove(path.name)

    monkeypatch.setattr(worker_host, 'interprocess_file_lock', lock)
    observations, releases, launched = [], [], []
    pool = SimpleNamespace(slots=list(range(5)), busy=False, closed=False, snapshot=lambda: {}, close=lambda: None)
    def sample(budget):
        assert worker_host.DISPATCH_LOCK not in active_locks
        observations.append(clock[0])
        return None if clock[0] == 4 else 1

    def release(keep):
        assert worker_host.DISPATCH_LOCK not in active_locks
        releases.append(clock[0])
        pool.slots.pop()

    monkeypatch.setattr(worker_host, 'idle_worker_limit', sample, raising=False)
    pool.release_one_idle = release
    def pending(root):
        when = clock[0]
        if when not in (0, 5) or when in launched:
            return None
        return root / str(int(when)), {'compute_budget': {'limit': 16}, 'worker_runtime': {
            'schema': worker_host.SCHEMA, 'generation': 'g', 'source_revision': 'r'}}

    monkeypatch.setattr(worker_host, 'pending_run', pending)
    monkeypatch.setattr(worker_host, 'read_optional', lambda path:
                        ({} if clock[0] >= 6 else None) if path.name == worker_host.STOP_FILE else {})
    monkeypatch.setattr(worker_host, 'write_json', lambda *args, **kwargs: None)
    revisions = []

    def revision():
        revisions.append((clock[0], worker_host.DISPATCH_LOCK in active_locks))
        return 'r'

    worker_host.serve(tmp_path, 'g', poll_seconds=.5, revision_reader=revision, pool_factory=lambda _: pool,
                      run=lambda *args, **kwargs: launched.append(clock[0]))
    assert observations == [2, 3, 4, 5]
    assert releases == [2, 3]
    assert launched == [0, 5]
    assert [stamp for stamp, locked in revisions if locked] == launched
    assert [stamp for stamp, locked in revisions if not locked] == [0, 5]


def test_changed_source_rejects_work_before_next_idle_check(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_host, 'os', SimpleNamespace(name='nt', getpid=lambda: 123))
    monkeypatch.setattr(worker_host, 'process_identity', lambda _: {'alive': True, 'birth': 'test'})
    monkeypatch.setattr(worker_host, 'interprocess_file_lock', lambda *a, **kw: nullcontext())
    monkeypatch.setattr(worker_host, 'read_optional', lambda path: None)
    request = {'worker_runtime': {'schema': worker_host.SCHEMA, 'generation': 'g', 'source_revision': 'r'}}
    monkeypatch.setattr(worker_host, 'pending_run', lambda root: (root / 'run', request))
    statuses = []
    monkeypatch.setattr(worker_host, 'write_json', lambda path, value: statuses.append(value['status']))
    pool = SimpleNamespace(slots=[], snapshot=lambda: {}, close=lambda: None)
    revisions = iter(('r', 'changed'))
    worker_host.serve(tmp_path, 'g', revision_reader=lambda: next(revisions), pool_factory=lambda _: pool,
                      run=lambda *args, **kw: pytest.fail('旧版本不得接单'))
    assert statuses == ['idle', 'stopping', 'stopped']
