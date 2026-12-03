"""下载模块配置。

全部可通过环境变量覆盖（详见 `.env.example`），默认值取向是「保守、不惹人烦」：
并发小、超时宽松、单文件上限 200MB。

数据库默认与 ``PaperRegistry`` 共用同一个 SQLite 文件——这是刻意的：
下载记录必须能与 ``papers`` 表按 ``paper_id`` 关联，**不另建论文登记系统**。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from ..discovery.config import PROJECT_ROOT, load_env_file

#: 默认论文存放根目录（与既有目录约定一致）
DEFAULT_PAPERS_DIR = PROJECT_ROOT / "data" / "papers"

#: 支持的目录组织方式
LAYOUTS: tuple[str, ...] = ("year", "flat", "type", "publication")


def _env_str(name: str) -> str | None:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else None


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _default_db_path() -> Path:
    """与 PaperRegistry 使用同一个库（延迟导入，便于测试注入临时库）。"""
    from data.database.paper_registry import DB_PATH

    return Path(DB_PATH)


@dataclass
class DownloadConfig:
    """下载运行期配置。"""

    #: PDF 保存根目录
    papers_dir: Path = DEFAULT_PAPERS_DIR
    #: 临时文件目录（下载中与校验中的半成品都放这里，避免污染正式目录）。
    #: None 表示自动取 ``papers_dir/.tmp``。
    temp_dir: Path | None = None
    #: 目录组织方式：year / flat / type / publication
    layout: str = "year"
    #: 下载记录数据库（默认与 papers 表同库）
    db_path: Path | None = None

    #: 连接超时（秒）
    connect_timeout: float = 15.0
    #: 读取超时（秒）
    read_timeout: float = 90.0
    #: 单文件大小上限（字节）
    max_bytes: int = 200 * 1024 * 1024
    #: 单次运行内的重试次数
    max_retries: int = 2
    #: 跨运行的累计尝试上限（超过后不再自动重试，需 --force）
    max_attempts: int = 3
    #: 并发下载数
    workers: int = 2
    #: 已存在于本地文献库的候选是否跳过
    skip_if_in_library: bool = False

    #: 传给下载器的 User-Agent
    user_agent: str = "PaperFlow/0.1 (paper-download)"

    @classmethod
    def from_env(cls) -> "DownloadConfig":
        load_env_file()

        layout = _env_str("PAPERFLOW_PAPER_LAYOUT") or "year"
        if layout not in LAYOUTS:
            layout = "year"

        papers_dir = _env_str("PAPERFLOW_PAPERS_DIR")
        base = Path(papers_dir) if papers_dir else DEFAULT_PAPERS_DIR

        config = cls(
            papers_dir=base,
            temp_dir=base / ".tmp",
            layout=layout,
            db_path=None,
            connect_timeout=_env_float("PAPERFLOW_DOWNLOAD_CONNECT_TIMEOUT", 15.0),
            read_timeout=_env_float("PAPERFLOW_DOWNLOAD_TIMEOUT", 90.0),
            max_bytes=int(_env_float("PAPERFLOW_DOWNLOAD_MAX_MB", 200.0) * 1024 * 1024),
            max_retries=_env_int("PAPERFLOW_DOWNLOAD_RETRIES", 2),
            max_attempts=_env_int("PAPERFLOW_DOWNLOAD_MAX_ATTEMPTS", 3),
            workers=max(1, min(_env_int("PAPERFLOW_DOWNLOAD_WORKERS", 2), 4)),
        )
        return config

    def __post_init__(self) -> None:
        self.papers_dir = Path(self.papers_dir)
        # 未显式指定临时目录时跟随 papers_dir，避免出现「文件下到 A 目录、
        # 临时文件却留在 B 目录」的错位
        self.temp_dir = Path(self.temp_dir) if self.temp_dir else self.papers_dir / ".tmp"
        if self.layout not in LAYOUTS:
            raise ValueError(f"未知目录布局 {self.layout!r}，可选：{', '.join(LAYOUTS)}")
        if self.max_bytes < 1024:
            raise ValueError("max_bytes 过小（至少 1024 字节）")

    @property
    def database_path(self) -> Path:
        """实际使用的数据库路径。"""
        return Path(self.db_path) if self.db_path else _default_db_path()

    def describe(self) -> dict[str, object]:
        return {
            "papers_dir": str(self.papers_dir),
            "layout": self.layout,
            "database": str(self.database_path),
            "read_timeout": self.read_timeout,
            "max_bytes": self.max_bytes,
            "max_retries": self.max_retries,
            "max_attempts": self.max_attempts,
            "workers": self.workers,
        }
