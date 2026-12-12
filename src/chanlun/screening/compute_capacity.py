"""管理选股与监听共用的进程配额，记录计算所占用的 CPU 与读写量。"""

from __future__ import annotations

import ctypes
import json
import math
import os
import time
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from chanlun.persistence import file_lock as _file_locks
from chanlun.persistence.file_lock import InterprocessLockTimeout, interprocess_file_lock


MAX_WORKERS = 16
GIB = 1024 ** 3
RESOURCE_FILE = 'resource_budget.json'
DEMAND_FILE = 'monitor_demand.json'
MAX_DEMAND_TTL_SECONDS = 60.0
_DEMAND_OWNER = f'{os.getpid()}:{uuid4().hex}'


class MaintenanceDeferred(RuntimeError):
    """可选的下窗口工作让位于一个新激活的全扫描。"""


def role_limits(limit, demand=0, screening_active=False, *, overdue_pressure=False, holding_demand=0):
    """有上限的角色分配；实际槽位共享 OS 锁。"""
    if (type(limit) is not int or not 0 <= limit <= MAX_WORKERS
            or type(demand) is not int or demand < 0 or type(overdue_pressure) is not bool
            or type(holding_demand) is not int or not 0 <= holding_demand <= demand):
        raise ValueError('invalid role capacity')
    # 普通监控保留四分之一；持仓可能使用至一半。
    # 已测量的逾期工作可以借用三个-quarters的时间，同时至少保留一个筛选时段。处于空闲状态的预订将会到期，而正常的共享机制也会重新启动。
    share = max((limit + 3) // 4, min(holding_demand, (limit + 1) // 2))
    if overdue_pressure:
        share = max(share, (3 * limit + 3) // 4)
    reserved = min(demand, share, max(0, limit - 1))
    return {'monitor_capacity': reserved if reserved and screening_active else limit,
            'screening_capacity': limit - reserved,
            'monitor_reserved': reserved}


def _demand_leases(root):
    try:
        data = json.loads((root / DEMAND_FILE).read_text(encoding='utf-8'))
        if data.get('schema') != 'monitor-compute-demand-v1' or not isinstance(data.get('leases'), dict):
            return {}
        # 在文件读取之后，编写者可以在调用者的时间戳与此次读取之间发布内容。这种新的租赁方式并非future/corrupt租赁方式。
        now = time.time()
        return {owner: lease for owner, lease in data['leases'].items()
                if isinstance(owner, str) and 0 < len(owner) <= 128 and isinstance(lease, dict)
                and type(lease.get('demand')) is int and 0 < lease['demand'] <= MAX_WORKERS
                and type(lease.get('overdue_pressure', False)) is bool
                and type(lease.get('holding_demand', 0)) is int
                and 0 <= lease.get('holding_demand', 0) <= lease['demand']
                and all(type(lease.get(key)) in (int, float) and math.isfinite(lease[key])
                        for key in ('updated_at', 'expires_at'))
                and 0 <= now - lease['updated_at']
                and 0 < lease['expires_at'] - lease['updated_at'] <= MAX_DEMAND_TTL_SECONDS
                and now < lease['expires_at']}
    except (OSError, ValueError, AttributeError):
        return {}


def _with_roles(state, root, maximum, now):
    leases = _demand_leases(root)
    demand = max((item['demand'] for item in leases.values()), default=0)
    # 每个拥有者自行限制其需求。低需求的增强拥有者无法通过组合字段来提升无关拥有者的较大普通需求。
    candidates = [role_limits(state['limit'], item['demand'], state.get('background_until', 0) > now,
                             overdue_pressure=item.get('overdue_pressure', False), holding_demand=item.get('holding_demand', 0))
                  for item in leases.values()]
    roles = max(candidates, key=lambda item: item['monitor_reserved']) if candidates else role_limits(state['limit'])
    return {**state, **roles,
            'monitor_demand': demand,
            'demand_expires_at': max((item['expires_at'] for item in leases.values()), default=0),
            'maximum': maximum}


def publish_monitor_demand(budget, *, demand, expires_in=12.0, owner=None, overdue_pressure=False, holding_demand=0):
    """续签某个调度器的短期租约；只有该所有者才能释放资源。

    该failed/exited调度器在预约期限到期后会自动失去其预约资格。
    此处只登记计算需求，不启动工作进程，也不占用计算名额。
    """
    root = _budget_root(budget)
    if (type(demand) is not int or demand < 0
            or type(expires_in) not in (int, float) or not math.isfinite(expires_in)
            or not 0 < expires_in <= MAX_DEMAND_TTL_SECONDS or type(overdue_pressure) is not bool
            or type(holding_demand) is not int or not 0 <= holding_demand <= demand):
        raise ValueError('invalid monitor demand lease')
    owner = _DEMAND_OWNER if owner is None else owner
    if not isinstance(owner, str) or not 0 < len(owner) <= 128:
        raise ValueError('invalid monitor demand owner')
    with interprocess_file_lock(root / 'monitor_demand.lock', timeout_seconds=.25, poll_seconds=.01):
        leases = _demand_leases(root)
        leases.pop(owner, None)
        if demand:
            if len(leases) >= 32:
                raise ValueError('too many active monitor demand owners')
            now = time.time()
            leases[owner] = {'demand': min(demand, budget['limit']), 'updated_at': now,
                             'expires_at': now + expires_in, 'overdue_pressure': overdue_pressure,
                             'holding_demand': min(holding_demand, demand, budget['limit'])}
        temporary = root / f'.monitor-demand.{os.getpid()}.{uuid4().hex}.tmp'
        try:
            temporary.write_text(json.dumps({'schema': 'monitor-compute-demand-v1', 'leases': leases}), encoding='utf-8')
            os.replace(temporary, root / DEMAND_FILE)
        finally:
            temporary.unlink(missing_ok=True)
    return update_resource_budget(budget, monitor=True)


def memory_status():
    """直接查询可用物理内存和可提交内存，无需启动辅助进程。"""
    if os.name != 'nt':
        return None
    class Status(ctypes.Structure):
        _fields_ = [('length',ctypes.c_ulong),('load',ctypes.c_ulong),
                    *[(name,ctypes.c_ulonglong) for name in ('total','physical','commit_total','commit','virtual_total','virtual','extended')]]
    value=Status()
    value.length=ctypes.sizeof(value)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(value)):
        return None
    return {'available':min(value.physical,value.commit),'physical':value.physical,
            'commit':value.commit,'reserve':min(2*GIB,max(GIB//2,value.total//8))}


def pressure_limit(previous, memory, maximum, now):
    """内存承压时降低并发，资源恢复后逐个增加工作进程。"""
    if not memory:
        return maximum
    available,reserve=memory['available'],memory['reserve']
    if available < GIB//2:
        return 0
    if not previous:
        return max(1 if maximum and available>=reserve else 0,
                   min(maximum,int((available-reserve)//(GIB//2))))
    limit=min(maximum,previous['limit'])
    # 触发内存降档后逐步恢复并发，避免在保留内存边界反复启停。
    # 单独的512 MiB硬性停止保持不变。
    minimum = 1 if maximum and available >= (GIB if limit else reserve) else 0
    if now-previous.get('changed_at',0)<2:
        return max(minimum,limit)
    if available<reserve:
        return max(minimum,limit-max(1,math.ceil((reserve-available)/(GIB//2))))
    if available>=reserve+GIB//2:
        return min(maximum,limit+1)
    return max(minimum,limit)


def _resource_read(root, maximum):
    try:
        state=json.loads((root/RESOURCE_FILE).read_text(encoding='utf-8'))
        if (state.get('schema')=='screening-memory-budget-v1' and type(state.get('limit')) is int
                and 0<=state['limit']<=maximum
                and all(type(state.get(key)) in (int,float) for key in ('updated_at','changed_at'))):
            return state
    except (OSError,ValueError,AttributeError):
        pass
    return None


def idle_worker_limit(budget):
    """用当前可用内存决定空闲池的热进程上限，不发布计算需求。"""
    memory = memory_status()
    if not memory or memory['available'] >= memory['reserve'] + GIB // 2:
        return None
    maximum = min(budget['limit'], cpu_capacity())
    previous = _resource_read(_budget_root(budget), maximum)
    return min(2, pressure_limit(previous, memory, maximum, time.time()))


def update_resource_budget(budget, *, monitor=False, screening_run=None, discovery_for=None):
    root=_budget_root(budget)
    maximum=min(budget['limit'],cpu_capacity())
    memory=memory_status()
    now=time.time()
    def current(state):
        if not state or not 0 <= now - state['updated_at'] < 1:
            return False
        if not monitor:
            return state.get('background_run') == screening_run and state.get('background_until', 0) > now + 5
        return (not discovery_for or discovery_for != state.get('background_run')
                or state.get('background_until', 0) <= now or state.get('discovery_until', 0) > now + 5)

    previous=_resource_read(root,maximum)
    if current(previous):
        # 这个不可变的原子快照是建议性的。实际任务录取仍会在录取锁下检查每个占用的OS槽位。
        return _with_roles(previous,root,maximum,now)
    try:
        with interprocess_file_lock(root/'resource_budget.lock',timeout_seconds=.25,poll_seconds=.01):
            previous=_resource_read(root,maximum)
            if current(previous):
                return _with_roles(previous, root, maximum, now)
            limit=pressure_limit(previous,memory,maximum,now)
            prior = previous or {}
            background_run = prior.get('background_run') if monitor else screening_run
            background_until = prior.get('background_until', 0) if monitor else now + 10
            discovery_until = prior.get('discovery_until', 0) if background_run == prior.get('background_run') else 0
            if discovery_for and discovery_for == background_run and background_until > now:
                discovery_until = now + 10
            state={'schema':'screening-memory-budget-v1','limit':limit,'updated_at':now,
                   'changed_at':now if not previous or previous['limit']!=limit else previous['changed_at'],
                   'background_until': background_until, 'background_run': background_run, 'discovery_until': discovery_until,
                   'available_mb':None if not memory else round(memory['available']/1024**2),
                   'reserve_mb':None if not memory else round(memory['reserve']/1024**2)}
            temporary=root/(RESOURCE_FILE+'.tmp')
            temporary.write_text(json.dumps(state),encoding='utf-8')
            os.replace(temporary,root/RESOURCE_FILE)
            return _with_roles(state, root, maximum, now)
    except (OSError,InterprocessLockTimeout):
        state = {'limit':pressure_limit(_resource_read(root,maximum),memory,maximum,now),
                'available_mb':None if not memory else round(memory['available']/1024**2),
                'background_until':(_resource_read(root,maximum) or {}).get('background_until',0) if monitor else now+10}
        return _with_roles(state, root, maximum, now)


def role_capacity(limit, *, monitor=False, pressure=None):
    field = 'monitor_capacity' if monitor else 'screening_capacity'
    return min(limit, (pressure or {}).get(field, limit))


def cpu_capacity():
    return max(1, min(MAX_WORKERS, os.cpu_count() or 1))


def worker_capacity(requested, *, monitor=False):
    # 广告宣传的需求数量租赁，不是永久性的两槽扣除，拥有实时/筛选的分割。这仍为配置的进程上限。
    return max(1, min(requested, cpu_capacity()))


def is_monitor_work(request):
    """进程复用与持有预留实时监控槽位的主体无关。"""
    return request.get('worker_runtime') is not None and request.get('intraday_discovery') is not True


def task_capacity(request, pressure):
    limit = pressure['limit']
    allowed = role_capacity(limit, monitor=is_monitor_work(request), pressure=pressure)
    now = time.time()
    background_active = pressure.get('background_until', 0) > now
    spare = min(allowed, max(0, limit - pressure.get('monitor_demand', 0)))
    if request.get('intraday_discovery') is True:
        partner = request.get('concurrent_screening_run')
        if partner or background_active:
            return int(bool(partner and background_active and partner == pressure.get('background_run') and spare >= 2))
        return spare
    if (background_active and request.get('run_id') and request['run_id'] == pressure.get('background_run')
            and pressure.get('discovery_until', 0) > now and spare >= 2):
        return allowed - 1
    return allowed


def budget_request():
    from chanlun import config
    return {'schema':'screening-compute-budget-v1',
            'root':str(config.get_data_path() / 'compute_budget'), 'limit':cpu_capacity()}


def _budget_root(budget):
    from chanlun import config
    expected=(config.get_data_path()/'compute_budget').resolve()
    if (not isinstance(budget,dict) or budget.get('schema')!='screening-compute-budget-v1'
            or Path(budget.get('root','')).resolve()!=expected
            or type(budget.get('limit')) is not int or not 1<=budget['limit']<=MAX_WORKERS):
        raise ValueError('Invalid shared computation budget')
    return expected


@contextmanager
def _try_slot_lock(path):
    """一次非阻塞探测，使用相同的 OS 字节锁定协议。

    等待持有准入时单独在每个占用槽位上等待，会串行化整个波段，尤其在Windows的粗粒度单调时钟下。
    """
    handle = path.open('a+b')
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b'\0')
            handle.flush()
            os.fsync(handle.fileno())
        locked = _file_locks._try_lock(handle)
    except BaseException:
        handle.close()
        raise
    if not locked:
        handle.close()
        yield False
        return
    try:
        yield True
    finally:
        try:
            _file_locks._unlock(handle)
        finally:
            handle.close()


def _slot_owner_path(root, index):
    return root / f'slot_{index}.owner.json'


def _slot_owner(root, index):
    try:
        value = json.loads(_slot_owner_path(root, index).read_text(encoding='utf-8'))
        if (value.get('schema') == 'screening-slot-owner-v1'
                and value.get('role') in {'monitor', 'screening', 'discovery'}
                and type(value.get('pid')) is int and value['pid'] > 0
                and isinstance(value.get('token'), str) and len(value['token']) == 32):
            return value
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return None


def _record_slot_owner(root, index, role, token):
    destination = _slot_owner_path(root, index)
    temporary = root / f'.slot-owner.{index}.{token}.tmp'
    try:
        temporary.write_text(json.dumps({'schema': 'screening-slot-owner-v1', 'role': role,
                                         'pid': os.getpid(), 'token': token}), encoding='utf-8')
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _clear_slot_owner(root, index, token):
    # 在OS槽位锁仍被持有时被调用。此时尚无法有新的所有者替换此标记。一旦OS锁释放，清理失败不会造成危害：
    # 仅物理占用的槽位会贡献角色计数。
    if token is None:
        return
    try:
        owner = _slot_owner(root, index)
        if owner is not None and owner['token'] == token:
            _slot_owner_path(root, index).unlink(missing_ok=True)
    except OSError:
        pass


def _release_slot(root, index, token, acquired):
    try:
        _clear_slot_owner(root, index, token)
    finally:
        acquired.close()


@contextmanager
def compute_slot(request, run_dir):
    budget = request.get('compute_budget')
    if budget is None:  # 记录/离线任务保留其原有的执行协议。
        yield
        return
    expected = _budget_root(budget)
    maximum = min(budget['limit'], cpu_capacity())
    monitor = is_monitor_work(request)
    role = 'monitor' if monitor else 'discovery' if request.get('intraday_discovery') is True else 'screening'
    # 活动任务占用计算槽位，进程终止时操作系统释放文件锁。
    while True:
        if (Path(run_dir) / 'cancel').exists():
            raise RuntimeError('Computation cancelled while waiting for capacity')
        acquired = ExitStack()
        admitted = False
        owner_token = None
        index = None
        try:
            # 只记录已占用的内存空间，而不进行任何计算。在内存降级的情况下，已经占用的旧内存槽仍然计入新的限制范围内；这些旧内存槽会自然被释放，
            # 而新的内存空间则继续供其他内存需求使用。
            with interprocess_file_lock(expected / 'slot_admission.lock', timeout_seconds=.025, poll_seconds=.001):
                state = _resource_read(expected, maximum) or {'limit': maximum}
                pressure = _with_roles(state, expected, maximum, time.time())
                if request.get('background_maintenance') is True and pressure.get('background_until',0) > time.time():
                    raise MaintenanceDeferred('A full scan owns foreground capacity')
                limit, reserved = pressure['limit'], pressure['monitor_reserved']
                ordinary = limit - reserved
                # 这些都是在命名空间范围内的身份标识，包括小型的CPU/budget.。一个处于闲置状态的 worker，在降级或角色切换时，
                # 最多只能拥有一条未被计数的额外通道。
                protected = list(range(MAX_WORKERS - reserved, MAX_WORKERS))
                shared = list(range(ordinary))
                preferred = protected + shared if monitor else shared
                slots = preferred + [item for item in range(MAX_WORKERS) if item not in preferred]
                occupied, same_role, non_monitor = 0, 0, 0
                for probe in range(MAX_WORKERS):
                    with _try_slot_lock(expected / f'slot_{probe}.lock') as free:
                        if not free:
                            occupied += 1
                            owner = _slot_owner(expected, probe)
                            # 如果升级前或升级后原有的所有者标记已经损坏，那么这部分数量会被保守地计入角色限制范围内。
                            same_role += owner is None or owner['role'] == role
                            non_monitor += owner is None or owner['role'] != 'monitor'
                allowance = task_capacity(request, pressure)
                if occupied < limit and same_role < allowance and (monitor or non_monitor < ordinary):
                    for index in slots:
                        if acquired.enter_context(_try_slot_lock(expected / f'slot_{index}.lock')):
                            owner_token = uuid4().hex
                            _record_slot_owner(expected, index, role, owner_token)
                            admitted = True
                            break
        except InterprocessLockTimeout:
            _release_slot(expected, index, owner_token, acquired)
            time.sleep(.01)
            continue
        except BaseException:
            _release_slot(expected, index, owner_token, acquired)
            raise
        try:
            if admitted:
                yield index
                return
        finally:
            _release_slot(expected, index, owner_token, acquired)
        time.sleep(.01)


class Counters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_ulonglong)
        for name in (
            "read_operations",
            "write_operations",
            "other_operations",
            "read_bytes",
            "write_bytes",
            "other_bytes",
        )
    ]


@lru_cache(maxsize=1)
def _kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessIoCounters.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters)]
    kernel.GetProcessIoCounters.restype = wintypes.BOOL
    return kernel


def io_counters():
    if os.name != "nt":
        return None
    try:
        kernel = _kernel()
        value = Counters()
        if not kernel.GetProcessIoCounters(
            kernel.GetCurrentProcess(), ctypes.byref(value)
        ):
            return None
        return {name: getattr(value, name) for name, _ in Counters._fields_}
    except (OSError, ValueError, AttributeError):
        return None


def io_difference(before, after):
    return (
        {key: max(0, after[key] - value) for key, value in before.items()}
        if before is not None and after is not None
        else None
    )
