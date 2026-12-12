"""保存 TradingView 图表数据的磁盘缓存，并限制可反序列化的类型。"""

from __future__ import annotations

from concurrent.futures import Future
import hashlib
import pathlib
import pickle
import time
import uuid
from typing import Optional

from chanlun.tools.log_util import LogUtil
from chanlun.persistence.file_lock import interprocess_file_lock


class _ChartCacheSafeUnpickler(pickle.Unpickler):
    """图表缓存 pickle 的安全反序列化器（defense-in-depth）。

    背景：chart cache 文件是本进程自己写的，但磁盘文件在多人/多进程共享部署
    或被恶意置换时存在被污染的风险。pickle.load 在反序列化时就会执行 __reduce__
    里的代码，导致任意命令执行。

    防御策略：
    chart cache 的 entry 只可能是 ``dict / list / tuple / str / int / float /
    bool / None`` 这类原生类型（参见 _build_chart_cache_entry：值都来自
    list[int|float|None] + 几个标量字段）。原生类型走专用 opcode，不经过
    ``find_class``；任何 ``find_class`` 调用都意味着 pickle 流里塞了 class /
    function 引用，这是 RCE 的入口——直接 raise 拒绝，外层 except 抓取文件
    当作不可用缓存处理，由正常写入流程替换。
    """

    def find_class(self, module, name):  # noqa: D401  (pickle override)
        raise pickle.UnpicklingError(
            f"chart cache pickle 拒绝外部 class/function 引用: {module}.{name}"
        )



class ChartCacheSnapshot:
    """入队前冻结图表，落盘线程只写这份字节，不再遍历可变对象。"""

    __slots__ = ("payload",)
    protocol = 4

    def __init__(self, entry: dict):
        self.payload = pickle.dumps(entry, protocol=self.protocol)


class _ChartDataCacheMixin:
    """TradingView /tv/history 路径专用磁盘缓存，配合 _ChartCacheSafeUnpickler 防御 pickle RCE。"""

    def _chart_cache_path_for(self, cache_key: str) -> pathlib.Path:
        # 全键摘要保留标点和大小写差异，避免 Windows 路径长度与合约代码中的冒号问题。
        identity = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()
        return self.chart_cache_path / f"chart-{identity}.pkl"

    def get_chart_cache(self, cache_key: str) -> Optional[dict]:
        """读取 cache_key 对应的图表缓存条目; 不存在或损坏返回 None。

        读取方不删除共享路径，避免误删并发写入的新文件。
        """
        path = self._chart_cache_path_for(cache_key)
        marker = path.with_suffix(path.suffix + ".invalid")
        try:
            if marker.exists():
                return None
            if not path.is_file():
                return None
            with open(path, "rb") as fp:
                obj = _ChartCacheSafeUnpickler(fp).load()
            if not isinstance(obj, dict) or marker.exists():
                # 非预期类型（老格式或文件被篡改），当作 miss 处理
                return None
            return obj
        except Exception as e:
            LogUtil.warning(
                f"[FileCacheDB.get_chart_cache] cache read unavailable "
                f"path={path} error={type(e).__name__}"
            )
            return None

    def set_chart_cache(self, cache_key: str, entry: dict | ChartCacheSnapshot) -> Optional[Future]:
        """提交原子化写入，返回实际文件写入的完成凭据。

        提交失败记日志；异步失败保留在 Future 中，由调用方记录，RAM 仍有副本。
        调用方可等待 Future，以免删除缓存或关闭外层写入器时遗漏仍在落盘的任务。
        """
        path = self._chart_cache_path_for(cache_key)
        marker = path.with_suffix(path.suffix + ".invalid")
        try:
            try:
                invalidation = marker.read_bytes()
            except FileNotFoundError:
                invalidation = None
            snapshot = entry if isinstance(entry, ChartCacheSnapshot) else ChartCacheSnapshot(entry)
            written = self._atomic_write_pickle(
                path, snapshot, suppress_errors=False, durable=invalidation is not None,
                publication_lock=path.with_suffix(path.suffix + ".lock"),
            )
            if invalidation is None:
                # 后来创建的标记属于一个较新的无效状态；这个已经开始的写入操作永远无法清除它。
                return written
            completion = Future()

            def finish(pending):
                if pending.cancelled():
                    completion.cancel()
                    return
                if not completion.set_running_or_notify_cancel():
                    return
                try:
                    pending.result()
                    # 坐标标记在进程间的替换/移除。
                    # 常规未标记的写入操作不会获取此锁。
                    with interprocess_file_lock(marker.with_suffix(".invalid.lock")):
                        try:
                            current = marker.read_bytes()
                        except FileNotFoundError:
                            current = None
                        if current == invalidation:
                            marker.unlink(missing_ok=True)
                    completion.set_result(None)
                except BaseException as exc:
                    completion.set_exception(exc)

            written.add_done_callback(finish)
            return completion
        except Exception as e:
            LogUtil.error(
                f"[FileCacheDB.set_chart_cache] 写入失败 path={path} err={e}"
            )

    def delete_chart_cache(self, cache_key: str) -> None:
        path = self._chart_cache_path_for(cache_key)
        marker = path.with_suffix(path.suffix + ".invalid")
        with interprocess_file_lock(marker.with_suffix(".invalid.lock")):
            # 此拒绝必须存活于占用文件和进程重启之后。
            # 失败时故意将标记持久化问题报告给调用者，以保持当前运行时的磁盘读取器阻塞。
            self._atomic_write_pickle_blocking(marker, uuid.uuid4().hex, durable=True)
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                LogUtil.warning(
                    f"[FileCacheDB.delete_chart_cache] invalidated occupied cache "
                    f"path={path} error={type(exc).__name__}"
                )

    def clear_old_chart_cache(self) -> None:
        """删除超过 chart_cache_max_age_seconds 的 pkl 文件 (机会型清理)。"""
        cutoff = time.time() - self.chart_cache_max_age_seconds
        for fn in self.chart_cache_path.glob("*.pkl"):
            try:
                if fn.stat().st_mtime >= cutoff:
                    continue
                # 第一次锁检查只会筛选出符合条件的候选者。在清理操作获得相同锁之前，编写者可以发布一个新的文件。
                # 清理是 opportunistic：在 10 ms 后跳过一个繁忙的键。
                with interprocess_file_lock(
                    fn.with_suffix(fn.suffix + ".lock"),
                    timeout_seconds=0.01, poll_seconds=0.01,
                ):
                    if fn.stat().st_mtime < cutoff:
                        fn.unlink(missing_ok=True)
            except Exception as exc:
                LogUtil.debug(
                    f"[FileCacheDB.clear_old_chart_cache] unlink failed "
                    f"file={fn} err={exc}"
                )

    def maybe_cleanup_chart_cache(self) -> None:
        """供外部调用方在低概率分支触发的清理入口 (统一节流)。"""
        self._try_run_cleanup("chart_cache", self.clear_old_chart_cache)


