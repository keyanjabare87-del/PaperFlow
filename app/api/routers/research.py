"""研究 Agent API：自然语言目标 → 可编辑计划 → 受控执行 → 证据轨迹。"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from app.api.dependencies import require_api_key
from app.api.errors import ApiError, ErrorCode
from app.research.service import ResearchService

router = APIRouter(prefix="/api/v1/research", tags=["research"], dependencies=[Depends(require_api_key)])

_SERVICE: ResearchService | None = None
_SERVICE_LOCK = threading.Lock()

#: SSE 事件统一落 SQLite（research_events 表），多 worker / 跨进程共享；
#: 游标用表自增 seq，不再依赖进程内数组下标。
_TERMINAL = {"completed", "cancelled", "failed", "awaiting_approval"}


def get_research_service() -> ResearchService:
    global _SERVICE
    if _SERVICE is None:
        with _SERVICE_LOCK:
            if _SERVICE is None:
                _SERVICE = ResearchService()
    return _SERVICE


def _reset_events(session_id: str) -> None:
    try:
        get_research_service().store.clear_events(session_id)
    except Exception:  # noqa: BLE001 - 事件清理失败不应阻断请求
        pass


def _append_event(session_id: str, event: dict[str, Any]) -> None:
    name = str(event.get("event") or "message")
    data = event.get("data")
    payload = data if isinstance(data, dict) else {k: v for k, v in event.items() if k != "event"}
    try:
        get_research_service().store.append_event(session_id, name, payload)
    except Exception:  # noqa: BLE001 - 事件写入失败不阻断业务
        pass


def _event_cursor(session_id: str, since: int) -> list[dict[str, Any]]:
    """返回 seq > since 的事件，并换算成与旧实现一致的 {event, data} 形状。"""
    try:
        rows = get_research_service().store.list_events(session_id, since=since)
    except Exception:  # noqa: BLE001
        return []
    return [{"seq": row["seq"], "event": row["event"], "data": row["data"]} for row in rows]


class ResearchCreateRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=2000, description="自然语言研究目标")


class ApproveRequest(BaseModel):
    approved_step_ids: list[str] | None = Field(default=None, max_length=20)
    modifications: list[dict[str, Any]] | None = Field(default=None, max_length=20)


class RunRequest(BaseModel):
    confirmed_side_effects: bool = Field(default=False, description="确认执行副作用步骤")
    max_steps: int = Field(default=8, ge=1, le=20)


class StepActionRequest(BaseModel):
    reason: str = Field(default="", max_length=300)
    params: dict[str, Any] | None = None


class ResumeRequest(BaseModel):
    checkpoint_id: str | None = Field(default=None, max_length=80)


class PreferenceRequest(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    value: Any = None


class CommandRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    confirmed: bool = Field(default=False, description="跳过/取消等需二次确认的指令")


class GenerationRequest(BaseModel):
    config_id: str | None = Field(default=None, max_length=120, description="显式模型配置 ID")
    force: bool = Field(default=False, description="强制重新生成，忽略已保存结果")
    use_model: bool = Field(default=True, description="是否调用模型；关闭则使用确定性模板")


@router.post("/sessions")
def create_session(request: ResearchCreateRequest) -> dict:
    service = get_research_service()
    session = service.create_session(request.goal)
    _reset_events(session["session_id"])
    _append_event(session["session_id"], {"event": "plan_ready", "data": session})
    return {"success": True, "data": session, "message": ""}


@router.get("/sessions")
def list_sessions() -> dict:
    return {"success": True, "data": get_research_service().list_sessions(), "message": ""}


@router.get("/sessions/{session_id}")
def get_session(session_id: str) -> dict:
    try:
        data = get_research_service().get_session(session_id)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/approve")
def approve(session_id: str, request: ApproveRequest) -> dict:
    try:
        data = get_research_service().approve_plan(
            session_id,
            approved_step_ids=request.approved_step_ids,
            modifications=request.modifications,
        )
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    _append_event(session_id, {"event": "plan_approved", "data": {"status": data["status"]}})
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/run")
def run(session_id: str, request: RunRequest) -> dict:
    """同步执行（步骤数有限）；前端通过 SSE 看实时进度。"""
    service = get_research_service()

    def progress(event: dict[str, Any]) -> None:
        _append_event(session_id, event)

    try:
        data = service.run(
            session_id,
            progress=progress,
            confirmed_side_effects=request.confirmed_side_effects,
            max_steps=request.max_steps,
        )
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(ErrorCode.INVALID_PARAM, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/cancel")
def cancel(session_id: str) -> dict:
    return {"success": True, "data": get_research_service().cancel(session_id), "message": ""}


@router.post("/sessions/{session_id}/steps/{step_id}/retry")
def retry_step(session_id: str, step_id: str, request: StepActionRequest) -> dict:
    try:
        data = get_research_service().retry_step(
            session_id, step_id, params=request.params
        )
    except (KeyError, ValueError) as exc:
        raise ApiError(ErrorCode.INVALID_PARAM, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/steps/{step_id}/skip")
def skip_step(session_id: str, step_id: str, request: StepActionRequest) -> dict:
    try:
        data = get_research_service().skip_step(session_id, step_id, request.reason)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/run_async")
def run_async(session_id: str, request: RunRequest) -> dict:
    """长任务走现有 TaskManager：返回 task_id，进度同时写入研究 SSE。"""
    from app.api.dependencies import get_state

    service = get_research_service()
    try:
        session = service.get_session(session_id)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    if session["status"] not in ("approved", "running", "paused", "awaiting_approval"):
        raise ApiError(ErrorCode.INVALID_PARAM, f"当前状态不允许执行：{session['status']}")

    confirmed = request.confirmed_side_effects
    max_steps = request.max_steps

    def runner(ctx: Any) -> dict[str, Any]:
        def progress(event: dict[str, Any]) -> None:
            _append_event(session_id, event)
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            detail = str(
                data.get("summary") or data.get("reason") or data.get("step_id") or ""
            )[:300]
            ctx.emit(detail or event.get("event", "step"), stage=event.get("event", "research"))

        result = service.run(
            session_id,
            progress=progress,
            confirmed_side_effects=confirmed,
            max_steps=max_steps,
            cancel_check=ctx.cancel_requested,
        )
        return {"session_id": session_id, "status": result["status"]}

    task = get_state().task_manager.submit(
        "research", {"session_id": session_id, "max_steps": max_steps}, runner
    )
    _append_event(session_id, {"event": "task_submitted", "data": {"task_id": task["task_id"]}})
    return {"success": True, "data": {"task_id": task["task_id"], "duplicate": task.get("duplicate", False)}, "message": ""}


@router.post("/sessions/{session_id}/pause")
def pause(session_id: str) -> dict:
    try:
        data = get_research_service().pause(session_id)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    _append_event(session_id, {"event": "paused", "data": {"status": data["status"]}})
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/resume")
def resume(session_id: str, request: ResumeRequest) -> dict:
    try:
        data = get_research_service().resume_session(session_id, checkpoint_id=request.checkpoint_id)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(ErrorCode.INVALID_PARAM, str(exc)) from exc
    _append_event(session_id, {"event": "resumed", "data": {"status": data["status"]}})
    return {"success": True, "data": data, "message": ""}


@router.get("/sessions/{session_id}/strategy")
def strategy(session_id: str) -> dict:
    try:
        service = get_research_service()
        service.get_session(session_id)
        data = service.store.latest_strategy(session_id) or {}
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.get("/sessions/{session_id}/memory")
def memory(session_id: str) -> dict:
    try:
        data = get_research_service().memory_snapshot(session_id)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/preferences")
def save_preference(session_id: str, request: PreferenceRequest) -> dict:
    try:
        data = get_research_service().save_preference(session_id, request.key, request.value)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(ErrorCode.INVALID_PARAM, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.get("/sessions/{session_id}/relations")
def relations(session_id: str) -> dict:
    try:
        session = get_research_service().get_session(session_id)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    data = {
        "relations": session["relations"],
        "note": (
            "当前数据源没有返回显式引用/被引边；主题相关不等于引用关系，不虚构引用边。"
            if not any(item.get("relation") in ("cites", "cited_by") for item in session["relations"])
            else "引用边仅来自工具显式返回；其他均为主题相关。"
        ),
    }
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/command")
def command(session_id: str, request: CommandRequest) -> dict:
    """自然语言指令：先返回预览，需确认的指令带 confirmed=true 再执行。"""
    try:
        data = get_research_service().apply_command(
            session_id, request.text, confirmed=request.confirmed
        )
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(ErrorCode.INVALID_PARAM, str(exc)) from exc
    if data["applied"]:
        _append_event(session_id, {"event": "command_applied", "data": data["command"]})
    return {"success": True, "data": data, "message": ""}


@router.get("/sessions/{session_id}/explain")
def explain(session_id: str) -> dict:
    try:
        data = get_research_service().explain(session_id)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.get("/sessions/{session_id}/synthesis")
def synthesis(session_id: str) -> dict:
    """事实 / 推断 / 建议分离的结果综合。"""
    try:
        data = get_research_service().synthesize(session_id)
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/narrative")
def generate_narrative(session_id: str, request: GenerationRequest) -> dict:
    """显式生成长文综述；模型失败自动回退确定性模板，不编造证据。"""
    try:
        data = get_research_service().generate_long_narrative(
            session_id, config_id=request.config_id, force=request.force,
            use_model=request.use_model,
        )
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(ErrorCode.INVALID_PARAM, str(exc)) from exc
    _append_event(
        session_id,
        {"event": "narrative_generated", "data": {
            "source": data["source"], "fallback_reason": data.get("fallback_reason", "")
        }},
    )
    return {"success": True, "data": data, "message": ""}


@router.post("/sessions/{session_id}/conflicts/analyze")
def analyze_conflicts(session_id: str, request: GenerationRequest) -> dict:
    """显式执行跨语言语义冲突判定；模型引文不与账本逐字匹配即丢弃。"""
    try:
        data = get_research_service().analyze_semantic_conflicts(
            session_id, config_id=request.config_id, force=request.force,
            use_model=request.use_model,
        )
    except KeyError as exc:
        raise ApiError(ErrorCode.NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(ErrorCode.INVALID_PARAM, str(exc)) from exc
    _append_event(
        session_id,
        {"event": "conflicts_analyzed", "data": {"accepted": len(data["items"])}},
    )
    return {"success": True, "data": data, "message": ""}


@router.get("/citations")
def citation_graph(
    identifier: str = Query(min_length=1, max_length=300, description="OpenAlex ID / DOI / 标题"),
    direction: str = Query(default="both", pattern="^(out|in|both)$"),
    limit: int = Query(default=20, ge=1, le=50),
    session_id: str | None = Query(default=None, max_length=120),
) -> dict:
    """真实引用图（OpenAlex）。数据源不提供时返回 available=false，不虚构引用边。"""
    try:
        data = get_research_service().citation_graph(
            identifier, direction=direction, limit=limit, session_id=session_id
        )
    except (KeyError, ValueError) as exc:
        raise ApiError(ErrorCode.INVALID_PARAM, str(exc)) from exc
    return {"success": True, "data": data, "message": ""}


@router.get("/sessions/{session_id}/events")
async def events(
    session_id: str,
    since: int = Query(default=0, ge=0),
    interval: float = Query(default=0.5, ge=0.2, le=5),
) -> EventSourceResponse:
    """SSE：按游标推送新增事件；断线重连传 ``since`` 即可继续，不丢事件。

    事件内容已经过执行器脱敏（无绝对路径/内部堆栈）。终态后再推一次快照并关闭。
    """

    async def generator():
        # 事件已落库：多 worker / 跨进程都能读到同一份事件流。
        # 若库里没有事件（旧会话或重建前），从持久化步骤生成等价事件。
        if not _event_cursor(session_id, 0):
            try:
                snapshot = get_research_service().get_session(session_id)
                for step in snapshot["steps"]:
                    if step.get("started_at"):
                        _append_event(session_id, {"event": "step_started", "data": {
                            "session_id": session_id, "step_id": step["step_id"],
                            "tool": step["tool"], "objective": step["objective"],
                        }})
                    if step.get("ended_at"):
                        _append_event(session_id, {"event": "step_finished", "data": {
                            "session_id": session_id, "step_id": step["step_id"],
                            "tool": step["tool"], "ok": step["status"] == "completed",
                            "summary": step.get("result_summary") or step.get("error") or "",
                        }})
            except KeyError:
                pass

        cursor = since
        while True:
            new_events = _event_cursor(session_id, cursor)
            for item in new_events:
                yield {
                    "event": item.get("event", "message"),
                    "data": json.dumps(item.get("data", {}), ensure_ascii=False),
                }
                # 用库里的自增 seq 推进游标，而不是数组下标
                cursor = max(cursor, int(item.get("seq") or cursor))
            try:
                session = get_research_service().get_session(session_id)
                status = session["status"]
            except KeyError:
                yield {"event": "done", "data": json.dumps({"error": "SESSION_NOT_FOUND"})}
                return
            if status in _TERMINAL and not new_events:
                yield {
                    "event": "done",
                    "data": json.dumps({"status": status, "session_id": session_id}, ensure_ascii=False),
                }
                return
            await asyncio.sleep(interval)

    return EventSourceResponse(generator())
