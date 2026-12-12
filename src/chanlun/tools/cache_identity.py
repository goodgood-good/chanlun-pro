"""构建一个内容标识符，用于每个影响图表输出的源文件。

身份是图表数据和缠论对象缓存键的一部分。因此，计算、渲染或市场数据归一化的更改会自动使相关缓存失效；无需手动维护版本号。
"""

from __future__ import annotations

import hashlib
import pathlib


_FP: str | None = None


def _fingerprint_files() -> list[pathlib.Path]:
    """返回用于图表缓存身份的完整确定性源集。"""

    package = pathlib.Path(__file__).resolve().parents[1]
    files = sorted((package / "core").rglob("*.py"))
    files += [
        package / "cl_utils" / "tv_chart.py",
        package / "cl_utils" / "strict_chart.py",
        package / "cl_utils" / "strict_chart_runtime.py",
        package / "cl_utils" / "price_metadata.py",
        package / "cl_utils" / "chart_config.py",
    ]
    files += sorted((package / "exchange").glob("*.py"))
    return files


def source_fingerprint() -> str:
    """返回用于图表缓存键的进程缓存内容标识。"""

    global _FP
    if _FP is not None:
        return _FP
    digest = hashlib.md5()
    for path in _fingerprint_files():
        try:
            digest.update(path.read_bytes())
        except OSError:
            pass
    _FP = digest.hexdigest()[:8]
    return _FP
