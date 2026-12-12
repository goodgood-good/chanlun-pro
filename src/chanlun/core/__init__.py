"""本周期缠论计算的固定配置与版本。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


STRUCTURE_ENGINE = "shared-pen-segments-v1"


def _structure_revision():
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return f"{STRUCTURE_ENGINE}:{digest.hexdigest()}"


STRUCTURE_REVISION = _structure_revision()


_STRICT_BASE_CONFIG = {
    "structure_engine": STRUCTURE_REVISION,
    "idx_macd_fast": 12,
    "idx_macd_slow": 26,
    "idx_macd_signal": 9,
}


def strict_base_config() -> dict:
    """返回唯一生产结构配置的新副本。"""

    return dict(_STRICT_BASE_CONFIG)


def strict_base_config_revision() -> str:
    """返回完整生产结构配置的确定性修订标识。"""

    encoded = json.dumps(
        _STRICT_BASE_CONFIG,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()
