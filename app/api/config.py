"""API 运行配置：全部来自环境变量（``.env`` 由既有机制加载）。

不使用 pydantic-settings：项目已有 ``app/discovery/config.py::load_env_file``
的补位式 .env 读取，这里直接读 ``os.environ``，避免两套配置语义。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from app.discovery.config import PROJECT_ROOT, load_env_file


def _env_str(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


@dataclass
class ApiSettings:
    """API 进程级配置。"""

    host: str = "127.0.0.1"
    port: int = 8600
    #: 非空时启用 X-API-Key 鉴权；空表示本机开放访问（开发默认）
    api_key: str = ""
    #: 后台任务并发上限（LLM 单实例串行推理，2 已够用）
    task_workers: int = 2
    #: 等待执行的任务数上限（超出返回 429）
    task_queue_max: int = 20
    #: 任务持久化库（独立文件，**不改动** paper_registry_v2.sqlite 的结构）
    task_db: Path = PROJECT_ROOT / "data" / "api" / "api_tasks.sqlite"
    #: 搜索同步超时（秒）。arXiv 单源超时 45s + 退避，90s 覆盖常规场景
    search_timeout: float = 90.0
    #: QA 模型客户端超时（秒）。翻译 + 生成各一次调用
    qa_timeout: float = 180.0
    #: 每个任务保留的进度行数上限
    progress_max_lines: int = 200
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "ApiSettings":
        load_env_file()
        return cls(
            host=_env_str("PAPERFLOW_API_HOST", "127.0.0.1"),
            port=_env_int("PAPERFLOW_API_PORT", 8600),
            api_key=_env_str("PAPERFLOW_API_KEY"),
            task_workers=max(1, _env_int("PAPERFLOW_API_TASK_WORKERS", 2)),
            task_queue_max=max(1, _env_int("PAPERFLOW_API_TASK_QUEUE_MAX", 20)),
            task_db=Path(_env_str("PAPERFLOW_API_TASK_DB", str(PROJECT_ROOT / "data" / "api" / "api_tasks.sqlite"))),
            search_timeout=float(_env_int("PAPERFLOW_API_SEARCH_TIMEOUT", 90)),
            qa_timeout=float(_env_int("PAPERFLOW_API_QA_TIMEOUT", 180)),
            progress_max_lines=max(10, _env_int("PAPERFLOW_API_PROGRESS_MAX_LINES", 200)),
            log_level=_env_str("PAPERFLOW_API_LOG_LEVEL", "INFO").upper(),
        )

    def describe(self) -> dict:
        """可对外展示的配置摘要（**不含** api_key 明文）。"""
        return {
            "host": self.host,
            "port": self.port,
            "auth": "api_key" if self.api_key else "none",
            "task_workers": self.task_workers,
            "task_queue_max": self.task_queue_max,
            "task_db": str(self.task_db),
            "search_timeout": self.search_timeout,
            "qa_timeout": self.qa_timeout,
            "log_level": self.log_level,
        }
