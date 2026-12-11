"""任务管理接口：查询 / 列表 / 取消 / 恢复 / SSE 事件流。"""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sse_starlette.sse import EventSourceResponse

from app.api.dependencies import get_state, require_api_key
from app.api.services.api_service import STAGE_LABELS_EN, PaperFlowApi

router = APIRouter(prefix="/api/v1/tasks", tags=["tasks"], dependencies=[Depends(require_api_key)])

_TERMINAL = ("completed", "failed", "cancelled")


def _task_view(row: dict) -> dict:
    """统一任务视图：生命周期字段 + 双语阶段标签（Phase 6）。"""
    started = row.get("started_at")
    completed = row.get("completed_at")
    duration = None
    if started and completed:
        try:
            from datetime import datetime

            fmt = lambda x: datetime.fromisoformat(str(x))
            duration = round((fmt(completed) - fmt(started)).total_seconds(), 2)
        except ValueError:
            pass
    stage = row.get("stage") or ""
    errors = row.get("errors") or []
    first_error = errors[0] if errors and isinstance(errors[0], dict) else {}
    return {
        **row,
        "stage_label_en": STAGE_LABELS_EN.get(stage, ""),
        "started_at": started,
        "completed_at": completed,
        "duration": duration,
        "result_summary": row.get("result_summary"),
        "error_message": (row.get("message") or "") if row.get("status") == "failed" else "",
        "last_updated_at": row.get("heartbeat_at") or row.get("updated_at"),
        "failure_stage": first_error.get("stage", "") if row.get("status") == "failed" else "",
        "retryable": bool(first_error.get("retryable")) if row.get("status") == "failed" else False,
        "recommended_action": first_error.get("recommended_action", "") if row.get("status") == "failed" else "",
    }


@router.get("")
def list_tasks(
    status: str | None = Query(
        default=None,
        description="按状态过滤：pending/running/completed/failed/cancelled",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    api: PaperFlowApi = Depends(get_state),
) -> dict:
    """列出任务（按创建时间倒序）。"""
    items = [_task_view(row) for row in api.list_tasks(status=status, limit=limit)]
    data = {"items": items, "total": len(items)}
    return {"success": True, "data": data, "message": ""}


@router.get("/{task_id}")
def get_task(task_id: str, api: PaperFlowApi = Depends(get_state)) -> dict:
    """查询单个任务：状态 / 当前阶段（双语标签）/ 进度行 / 结果摘要 / 错误 / 生命周期。

    字段说明（Phase 6）：`started_at`、`completed_at`、`duration`（秒）、
    `result_summary`（成功/失败数量等稳定摘要）、`error_message`（失败时的原因）、
    `duplicate`（本次查询为幂等合并时为 true）。
    """
    data = _task_view(api.get_task(task_id))
    return {"success": True, "data": data, "message": ""}


@router.get("/{task_id}/events")
async def task_events(
    task_id: str,
    api: PaperFlowApi = Depends(get_state),
    interval: float = Query(default=0.5, ge=0.2, le=5),
) -> EventSourceResponse:
    """SSE 事件流：按 0.5s（可调）间隔推送任务状态/阶段/最新进度，终态后自动关闭。

    事件类型：
    - `status`：{status, current_stage, stage_label_en, message}
    - `progress`：{lines: [自上次推送以来的新增进度行]}
    - `progress_reset`：{lines, dropped}——服务端进度窗口已截断、丢弃了客户端
      未见过的行；客户端应**替换**而不是追加
    - `done`：终态快照（含 result_summary），随后连接关闭。

    游标用 ``progress_seq``（单调递增的总行数）而不是 ``len(progress)``：
    ``progress`` 数组会被截断到 ``progress_max_lines``，长度到上限后不再增长，
    用长度做游标会让 ``progress[last_len:]`` 恒为空——前端在最耗时的阶段
    看到进度静止，误以为卡死并重新提交（BUG-04）。
    """
    state = get_state()

    async def _generator():
        last_seq = 0
        while True:
            try:
                row = state.task_manager.get(task_id)
            except Exception:
                yield {"event": "done", "data": json.dumps({"error": "TASK_NOT_FOUND"})}
                return
            progress = row.get("progress") or []
            seq = int(row.get("progress_seq") or 0)
            pending = seq - last_seq
            payload = {
                "task_id": row["task_id"],
                "status": row["status"],
                "current_stage": row.get("stage") or "",
                "stage_label_en": STAGE_LABELS_EN.get(row.get("stage") or "", ""),
                "message": row.get("message") or "",
                "last_updated_at": row.get("heartbeat_at") or row.get("updated_at"),
                "progress_seq": seq,
            }
            yield {"event": "status", "data": json.dumps(payload, ensure_ascii=False)}
            if pending > 0:
                if pending <= len(progress):
                    new_lines = progress[len(progress) - pending:]
                    yield {
                        "event": "progress",
                        "data": json.dumps({"lines": new_lines, "seq": seq}, ensure_ascii=False),
                    }
                else:
                    # 服务端窗口已滚动，客户端错过了 dropped 行：让它用当前窗口重置，
                    # 而不是静默丢进度（静默丢失会让用户以为任务卡死）。
                    yield {
                        "event": "progress_reset",
                        "data": json.dumps(
                            {"lines": progress, "dropped": pending - len(progress), "seq": seq},
                            ensure_ascii=False,
                        ),
                    }
                last_seq = seq
            if row["status"] in _TERMINAL:
                yield {
                    "event": "done",
                    "data": json.dumps(
                        {
                            "status": row["status"],
                            "result_summary": row.get("result_summary"),
                            "errors": row.get("errors") or [],
                        },
                        ensure_ascii=False,
                    ),
                }
                return
            await asyncio.sleep(interval)

    return EventSourceResponse(_generator())


@router.post("/{task_id}/cancel")
def cancel_task(task_id: str, api: PaperFlowApi = Depends(get_state)) -> dict:
    """取消任务。

    - `pending`：直接取消（尚未开始）；
    - `running` 的 **download** 任务：协作式取消，当前论文完成后停止；
    - 其余运行中任务暂不支持取消（LangGraph 单次 invoke 阻塞），返回 409。
    """
    data = api.cancel_task(task_id)
    return {"success": True, "data": data, "message": ""}


@router.post("/{task_id}/resume")
def resume_task(task_id: str, api: PaperFlowApi = Depends(get_state)) -> dict:
    """从 checkpoint 恢复失败的 pipeline 任务（新任务继承原 thread_id）。"""
    data = api.resume_task(task_id)
    return {
        "success": True,
        "data": {"task_id": data["task_id"], "status": data["status"], "kind": data["kind"]},
        "message": f"已从任务 {task_id} 的断点创建恢复任务",
    }
