"""缓存签名工具（Phase 5 §四）。

原则：**缓存键必须包含影响结果的所有要素**——输入内容 hash、模型名、
Prompt 版本、参数配置、分类体系版本；签名不匹配一律重算，
宁多算一次也不复用过期结果（用户硬性要求）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def content_signature(parts: dict[str, Any]) -> str:
    """把影响结果的要素序列化成稳定短哈希。"""
    payload = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_signature(sidecar: Path) -> dict[str, Any] | None:
    try:
        return json.loads(Path(sidecar).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_signature(sidecar: Path, signature: str, meta: dict[str, Any] | None = None) -> None:
    sidecar = Path(sidecar)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    payload = {"signature": signature, "meta": meta or {}}
    sidecar.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def signature_matches(sidecar: Path, signature: str) -> bool:
    data = read_signature(sidecar)
    return bool(data) and data.get("signature") == signature
