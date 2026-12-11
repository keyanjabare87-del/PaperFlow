"""Agent 对话接口：自然语言 → 工具调用 → 结果。

对应任务书"模拟真实用户使用"：本接口是自然语言交互的入口，
前端「AI 助手 → Agent 对话」页签直接调用它。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.api.dependencies import require_api_key
from app.api.errors import ApiError, ErrorCode
from app.api.services.agent_service import AgentService
from app.graph.agent_nodes import AgentModelUnsupportedError, resolve_agent_model_config
from app.llm.base import LLMError

router = APIRouter(prefix="/api/v1/agent", tags=["agent"], dependencies=[Depends(require_api_key)])

#: 进程内共享的 Agent 服务（checkpoint 持久化到 SQLite）
_SERVICE: AgentService | None = None


def get_agent_service() -> AgentService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = AgentService()
    return _SERVICE


class AgentChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000, description="自然语言指令")
    session_id: str | None = Field(default=None, max_length=120, description="会话 ID（多轮续聊）")
    model_config_id: str | None = Field(
        default=None, max_length=64, description="本次使用的模型配置（可选，默认本地）"
    )


@router.post("/chat")
def agent_chat(
    request: AgentChatRequest,
    service: AgentService = Depends(get_agent_service),
) -> dict:
    """执行一轮 Agent 对话。

    返回：最终回答、会话 ID、工具调用轨迹（工具名/参数/结果摘要）。
    本地模型 + 本地工具链，数据不出本机；指定云端模型时需用户主动选择。

    Raises:
        ApiError: 指定的模型配置不能用于 Agent（422）、不存在/已禁用（422）、
            或对话超时（504）。
    """
    # 提前校验：Agent 只支持本地 Ollama。不校验的话，agent_nodes 会把云端模型名
    # 发给本地 Ollama（404），或静默回退到 qwen3:4b——UI 显示云端、实际跑本地，
    # 隐私预期相反。
    if request.model_config_id:
        try:
            resolve_agent_model_config(request.model_config_id)
        except AgentModelUnsupportedError as exc:
            raise ApiError(ErrorCode.MODEL_CAPABILITY_UNSUPPORTED, str(exc)) from exc
        except LLMError as exc:
            raise ApiError(ErrorCode.MODEL_CONFIG_INVALID, str(exc)) from exc

    result = service.chat(
        request.message,
        session_id=request.session_id,
        model_config_id=request.model_config_id,
    )
    if result.get("timeout"):
        raise ApiError(
            ErrorCode.MODEL_TIMEOUT,
            result.get("error") or "Agent 对话超时",
            details={"steps": result.get("steps") or [], "session_id": result.get("session_id")},
        )
    if not result.get("success"):
        # 失败必须走标准错误信封（HTTP 500 + error_code/message）。
        # 此前返回 HTTP 200 + success=false，前端 client.ts 只检查 success，
        # 把 error_code/message 全部丢掉，用户只看到"后端返回了非成功响应"（BUG-18）。
        raise ApiError(
            ErrorCode.AGENT_FAILED,
            result.get("error") or "Agent 执行失败",
            details={
                "steps": result.get("steps") or [],
                "session_id": result.get("session_id"),
                "tool_count": result.get("tool_count", 0),
            },
        )
    return {
        "success": True,
        "data": {
            "message": result.get("message") or "",
            "session_id": result.get("session_id"),
            "steps": result.get("steps") or [],
            "tool_count": result.get("tool_count", 0),
        },
        "message": "",
    }


@router.get("/tools")
def agent_tools(service: AgentService = Depends(get_agent_service)) -> dict:
    """列出 Agent 可用工具（名称 + 说明），用于前端展示能力边界。"""
    tools = service.list_tools()
    return {
        "success": True,
        "data": {"tools": tools, "total": len(tools)},
        "message": "",
    }
