"""将浏览器资源预压缩到运行缓存，供静态处理器按请求协商发送。"""
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import time

from chanlun.tools.log_util import LogUtil

_PRECOMPRESS_EXTS = (".js", ".css", ".json", ".svg", ".html", ".map")
_GZIP_LEVEL = 9
_MIN_SIZE_BYTES = 1024


def gzip_cache_root(static_root: str) -> Path:
    """按源码目录区分缓存，避免不同工作树相互覆盖。"""
    from chanlun import config

    source = os.path.normcase(os.path.realpath(static_root))
    return config.get_data_path() / "static_gzip" / hashlib.sha256(os.fsencode(source)).hexdigest()[:24]


def gzip_variant_path(root, source, cache_root=None):
    """按静态根目录的相对路径定位压缩件，兼容显式使用相邻文件的调用方。"""
    if cache_root is None:
        return os.fspath(source) + ".gz"
    return os.path.join(cache_root, os.path.relpath(source, root)) + ".gz"


def gzip_is_current(source, variant, *, mirrored):
    try:
        source_time = os.stat(source).st_mtime_ns
        gzip_time = os.stat(variant).st_mtime_ns
        return os.path.isfile(variant) and (gzip_time == source_time if mirrored else gzip_time >= source_time)
    except OSError:
        return False


def precompress_directory(root: str, cache_root=None) -> tuple[int, int, float]:
    """压缩浏览器资源，返回新增数、跳过数和耗时。

    运行缓存按源文件时间验证，旧文件回滚时也会触发重建。
    """
    if not os.path.isdir(root):
        return (0, 0, 0.0)
    t0 = time.time()
    compressed = 0
    skipped = 0
    for dirpath, dirs, files in os.walk(root):
        if Path(dirpath).parts[-2:] == ("datafeeds", "udf"):
            dirs[:] = [name for name in dirs if name == "dist"]
            continue
        dirs[:] = [name for name in dirs if name not in {"bundles_unused", "__tests__", "node_modules"}]
        for fn in files:
            if fn.endswith(".gz"):
                continue
            if not fn.endswith(_PRECOMPRESS_EXTS):
                continue
            src = os.path.join(dirpath, fn)
            dst = gzip_variant_path(root, src, cache_root)
            tmp_path = None
            try:
                if os.path.getsize(src) < _MIN_SIZE_BYTES:
                    skipped += 1
                    continue
                if gzip_is_current(src, dst, mirrored=cache_root is not None):
                    skipped += 1
                    continue
                destination_dir = os.path.dirname(dst)
                os.makedirs(destination_dir, exist_ok=True)
                with open(src, "rb") as source, tempfile.NamedTemporaryFile(
                    dir=destination_dir, prefix=fn + ".", suffix=".tmp", delete=False
                ) as temp:
                    tmp_path = temp.name
                    source_time = os.fstat(source.fileno()).st_mtime_ns
                    with gzip.GzipFile(filename="", fileobj=temp, mode="wb", compresslevel=_GZIP_LEVEL) as compressed_file:
                        shutil.copyfileobj(source, compressed_file, 256 * 1024)
                os.utime(tmp_path, ns=(source_time, source_time))
                os.replace(tmp_path, dst)
                tmp_path = None  # 已原子替换成功，无需清理
                compressed += 1
            except Exception as e:
                LogUtil.warning(f"[precompress] {src} 失败: {e}")
                if tmp_path and os.path.isfile(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
    return (compressed, skipped, time.time() - t0)


def precompress_static_assets(static_root: str, cache_root=None) -> None:
    """启动时预压缩页面资源和行情数据包。"""
    c, s, e = precompress_directory(static_root, cache_root)
    LogUtil.info(
        f"[precompress] static: 压缩={c} 跳过={s} 耗时={e:.2f}s"
    )
