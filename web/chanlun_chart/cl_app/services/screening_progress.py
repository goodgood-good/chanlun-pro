"""工作进程继续追加标的时，可先发布已核验的前缀结果。"""
from __future__ import annotations

from concurrent.futures import Future
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import threading

from chanlun.persistence.state_snapshot import decode_json
from chanlun.screening.evidence import evidence_paths


LISTS = ("selected", "observations", "historical_confirmed", "historical_recheck_periods",
         "consolidation_alerts", "verified_periods",
         "lower_point_witnesses", "recent_rejections", "processed_symbols", "processed_periods",
         "empty_result_symbols", "errors", "evaluation_warnings", "source_rejections", "source_pending")
COUNTS = ("semantic_exclusion_count", "lifetime_exclusion_count", "selection_policy_exclusion_count")


def record_lines(directory, completed, after=0, offset=0, *, cursor=None):
    """只读进度文件已确认的范围，忽略追加时尚未写完的 UTF-8 行。"""
    if completed is not None and completed <= after:
        return
    try:
        stream = (Path(directory) / "results.jsonl").open("rb")
    except FileNotFoundError:
        return
    with stream:
        if cursor is not None:
            # 在已打开的句柄上核对版本。只缓存一个连续批次的边界，不保留行内容。
            stat = os.fstat(stream.fileno())
            version = (directory, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            last = cursor.get("position")
            if stat.st_ino and last and last[:2] == (version, after):
                offset = last[2]
        stream.seek(offset)
        start = after if offset else 0
        stop = None if completed is None else completed - start
        through = after
        for index, line in enumerate(islice(stream, after - start, stop), start=after):
            if not line.endswith(b"\n"):
                return
            yield index, line
            through = index + 1
        if cursor is not None and through == completed:
            cursor["position"] = (version, through, stream.tell())


def _file_state(path):
    try:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except FileNotFoundError:
        return None


def _file_states(paths):
    """使用目录元数据处理监控路径，保留直接统计 fallback。"""
    parents = {}
    for name in paths:
        parent, leaf = os.path.split(name)
        parents.setdefault(parent or os.curdir, {}).setdefault(os.path.normcase(leaf), []).append(name)
    result = {}
    for parent, names in parents.items():
        try:
            found = {}
            with os.scandir(parent) as entries:
                for entry in entries:
                    key = os.path.normcase(entry.name)
                    if key not in names:
                        continue
                    try:
                        stat = entry.stat()
                        found[key] = stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
                    except FileNotFoundError:
                        found[key] = None
            for key, aliases in names.items():
                for name in aliases:
                    result[name] = found.get(key)
        except OSError:
            # 某些文件在目录列表不可用时仍可访问。
            # 保持error/missing-file原有的行为。
            for aliases in names.values():
                for name in aliases:
                    result[name] = _file_state(Path(name))
    return result


def _guard(directory, base, through):
    digest = base["digest"].copy() if base else hashlib.sha256()
    size = base["size"] if base else 0
    files = dict(base["files"]) if base else {}
    after = base["through"] if base else 0
    actual = after
    touched = {}
    for index, line in record_lines(directory, through, after, size):
        digest.update(line)
        size += len(line)
        actual = index + 1
        item = decode_json(line)
        for row in item["rows"]:
            manifests = [(row['frequency'], row.get('evidence', {}))]
            if row.get("confirmation_evidence"):
                manifests.append(('1m', row['confirmation_evidence']))
            if row.get('background_evidence'):
                manifests.append(('30m', row['background_evidence']))
            for period, manifest in manifests:
                for path in evidence_paths(directory, row["code"], period, manifest.get("market", row.get("market", item.get("market", "a"))), manifest.get('namespace')):
                    touched[str(path)] = None
    if actual != through:
        raise ValueError("已完成进度对应的结果尚未完整写入，请稍后刷新")
    for path, state in _file_states(touched).items():
        if path in files and files[path] != state:
            raise ValueError("校验期间已有结果或证据发生变化，请稍后刷新")
        files[path] = state
    return {"digest": digest, "size": size, "files": files, "through": through}


def _unchanged(directory, guard):
    if guard is None:
        return True
    try:
        if guard["size"]:
            digest = hashlib.sha256()
            remaining = guard["size"]
            with (Path(directory) / "results.jsonl").open("rb") as stream:
                while remaining:
                    block = stream.read(min(remaining, 512 * 1024))
                    if not block:
                        return False
                    digest.update(block)
                    remaining -= len(block)
            if digest.digest() != guard["digest"].digest():
                return False
        return _file_states(guard["files"]) == guard["files"]
    except OSError:
        return False


def _merge(previous, chunk):
    result = {**previous, **chunk}
    for key in LISTS:
        result[key] = [*previous.get(key, []), *chunk.get(key, [])]
    for key in COUNTS:
        result[key] = previous.get(key, 0) + chunk.get(key, 0)
    counts = dict(previous.get("rejection_counts", {}))
    for key, count in chunk.get("rejection_counts", {}).items():
        counts[key] = counts.get(key, 0) + count
    result["rejection_counts"] = counts
    for key in ("selected", "observations"):
        result[key].sort(key=lambda row: (-row.get("selection_available_at", row["point"]["available_at"]), row["code"], row["frequency"]))
    result["lower_point_witnesses"].sort(key=lambda row: (-row["known_at"], row["code"], row["point_id"]))
    result["lower_point_witness_count"] = len(result["lower_point_witnesses"])
    result["observation_count"] = len(result["observations"])
    result["selected_symbols"] = len({(row.get("market", "a"), row["code"]) for row in result["selected"]})
    return result


class ProgressiveResults:
    """在已核验的结果前缀上分批追加，每次发布前复核整个前缀。"""
    batch_size = 64

    def __init__(self, read):
        self.read = read
        self.lock = threading.Lock()
        self.context = None
        self.payload = {}
        self.guard = None
        self.future = None
        self.persisted_key = None
        self.requested_context = None
        self.requested_completed = 0
        self.request_version = 0

    @staticmethod
    def key(directory, state):
        return (str(directory), _file_state(Path(directory) / 'universe.json'), json.dumps({key: state.get(key) for key in (
            "run_id", "settings", "cutoffs", "source_revision", "current_source_revision",
            "source_current", "frozen_native_review", "result_reader_revision", "selection_policy_version",
        )}, sort_keys=True))

    def matches(self, directory, state):
        return self.context == self.key(directory, state)

    def _prepare(self, future, directory, state, previous, guard):
        try:
            context = self.key(directory, state)
            target = state.get("completed", 0)
            while (guard["through"] if guard else 0) < target:
                with self.lock:
                    if self.requested_context != context or self.requested_completed < target:
                        break
                through = min(target, (guard["through"] if guard else 0) + self.batch_size)
                before = _guard(directory, guard, through)
                chunk = self.read(directory, {**state, "completed": through},
                                  after_completed=guard["through"] if guard else 0,
                                  record_offset=guard["size"] if guard else 0)
                # 新摘要延续旧摘要并保留所有旧文件状态，一次复核同时覆盖新旧两部分。
                if chunk.get("results_through") != through or not _unchanged(directory, before):
                    raise ValueError("校验期间已有结果或证据发生变化，请稍后刷新")
                previous, guard = _merge(previous, chunk), before
                with self.lock:
                    self.payload, self.guard = previous, guard
                    self.persisted_key = None
            future.set_result(None)
        except BaseException as exc:
            future.set_exception(exc)

    @staticmethod
    def _pending(state):
        return {**state, **{key: [] for key in LISTS}, "rejection_counts": {},
                "results_through": 0, "results_loading": True,
                "results_available": False, "results_partial": True}

    def results(self, directory, state, *, background=False, available=False):
        context = self.key(directory, state)
        completed = state.get("completed", 0)
        with self.lock:
            if (self.requested_context, self.requested_completed) != (context, completed):
                self.request_version += 1
            request_version = self.request_version
            self.requested_context, self.requested_completed = context, completed
        while True:
            launch = None
            with self.lock:
                if self.request_version != request_version:
                    return self._pending(state)
                owned_context, guard = self.context, self.guard
                compatible = (owned_context == context
                              and (guard is None or guard["through"] <= completed))
            # 文件系统验证过程必须确保后台的发布和替换操作能够自由进行，以便获取状态锁。
            valid = compatible and _unchanged(directory, guard)
            with self.lock:
                if self.request_version != request_version:
                    return self._pending(state)
                if self.context != owned_context or self.guard is not guard:
                    continue
                future = self.future
                finished = future is not None and future.done()
                reading = future is not None and not finished
                if not valid and not reading:
                    self.context, self.payload, self.guard = context, {}, None
                    self.future, self.persisted_key = None, None
                    future = None
                    finished = False
                    valid = True
                if finished:
                    self.future = None
                    future.result()
                    future = None
                    reading = False
                payload = self.payload if valid else {}
                through = self.guard["through"] if valid and self.guard else 0
                if not reading and through < completed:
                    future = self.future = Future()
                    launch = (future, directory, state, self.payload, self.guard)
                    reading = True
            if launch:
                try:
                    threading.Thread(target=self._prepare, args=launch, name="screening-progress", daemon=True).start()
                except Exception as error:
                    with self.lock:
                        if self.future is future:
                            self.future = None
                    if not future.done():
                        future.set_exception(error)
                    raise
            loading = reading or through < completed
            if not loading or background or available and through:
                return {**{key: [] for key in LISTS}, "rejection_counts": {}, **payload, **state, "results_through": through,
                        "results_loading": loading, "results_available": through > 0,
                        "results_partial": loading or state.get("status") != "completed"}
            try:
                future.result()
            except BaseException:
                with self.lock:
                    retired = self.request_version != request_version
                    owned = self.context == context
                    if self.future is future:
                        self.future = None
                if retired:
                    return self._pending(state)
                if not owned:
                    continue
                raise
