"""将浏览器资源预压缩到运行缓存，供静态处理器按请求协商发送。"""
from functools import lru_cache
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time

from chanlun.tools.log_util import LogUtil

_PRECOMPRESS_EXTS = (".js", ".css", ".json", ".svg", ".html", ".map")
_GZIP_LEVEL = 9
_MIN_SIZE_BYTES = 1024


def _asset_files(root, folders=("",), suffixes=_PRECOMPRESS_EXTS):
    """复用目录枚举中的文件信息。数据适配器只发布 dist 目录。"""
    pending = list(folders)
    while pending:
        folder = pending.pop()
        adapter = folder == os.path.join("datafeeds", "udf")
        try:
            entries = os.scandir(os.path.join(root, folder))
        except OSError:
            continue
        with entries:
            for entry in entries:
                if (adapter and entry.name != "dist") or entry.name in {"__tests__", "node_modules", "bundles_unused"}:
                    continue
                relative = os.path.join(folder, entry.name)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(relative)
                elif entry.name.endswith(suffixes) and entry.is_file():
                    yield relative, entry


def static_asset_token(root):
    """每次渲染检查资源路径、纳秒级修改时间和大小，文件版本回滚也会更新标识。"""
    fixed = ("favicon.ico", "chanlun-mark.png", "datafeeds/udf/dist/bundle.js",
             "charting_library/charting_library.standalone.js", "charting_library/sameorigin.html")
    assets = [(name, Path(root) / name) for name in fixed]
    assets.extend(_asset_files(root, ("js", "css"), (".js", ".css")))
    digest = hashlib.sha256()
    for name, entry in sorted(assets):
        try:
            info = entry.stat()
        except OSError:
            continue
        digest.update(os.fsencode(name))
        digest.update(f"\0{info.st_mtime_ns}\0{info.st_size}\0".encode())
    return digest.hexdigest()[:10]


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


@lru_cache(maxsize=1024)
def _gzip_source_size(path, version):
    """按压缩件版本缓存尾部记录的原始大小，避免每次请求重复打开文件。"""
    with open(path, "rb") as stream:
        stream.seek(-4, os.SEEK_END)
        return int.from_bytes(stream.read(4), "little")


def gzip_is_current(source, variant, *, mirrored, source_info=None):
    try:
        info = source_info or os.stat(source)
        compressed = os.stat(variant)
        if not stat.S_ISREG(compressed.st_mode) or compressed.st_size < 18:
            return False
        if compressed.st_mtime_ns < info.st_mtime_ns or (mirrored and compressed.st_mtime_ns != info.st_mtime_ns):
            return False
        version = (compressed.st_ino, compressed.st_mtime_ns, compressed.st_ctime_ns, compressed.st_size)
        return _gzip_source_size(os.fspath(variant), version) == info.st_size % (1 << 32)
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
    for relative, entry in _asset_files(root):
        src = entry.path
        dst = os.path.join(cache_root, relative + ".gz") if cache_root is not None else src + ".gz"
        tmp_path = None
        try:
            info = entry.stat()
            if info.st_size < _MIN_SIZE_BYTES:
                skipped += 1
                continue
            if gzip_is_current(src, dst, mirrored=cache_root is not None, source_info=info):
                skipped += 1
                continue
            destination_dir = os.path.dirname(dst)
            os.makedirs(destination_dir, exist_ok=True)
            with open(src, "rb") as source, tempfile.NamedTemporaryFile(
                dir=destination_dir, prefix=entry.name + ".", suffix=".tmp", delete=False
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
