"""旧 LangChain 链路的兼容工厂（**不是**新代码的推荐入口）。

背景
----
项目里还有三条离线旧链路直接构造 ``ChatOllama``：

- ``app/graph/agent_nodes.py``（LangGraph 工具调用 demo）
- ``app/memory/manager.py``（长期记忆抽取）
- ``app/rag/qa_chain.py``（RAG CLI）

它们**不在 FastAPI / 新 workflow 调用链上**（已核对：`app.graph` 无外部引用，
`qa_chain` 仅被 `app/rag/run_qa.py` 使用）。这些模块依赖 LangChain 的
``.invoke()`` / ``.bind_tools()`` 接口，直接换成统一 Provider 会改变契约、
且 Tool Calling 的模型差异未验证，因此**不做机械替换**。

本工厂只做一件事：把硬编码的 ``qwen3:4b`` 收敛到模型路由的本地配置
（``PAPERFLOW_MODEL_MEDIUM`` 仍可覆盖），避免三处各写一份模型名。

边界
----
- 只支持 Ollama（``ChatOllama`` 本身就是 Ollama 协议）；
  **不会**读取云端配置，也不会把旧链路流量发到第三方。
- 新功能请使用 ``app.llm.model_router.get_model_router().client_for(task)``。

并发闸门
--------
``ChatOllama`` 用 httpx 直连 Ollama，**不经过** :mod:`app.llm.client`，
因此原本完全不受 6GB 显存闸门保护——Agent 对话与后台分析任务并发推理会 OOM
或把显存挤到 CPU offload（降速 10~100 倍）。本模块返回的模型已纳入
:mod:`app.llm.concurrency` 的同一把信号量，与 ``OllamaClient`` 串行排队。
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)

#: 单次 LLM 调用的 HTTP 超时（秒）。
#: ``ChatOllama`` 默认**不设超时**，Ollama 无响应时会无限等待——配合 Agent
#: 无请求级超时（BUG-08），最坏会占用 FastAPI 线程池 40 分钟。
DEFAULT_HTTP_TIMEOUT = float(os.environ.get("PAPERFLOW_LEGACY_LLM_TIMEOUT", "120") or 120)


@lru_cache(maxsize=1)
def _gated_chat_ollama_cls() -> type:
    """构造受本地并发闸门保护的 ``ChatOllama`` 子类。

    覆盖 4 个内部生成方法（同步 + 异步 + 流式），让它们与 ``OllamaClient``
    共享 :mod:`app.llm.concurrency` 的同一把信号量。

    用 ``lru_cache`` 保证全进程只有一个子类——``build_legacy_chat_model`` 会被
    反复调用（模块导入时 + 每个 Agent 请求的 ``_resolve_client``）。
    """
    from langchain_ollama import ChatOllama

    from app.llm.concurrency import local_slot

    class GatedChatOllama(ChatOllama):
        """推理调用纳入本地并发闸门的 ChatOllama。"""

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN202
            with local_slot():
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

        def _stream(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN202
            # 槽位在整个迭代期间持有：流式生成同样是显存占用期
            with local_slot():
                yield from super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)

        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN202
            # 项目当前没有 async 调用路径，此处为防御。
            # 注意：同步信号量会阻塞事件循环；若将来引入 async 调用，需改为 asyncio.Semaphore。
            with local_slot():
                return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)

        async def _astream(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN202
            with local_slot():
                async for chunk in super()._astream(
                    messages, stop=stop, run_manager=run_manager, **kwargs
                ):
                    yield chunk

    return GatedChatOllama


def build_legacy_chat_model(
    *,
    json_mode: bool = False,
    temperature: float = 0.0,
    model_name: str | None = None,
    num_predict: int | None = None,
    timeout: float | None = None,
) -> Any:
    """构造旧链路使用的 ``ChatOllama``（已纳入本地并发闸门 + 显式 HTTP 超时）。

    ``model_name`` 用于请求级模型选择（Agent 的 HTTP 入口）；缺省取本地路由配置，
    保持旧调用方行为不变。
    """
    from app.llm.router import get_router

    route = get_router().resolve("medium")
    model = model_name or route.model
    logger.debug("旧链路使用本地模型：%s（json_mode=%s）", model, json_mode)
    kwargs: dict[str, Any] = {
        "model": model,
        "temperature": temperature,
        # 传给 ollama.Client -> httpx.Client 的超时；不设则无限等待
        "client_kwargs": {
            "timeout": float(DEFAULT_HTTP_TIMEOUT if timeout is None else timeout)
        },
    }
    if num_predict:
        # 限制单次生成长度：否则小模型可能长时间停不下来（实测有一轮生成 19 分钟）
        kwargs["num_predict"] = int(num_predict)
    if json_mode:
        kwargs["format"] = "json"
    return _gated_chat_ollama_cls()(**kwargs)


__all__ = ["build_legacy_chat_model"]
