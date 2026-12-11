"""运行时数据路径解析。

为什么需要这个模块
------------------
Chroma 1.5.x 的 Rust HNSW 段在**非 ASCII 路径**下无法加载。2026-12-06 实测：
同一份 ``data/chroma`` 复制到 ``D:/pf-ascii-test`` 可以正常 ``count()`` /
``query()``，复制到 ``D:/学习/pf-cn-test`` 立刻抛
``InternalError: ... Error loading hnsw index``。这不是索引损坏，是路径编码问题。

项目默认目录是 ``D:/学习/PapperFlow``（含中文），因此向量库不能放在
``<项目>/data/chroma``，否则每次打开都会失败。解析规则：

1. ``PAPERFLOW_CHROMA_DIR`` 显式指定时优先（允许用户自己选路径）；
2. 默认 ``<项目>/data/chroma``，若该路径是纯 ASCII 则直接使用（Linux/macOS 常见）；
3. 否则落到 ``%LOCALAPPDATA%/PaperFlow/chroma``（Windows）或
   ``~/.local/share/PaperFlow/chroma``（其他平台）。

迁移已有数据用 ``tools/migrate_chroma_dir.py``。
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: 显式覆盖向量库位置
CHROMA_DIR_ENV = "PAPERFLOW_CHROMA_DIR"


def is_ascii_path(path: str | Path) -> bool:
    """路径字符串是否只含 ASCII 字符（Chroma HNSW 的硬要求）。"""
    try:
        str(path).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def resolve_chroma_dir() -> Path:
    """返回可用的 Chroma 目录（保证 ASCII 路径）。"""
    override = (os.environ.get(CHROMA_DIR_ENV) or "").strip()
    if override:
        path = Path(override).expanduser()
        return path.resolve()

    default = PROJECT_ROOT / "data" / "chroma"
    if is_ascii_path(default):
        return default

    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return (root / "PaperFlow" / "chroma").resolve()


#: 进程级默认向量库目录
CHROMA_DIR = resolve_chroma_dir()


__all__ = ["CHROMA_DIR", "CHROMA_DIR_ENV", "PROJECT_ROOT", "is_ascii_path", "resolve_chroma_dir"]
