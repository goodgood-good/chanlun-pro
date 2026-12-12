"""仅调度或存储实现变化时，继续复用已经核验的结构计算。

未知依赖仍具重要意义。这是对已审查过程/存储管道的显式排除，而非算法入口点的允许列表。
完整的运行版本仍然拥有工作线程、冻结的运行状态以及通知功能。
"""
from functools import lru_cache
import hashlib
from pathlib import Path
import re

EXECUTION_ONLY = frozenset({
    'exchange/quote_capacity.py', 'exchange/longbridge_quote.py',
    'exchange/longbridge_history_limit.py', 'exchange/usmart_rate_limit.py',
    'persistence/state_snapshot.py',
    'screening/compute_capacity.py', 'screening/cache_retention.py',
    'screening/worker_pool.py', 'screening/worker_lifetime.py',
    'screening/worker_host.py', 'screening/worker_transport.py',
})


def runtime_source_files(root, project, *, excluded=()):
    files = [path for path in root.rglob("*.py") if path.relative_to(root).as_posix() not in excluded]
    files.extend((root.parent / "xtquant").rglob("*.py"))
    files.extend((root / "exchange" / "data").glob("a_share*.json"))
    files.extend((project / "pyproject.toml", project / "poetry.lock"))
    return sorted(files)


def source_digest(files, project, *, prefix=b""):
    digest = hashlib.sha256(prefix)
    for path in files:
        digest.update(path.relative_to(project).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def computation_digest(root, project):
    files = runtime_source_files(root, project, excluded=EXECUTION_ONLY)
    return source_digest(files, project, prefix=b"screening-calculation-contract-v1")


def source_revision() -> str:
    """核对选股进程和已保存批次使用的完整源码版本。"""
    root = Path(__file__).resolve().parents[1]
    project = root.parents[1]
    return source_digest(runtime_source_files(root, project), project)


@lru_cache(maxsize=4)
def calculation_contract(runtime_revision):
    # 离线版本保持独立，只有源码匹配的工作进程才能复用同一计算版本的缓存。
    if not re.fullmatch(r'[a-f0-9]{64}', str(runtime_revision)) or runtime_revision != source_revision():
        return runtime_revision
    root = Path(__file__).resolve().parents[1]
    return computation_digest(root, root.parents[1])
