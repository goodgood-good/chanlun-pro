"""清理失去引用的回放输入，并保护仍被现用缓存引用的数据。"""

from __future__ import annotations

import json
from pathlib import Path
import re
import time

NAME = re.compile(r"[a-f0-9]{64}\.[a-f0-9]{16}\.parquet")


def file_version(stat):
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def save_reference(path, source, *, version):
    from chanlun.persistence.state_snapshot import write_json
    write_json(path.with_suffix(".input-ref.json"), {
        "version": version, "file": source.get("file") if source else None,
    })


def _reference(path):
    version = file_version(path.stat())
    try:
        value = json.loads(
            path.with_suffix(".input-ref.json").read_text(encoding="utf-8")
        )
        if version[1] and value["version"] == version:
            return value.get("file")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    # 现有安装仅迁移一次元数据。后续每小时运行读取小型侧边文件而非解压每个完整结构快照。
    from .cache import read_cache_payload
    value = read_cache_payload(path)
    if file_version(path.stat()) != version:
        raise ValueError("cache changed during retention; retry later")
    source = value.get("source_input")
    save_reference(path, source, version=version)
    return source.get("file") if source else None


def prune_inputs(
    root, *, now=None, keep_days=3, max_bytes=2 * 1024**3, grace_seconds=3600, stop=None
):
    """删除此缓存的输入目录中仅名为孤儿输入的输入项。

    运行中的证据会被单独存储，且永远不会被访问。即使当前缓存中的内容单独来看超过了软预算限制，它们仍然会被保留。有一个宽限期，
    允许发布cache/reference的写入者继续处理那些已被重新使用的输入数据。
    """
    root = Path(root).resolve()
    folder = (root / "inputs").resolve()
    result = {
        "removed": 0,
        "freed_bytes": 0,
        "remaining_bytes": 0,
        "protected": 0,
        "error": "",
    }
    if not folder.is_dir():
        return result
    if folder.parent != root or (root / "inputs").is_symlink():
        return {**result, "error": "输入目录指向缓存范围外，未清理"}
    now = time.time() if now is None else now
    protected = set()
    try:
        for path in root.glob("*.json.gz"):
            if stop is not None and stop.is_set():
                return {**result, "error": "清理已停止"}
            if path.is_symlink() or path.resolve().parent != root:
                raise ValueError("cache path outside retention root")
            ref = _reference(path)
            if ref:
                target = (root / ref).resolve()
                if target.parent != folder or not NAME.fullmatch(target.name):
                    raise ValueError("cache input reference is invalid")
                protected.add(target)
    except (OSError, ValueError, TypeError, KeyError, EOFError):
        return {**result, "error": "部分缓存引用无法核对，本次未清理"}
    files = []
    for path in folder.glob("*.parquet"):
        if (
            path.is_symlink()
            or path.resolve().parent != folder
            or not NAME.fullmatch(path.name)
        ):
            continue
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        files.append((stat.st_mtime, stat.st_size, path.resolve()))
    remaining = sum(size for _, size, _ in files)
    result["protected"] = len(protected)
    for stamp, size, path in sorted(files):
        if stop is not None and stop.is_set():
            break
        if path in protected or now - stamp < grace_seconds:
            continue
        if now - stamp < keep_days * 86400 and remaining <= max_bytes:
            continue
        try:
            # 在删除该单个文件之前，必须先验证最终的绝对目标，并确认是否可以同时进行重用操作（切勿递归地执行此操作）。
            if (
                path.parent != folder
                or path.is_symlink()
                or path.stat().st_mtime != stamp
            ):
                continue
            path.unlink()
            remaining -= size
            result["removed"] += 1
            result["freed_bytes"] += size
        except FileNotFoundError:
            pass
    return {**result, "remaining_bytes": remaining}
