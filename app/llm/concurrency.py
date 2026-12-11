"""本地推理并发闸门（6GB 显存保护）。

为什么单独成模块
----------------
闸门原本私有于 :mod:`app.llm.client`，但 Agent / Memory / 旧 RAG 链路走的是
``langchain_ollama.ChatOllama``——它用 httpx **直连 Ollama，完全不经过 client.py**，
因此不受闸门保护。两个推理并发会 OOM 或把显存挤到 CPU offload（降速 10~100 倍）。

实测 RTX 3060 Laptop 6GB 下 qwen3:4b@16k 占用约 5.4GB，GPU 峰值 5727/6144MB，
**没有并发推理余量**。因此进程内默认只允许 1 个生成请求，其余排队（而不是失败）。

提取到独立模块后，:mod:`app.llm.legacy` 可以在不引入循环导入的前提下复用同一个信号量，
从而让 ``ChatOllama`` 与 ``OllamaClient`` 共享同一把闸门。

注意
----
- 这是**进程级**限制；如果将来用多 worker 启动，需要改为跨进程信号量。
- ``OllamaError`` 定义在 :mod:`app.llm.client`，而 client 又依赖本模块，
  因此超时错误用**延迟导入**构造，避免模块级循环导入。
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import Iterator

#: 进程内允许的本地推理并发数（默认 1：6GB 显存没有并发余量）
LOCAL_SLOTS = max(1, int(os.environ.get("PAPERFLOW_LOCAL_LLM_CONCURRENCY", "1") or 1))
#: 排队等待上限（秒）；超时抛可读错误，不静默失败
QUEUE_TIMEOUT = float(os.environ.get("PAPERFLOW_LOCAL_LLM_QUEUE_TIMEOUT", "600") or 600)

#: 全进程共享的信号量——OllamaClient 与 ChatOllama 必须用同一把
SEMAPHORE = threading.BoundedSemaphore(LOCAL_SLOTS)


def _queue_timeout_error(timeout: float) -> Exception:
    """构造排队超时错误（延迟导入 OllamaError 以避免循环导入）。"""
    from app.llm.client import OllamaError

    return OllamaError(
        f"本地模型队列等待超过 {timeout:.0f}s（并发上限 {LOCAL_SLOTS}）；"
        "请减少并发任务，或调大 PAPERFLOW_LOCAL_LLM_QUEUE_TIMEOUT",
        retryable=False,
        code="RATE_LIMITED",
    )


@contextmanager
def local_slot(
    semaphore: threading.BoundedSemaphore | None = None,
    timeout: float | None = None,
) -> Iterator[None]:
    """获取本地生成槽位；超时抛可读错误（不静默失败）。

    Args:
        semaphore: 覆盖默认信号量（``client.py`` 用它保持模块级名字可被测试 patch）。
        timeout: 覆盖默认排队上限（秒）。
    """
    active = SEMAPHORE if semaphore is None else semaphore
    wait = QUEUE_TIMEOUT if timeout is None else timeout

    acquired = active.acquire(timeout=wait)
    if not acquired:
        raise _queue_timeout_error(wait)
    try:
        yield
    finally:
        active.release()


__all__ = ["LOCAL_SLOTS", "QUEUE_TIMEOUT", "SEMAPHORE", "local_slot"]
