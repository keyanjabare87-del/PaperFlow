"""API 统一日志。

Phase 1 审计结论：核心模块还没有 logging 体系（335 处 print），
API 层先建立自己的 logger，不强行改造业务模块——任务进度已通过
TaskStore 的 progress 行留存，等 Phase 3 的统一日志落地后再合并。
"""

from __future__ import annotations

import logging
import sys

LOGGER_NAME = "paperflow.api"


def get_logger(name: str | None = None) -> logging.Logger:
    if name:
        return logging.getLogger(f"{LOGGER_NAME}.{name}")
    return logging.getLogger(LOGGER_NAME)


def configure_logging(level: str = "INFO") -> None:
    """进程级日志初始化（幂等，重复调用只调整级别）。"""
    logger = logging.getLogger(LOGGER_NAME)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s [%(name)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        logger.addHandler(handler)
        logger.propagate = False
    logger.setLevel(level)
