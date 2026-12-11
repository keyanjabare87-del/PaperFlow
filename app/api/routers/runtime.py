"""Agent Runtime API：统一运行入口与 trace 查询。

与 /api/v1/research/* 并存，返回结构中的 result.synthesis 与研究 API 同结构，
前端零改动即可消费。
"""

from __future__ import annotations

import threading
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.dependencies import require_api_key
from app.api.errors import ApiError, ErrorCode
from app.runtime import AgentRuntime
from app.runtime.budget import RuntimeBudget

router = APIRouter(prefix="/api/v1/runtime", tags=["runtime"], dependencies=[Depends(require_api_key)])

_SERVICE: AgentRuntime | None = None
_LOCK = threading.Lock()


def get_runtime() -> AgentRuntime:
    global _SERVICE
    if _SERVICE is None:
        with _LOCK:
            if _SERVICE is None:
                _SERVICE = AgentRuntime()
    return _SERVICE


class RuntimeRunRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=2000, description="自然语言研究目标")
    auto_approve: bool = Field(default=True, description="是否自动批准计划（只读步骤）")
    confirmed_side_effects: bool = Field(default=False, description="显式确认副作用步骤")
    max_agent_iterations: int = Field(default=8, ge=1, le=32)
    max_model_calls: int = Field(default=24, ge=1, le=128)
    max_tool_calls: int = Field(default=24, ge=1, le=128)
    max_retries: int = Field(default=2, ge=0, le=8)
    token_budget: int | None = Field(default=None, ge=1)
    task_timeout_s: float = Field(default=300.0, ge=10.0, le=3600.0)


@router.post("/runs")
def run(request: RuntimeRunRequest) -> dict:
    """启动一个受预算约束的完整 Agent 循环。"""
    budget = RuntimeBudget(
        max_agent_iterations=request.max_agent_iterations,
        max_model_calls=request.max_model_calls,
        max_tool_calls=request.max_tool_calls,
        max_retries=request.max_retries,
        token_budget=request.token_budget,
        task_timeout_s=request.task_timeout_s,
    )
    data = get_runtime().start(
        request.goal,
        budget=budget,
        auto_approve=request.auto_approve,
        confirmed_side_effects=request.confirmed_side_effects,
    )
    return {"success": True, "data": data, "message": ""}


@router.get("/traces/{trace_id}")
def get_trace(trace_id: str) -> dict:
    data = get_runtime().trace(trace_id)
    if data is None:
        raise ApiError(ErrorCode.NOT_FOUND, f"trace 不存在：{trace_id}")
    return {"success": True, "data": data, "message": ""}


@router.get("/tools")
def list_tools() -> dict:
    """统一 Tool Registry 元数据（供前端与审计查看）。"""
    return {"success": True, "data": get_runtime().tools.describe(), "message": ""}
