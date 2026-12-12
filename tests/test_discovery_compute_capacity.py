from contextlib import ExitStack
import multiprocessing
import time
from uuid import uuid4

from chanlun import config
from chanlun.screening import compute_capacity as capacity


def probe_slot(data_path, request, directory, pipe):
    config.get_data_path = lambda: data_path
    capacity.cpu_capacity = lambda: 4
    pipe.send('ready')
    pipe.recv()
    try:
        with capacity.compute_slot(request, directory):
            pipe.send('admitted')
    except RuntimeError:
        pipe.send('cancelled')
    finally:
        pipe.close()


def test_discovery_shares_one_os_slot_with_its_scheduled_run(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'get_data_path', lambda: tmp_path)
    monkeypatch.setattr(capacity, 'cpu_capacity', lambda: 4)
    monkeypatch.setattr(capacity, 'memory_status', lambda: None)
    budget = capacity.budget_request()
    daily = {'run_id': 'a' * 32, 'compute_budget': budget}
    discovery = {'intraday_discovery': True, 'concurrent_screening_run': daily['run_id'], 'compute_budget': budget}
    monitor = {'worker_runtime': {}, 'compute_budget': budget}
    capacity.publish_monitor_demand(budget, demand=1, holding_demand=1, expires_in=60)

    def acquire(request, expected):
        directory = tmp_path / uuid4().hex
        directory.mkdir()
        ctx = multiprocessing.get_context('spawn')
        reader, writer = ctx.Pipe()
        child = ctx.Process(target=probe_slot, args=(tmp_path, request, directory, writer))
        child.start()
        writer.close()
        try:
            assert reader.poll(10) and reader.recv() == 'ready'
            capacity.update_resource_budget(budget, screening_run=daily['run_id'])
            capacity.update_resource_budget(budget, monitor=True, discovery_for=daily['run_id'])
            reader.send('probe')
            if not reader.poll(2 if expected else .25):
                (directory / 'cancel').touch()
            assert reader.poll(5) and reader.recv() == ('admitted' if expected else 'cancelled')
        finally:
            (directory / 'cancel').touch()
            child.join(5)
            if child.is_alive():
                child.terminate()
                child.join()
            reader.close()
        assert child.exitcode == 0

    pressure = capacity.update_resource_budget(budget, screening_run=daily['run_id'])
    assert capacity.task_capacity(daily, pressure) == 3
    assert capacity.task_capacity(discovery, pressure) == 1
    assert capacity.task_capacity({'intraday_discovery': True}, pressure) == 0
    pressure = capacity.update_resource_budget(budget, monitor=True, discovery_for=daily['run_id'])
    assert capacity.task_capacity(daily, pressure) == 2
    with ExitStack() as stack:
        stack.enter_context(capacity.compute_slot(monitor, tmp_path))
        stack.enter_context(capacity.compute_slot(daily, tmp_path))
        with capacity.compute_slot(daily, tmp_path):
            acquire(daily, False)
            acquire(discovery, True)
        with capacity.compute_slot(discovery, tmp_path):
            acquire(discovery, False)
            acquire(daily, True)

    replacement = capacity.update_resource_budget(budget, screening_run='b' * 32)
    assert replacement['discovery_until'] == 0
    assert capacity.task_capacity(discovery, replacement) == 0


def test_discovery_requires_capacity_after_holdings_and_daily_reservations():
    daily = {'run_id': 'a' * 32}
    discovery = {'intraday_discovery': True, 'concurrent_screening_run': daily['run_id']}
    now = time.time()
    pressure = {'limit': 3, 'monitor_demand': 2, 'monitor_reserved': 1, 'screening_capacity': 2,
                'background_run': daily['run_id'], 'background_until': now + 10, 'discovery_until': now + 10}
    assert capacity.task_capacity(discovery, pressure) == 0
    assert capacity.task_capacity(daily, pressure) == 2
    assert capacity.task_capacity(discovery, {**pressure, 'limit': 0}) == 0
    assert capacity.task_capacity(discovery, {**pressure, 'limit': 1, 'monitor_demand': 0}) == 0
    assert capacity.task_capacity(discovery, {**pressure, 'monitor_demand': 1}) == 1
    assert capacity.task_capacity(discovery, {**pressure, 'monitor_demand': 1, 'background_until': now - 1}) == 0
    assert capacity.task_capacity(daily, {**pressure, 'monitor_demand': 1, 'discovery_until': now - 1}) == 2
