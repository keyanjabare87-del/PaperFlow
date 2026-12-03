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
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def build_legacy_chat_model(
    *,
    json_mode: bool = False,
    temperature: float = 0.0,
) -> Any:
    """构造旧链路使用的 ``ChatOllama``（模型名来自本地路由配置）。"""
    from langchain_ollama import ChatOllama

    from app.llm.router import get_router

    route = get_router().resolve("medium")
    logger.debug("旧链路使用本地模型：%s（json_mode=%s）", route.model, json_mode)
    kwargs: dict[str, Any] = {"model": route.model, "temperature": temperature}
    if json_mode:
        kwargs["format"] = "json"
    return ChatOllama(**kwargs)


__all__ = ["build_legacy_chat_model"]
