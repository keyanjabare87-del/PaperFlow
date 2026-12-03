"""结构化事件日志与结果摘要（Phase 6）。

可观测性链条：**Dify → FastAPI → Service → LangGraph → Ollama** 通过同一对
``request_id``（HTTP 中间件生成）/``task_id``（任务线程设置）串联：

- FastAPI：中间件记 ``http.request``（含 request_id、路径、状态、耗时）；
- TaskManager：记 ``task.started/completed/failed/cancelled``（task_id、类型、耗时）；
- Service：``current_caller`` 标签（analysis/classification/qa…）；
- LangGraph：节点 emit 进入任务 progress 行（用户可见），阶段键进 stage；
- Ollama：``usage.jsonl``（task_id + caller + tokens + 秒）。

脱敏原则：事件日志**只记参数键名、状态、耗时与错误码**，
不记参数值、不记用户问题原文、不记 API Key。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.discovery.config import PROJECT_ROOT, load_env_file

load_env_file()

_EVENT_FILE = PROJECT_ROOT / "data" / "api" / "logs" / "events.jsonl"
_lock = threading.Lock()
_json_logger = logging.getLogger("paperflow.events")


def _init_logger() -> None:
    _json_logger.setLevel(15)  # 自定义事件级别（无条件，避免测试注入 handler 时漏设）
    if not _json_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        _json_logger.addHandler(handler)
        _json_logger.propagate = False


def log_event(
    event: str,
    *,
    task_id: str | None = None,
    request_id: str | None = None,
    task_type: str | None = None,
    module: str | None = None,
    operation: str | None = None,
    duration_s: float | None = None,
    status: str | None = None,
    error: str | None = None,
    error_message: str | None = None,
    params_keys: list[str] | None = None,
    summary: dict[str, Any] | None = None,
    stage: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """写一条结构化事件（stdout JSON 行 + events.jsonl）。失败不影响业务。"""
    _init_logger()
    payload: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "event": event,
        "request_id": request_id or "",
        "task_id": task_id or "",
        "task_type": task_type or "",
        "module": module or "",
        "operation": operation or "",
        "stage": stage or "",
        "duration_s": round(duration_s, 3) if duration_s is not None else None,
        "status": status or "",
        "error": error or "",
        "error_message": (error_message or "")[:200],
        "params_keys": params_keys or [],
        "summary": summary or {},
    }
    if extra:
        payload.update(extra)
    line = json.dumps(payload, ensure_ascii=False, default=str)
    try:
        with _lock:
            _json_logger.info(line)
            _EVENT_FILE.parent.mkdir(parents=True, exist_ok=True)
            with _EVENT_FILE.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# result_summary：按任务类型提取"成功/失败数量"等面向用户的摘要
# --------------------------------------------------------------------------- #


def summarize_result(kind: str, result: dict[str, Any] | None) -> dict[str, Any]:
    """从任务结果中提取稳定摘要（不包含长文本，供任务列表直接展示）。"""
    if not isinstance(result, dict):
        return {}
    if kind == "pipeline":
        counts = result.get("counts") or {}
        summary = {
            "candidates": counts.get("candidates"),
            "downloaded": counts.get("downloaded"),
            "analyzed": counts.get("analyzed"),
            "classified": counts.get("classified"),
            "saved": counts.get("saved"),
            "failed": counts.get("failed"),
            "success_count": counts.get("saved"),
            "failure_count": counts.get("failed"),
            "needs_review": len(result.get("needs_review") or []),
        }
        return {k: v for k, v in summary.items() if v is not None}  # Dify 展示降噪
    if kind == "download":
        results = result.get("results") or []
        return {
            "requested": result.get("requested"),
            "success_count": result.get("ok"),
            "failure_count": result.get("failed"),
            "cancelled_before_start": result.get("cancelled_before_start", 0),
            "sample": [
                {"candidate_id": r.get("candidate_id"), "status": r.get("status")}
                for r in results[:5]
            ],
        }
    if kind in ("analyze", "reparse"):
        return {
            "paper_id": result.get("paper_id"),
            "analysis_status": result.get("analysis_status"),
            "filled_fields": result.get("filled_fields"),
            "evidence_passed": result.get("evidence_passed"),
            "evidence_total": result.get("evidence_total"),
            "from_cache": result.get("from_cache"),
            "success_count": 1 if result.get("analysis_status") == "ok" else 0,
            "failure_count": 0 if result.get("analysis_status") == "ok" else 1,
        }
    if kind == "compare":
        return {
            "paper_count": len(result.get("paper_ids") or []),
            "dimensions": result.get("dimensions"),
            "markdown_chars": len(result.get("markdown") or ""),
            "success_count": 1,
            "failure_count": 0,
        }
    if kind in ("classify", "reclassify"):
        return {
            "paper_id": result.get("paper_id"),
            "path": result.get("path"),
            "confidence": result.get("confidence"),
            "needs_review": result.get("needs_review"),
            "success_count": 1,
            "failure_count": 0,
        }
    # 兜底：取顶层标量键
    return {
        key: value
        for key, value in result.items()
        if isinstance(value, (int, float, bool, str)) and len(str(value)) < 120
    }
