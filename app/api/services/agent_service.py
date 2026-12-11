"""Agent 服务：把既有 LangGraph Agent 暴露成可调用的会话能力。

设计要点
--------
- **复用既有图**：``app.graph.agent_workflow.build_agent_graph``（记忆检索 → agent →
  工具 → 记忆沉淀），不新建第二套 Agent。
- **会话可续**：用 SqliteSaver 做 checkpoint，``session_id`` 即 thread_id，
  同一会话的多轮对话能记住上文。
- **工具调用可见**：返回每一步的工具名与参数摘要，让前端能展示"执行进度"
  与"哪一步失败"。
- **模型可选**：请求级 ``model_config_id`` 通过 ContextVar 传入节点，
  不改变全局默认；本地优先，不自动切云。
"""

from __future__ import annotations

import contextvars
import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.graph.agent_nodes import (
    AgentContextOverflowError,
    reset_requested_model,
    set_requested_model,
)
from app.graph.agent_workflow import build_agent_graph

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CHECKPOINT = PROJECT_ROOT / "data" / "api" / "agent_checkpoints.sqlite"

#: 单次对话允许的最大工具调用轮次（防止模型死循环）
MAX_STEPS = 8

#: 单轮对话的墙钟上限（秒）。
#: ``recursion_limit`` 只限步数不限时间：8 轮 × 最坏每轮 300s ≈ 40 分钟，
#: 前端 600s 超时后后端仍在跑，并持续占用本地 LLM 槽位与 FastAPI 线程池线程。
DEFAULT_TIMEOUT = float(os.environ.get("PAPERFLOW_AGENT_TIMEOUT", "300") or 300)


#: 工具**真实失败**的内容前缀。
#:
#: - 项目工具用中文 ``TOOL_ERROR_PREFIX``（``"错误："``）
#: - LangGraph ``ToolNode`` 对无效工具调用生成英文 ``"Error: ..."``
#:   / ``"Error executing tool ..."``
#:
#: 判定**只看显式前缀，不看措辞**：业务上的空结果（"文献库中没有符合条件的论文。"）
#: 与正常拒答（"论文中未找到依据。"）都是工具**成功执行**的结果，不能被误判为失败。
#: 此前用 ``content.startswith("错误")`` 判定，而工具里没有任何返回以"错误"开头，
#: 导致 ok 恒为 True——真实失败（分类失败、查询异常）也显示为成功。
_TOOL_ERROR_PREFIXES = ("错误：", "错误:", "Error:", "Error executing tool")


def _tool_result_ok(content: str) -> bool:
    """判断工具结果是否为真实失败（而非空结果 / 正常拒答）。"""
    text = (content or "").lstrip()
    return not text.startswith(_TOOL_ERROR_PREFIXES)


def _collect_steps(messages: list[Any]) -> tuple[list[dict[str, Any]], str]:
    """从消息序列中提取工具调用轨迹与最终回答。"""
    steps: list[dict[str, Any]] = []
    answer = ""
    for item in messages:
        if isinstance(item, AIMessage):
            tool_calls = getattr(item, "tool_calls", None) or []
            content = str(getattr(item, "content", "") or "")
            if tool_calls:
                for call in tool_calls:
                    steps.append(
                        {
                            "type": "tool_call",
                            "tool": call.get("name"),
                            "args": call.get("args") or {},
                            "id": call.get("id"),
                        }
                    )
            if content.strip():
                answer = content.strip()
        elif isinstance(item, ToolMessage):
            steps.append(
                {
                    "type": "tool_result",
                    "tool": getattr(item, "name", ""),
                    "id": getattr(item, "tool_call_id", ""),
                    "content": str(getattr(item, "content", ""))[:1200],
                    "ok": _tool_result_ok(str(getattr(item, "content", ""))),
                }
            )
    return steps, answer


class AgentService:
    """Agent 会话服务（进程内单例由 API 层持有）。"""

    def __init__(
        self,
        checkpoint_db: Path | str | None = None,
        *,
        timeout: float | None = None,
    ) -> None:
        self.checkpoint_db = Path(checkpoint_db or DEFAULT_CHECKPOINT)
        self.checkpoint_db.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._graph = None
        self._saver = None
        #: 保持 SQLite 连接上下文存活（from_conn_string 是上下文管理器）
        self._stack = ExitStack()
        #: 单轮对话墙钟上限（秒）
        self._timeout = float(DEFAULT_TIMEOUT if timeout is None else timeout)
        self._executor: ThreadPoolExecutor | None = None

    def _ensure_executor(self) -> ThreadPoolExecutor:
        """对话执行用的线程池（把 ``graph.invoke`` 移出 FastAPI 请求线程）。"""
        if self._executor is None:
            with self._lock:
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=4, thread_name_prefix="paperflow-agent"
                    )
        return self._executor

    def shutdown(self, wait: bool = False) -> None:
        """释放线程池与 checkpoint 连接（进程退出或测试清理时调用）。"""
        if self._executor is not None:
            self._executor.shutdown(wait=wait)
            self._executor = None
        self._stack.close()

    # ---------------------------- 图 ---------------------------- #

    def _ensure_graph(self):  # noqa: ANN202
        if self._graph is not None:
            return self._graph
        with self._lock:
            if self._graph is not None:
                return self._graph
            from langgraph.checkpoint.sqlite import SqliteSaver

            self._saver = self._stack.enter_context(
                SqliteSaver.from_conn_string(str(self.checkpoint_db))
            )
            self._graph = build_agent_graph(checkpointer=self._saver)
            return self._graph

    def _recover_messages(self, graph: Any, invoke_config: dict[str, Any]) -> list[Any]:
        """从 checkpoint 捞回已执行的消息（失败路径专用）。

        ``graph.invoke`` 抛异常时不会返回 state，但已执行的工具调用轨迹已经写进
        SqliteSaver checkpoint。不捞回来的话，用户既看不到结果，也不知道哪些
        副作用（下载论文、修改元数据、重建索引）已经发生——可能重复提交。
        """
        try:
            snapshot = graph.get_state(invoke_config)
        except Exception as exc:  # noqa: BLE001 - 恢复失败不应掩盖原始错误
            logger.warning("从 checkpoint 恢复工具轨迹失败：%s: %s", type(exc).__name__, exc)
            return []
        values = getattr(snapshot, "values", None)
        if not isinstance(values, dict):
            return []
        messages = values.get("messages")
        return list(messages) if messages else []

    # ---------------------------- 对话 ---------------------------- #

    def chat(
        self,
        message: str,
        *,
        session_id: str | None = None,
        model_config_id: str | None = None,
        max_steps: int = MAX_STEPS,
    ) -> dict[str, Any]:
        """执行一轮对话，返回答案 + 工具调用轨迹。"""
        text = (message or "").strip()
        if not text:
            return {"success": False, "error": "消息不能为空", "steps": [], "session_id": session_id or ""}

        session = session_id or f"session-{uuid.uuid4().hex[:12]}"
        graph = self._ensure_graph()

        invoke_config = {
            "configurable": {"thread_id": session},
            "recursion_limit": max(4, max_steps * 2),
        }

        token = set_requested_model(model_config_id)
        state: Any = {}
        error = ""
        timed_out = False
        try:
            executor = self._ensure_executor()

            def _run() -> Any:
                return graph.invoke(
                    {"messages": [HumanMessage(content=text)]},
                    config=invoke_config,
                )

            # ContextVar **不跨线程传播**：必须把当前上下文复制到 worker 线程，
            # 否则 agent_node 读不到 model_config_id（BUG-07 与 BUG-08 的交互陷阱）。
            context = contextvars.copy_context()
            future = executor.submit(context.run, _run)
            try:
                state = future.result(timeout=self._timeout)
            except FuturesTimeoutError:
                timed_out = True
                error = f"Agent 对话超时（超过 {self._timeout:.0f}s），已停止等待"
                logger.warning(
                    "session=%s Agent 对话超时；worker 线程无法强制终止，"
                    "会继续运行到完成并占用本地 LLM 槽位",
                    session,
                )
        except AgentContextOverflowError as exc:
            # 上下文溢出是**用户可修复**的问题（缩短问题/清空会话/调大窗口），
            # 不加异常类名前缀，直接把可操作建议返回给前端。
            error = str(exc)
            logger.warning("session=%s 上下文溢出：%s", session, exc)
        except Exception as exc:  # noqa: BLE001 - 模型/工具异常统一转成可读错误
            error = f"{type(exc).__name__}: {exc}"
        finally:
            reset_requested_model(token)

        messages = state.get("messages", []) if isinstance(state, dict) else []
        if error:
            # 图执行中途失败：优先用 checkpoint 里已落盘的消息，保证已执行的
            # 工具调用可见（而不是返回空 steps，让副作用变成"黑盒"）。
            recovered = self._recover_messages(graph, invoke_config)
            if recovered:
                messages = recovered

        steps, answer = _collect_steps(list(messages))
        tool_count = sum(1 for step in steps if step["type"] == "tool_call")

        if error:
            return {
                "success": False,
                "error": error,
                "timeout": timed_out,
                "steps": steps,
                "tool_count": tool_count,
                "session_id": session,
            }

        return {
            "success": True,
            "session_id": session,
            "message": answer,
            "steps": steps,
            "tool_count": tool_count,
        }

    def list_tools(self) -> list[dict[str, str]]:
        """列出可用工具（名称 + 说明），便于前端展示"能做什么"。"""
        from app.tools.paper_tools import TOOLS

        result: list[dict[str, str]] = []
        for item in TOOLS:
            description = (getattr(item, "description", "") or "").strip()
            result.append({"name": getattr(item, "name", ""), "description": description})
        return result


__all__ = ["AgentService", "MAX_STEPS"]
