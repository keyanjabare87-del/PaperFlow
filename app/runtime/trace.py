"""Agent Runtime Trace：只记录真实执行事件。

禁止模型生成执行日志。每条事件都来自 Runtime 的实际调用点，
并记录可追溯 ID（trace_id / run_id / tool_call_id / evidence_id）。

隐私保护：
- 不记录 API Key、完整论文正文、绝对路径；
- 工具参数与结果只保留摘要，路径统一替换为 <path>。
"""

from __future__ import annotations

import re
from typing import Any

from app.research.store import ResearchStore

_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"',}\]]+|(?<!\w)/(?:home|Users|tmp)/[^\s\"',}\]]+")
_SECRET_RE = re.compile(r"(?i)(api[_-]?key|authorization|token)\s*[:=]\s*\S+")


def sanitize(value: Any, limit: int = 600) -> str:
    """脱敏并压缩为可展示摘要。"""
    text = value if isinstance(value, str) else str(value)
    text = _SECRET_RE.sub(r"\1=<redacted>", text)
    text = _PATH_RE.sub("<path>", text)
    return " ".join(text.split())[:limit]


def sanitize_payload(value: Any) -> Any:
    """递归脱敏结构化 payload（dict/list 也必须清洗，不能只处理字符串）。"""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _SECRET_RE.search(f"{key_text}=placeholder") or key_text.lower() in {
                "api_key", "authorization", "token", "password", "secret"
            }:
                result[key_text] = "<redacted>"
            else:
                result[key_text] = sanitize_payload(item)
        return result
    if isinstance(value, (list, tuple)):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, str):
        return sanitize(value)
    return value


class TraceManager:
    def __init__(self, store: ResearchStore, trace_id: str, session_id: str, run_id: str, goal: str) -> None:
        self.store = store
        self.trace_id = trace_id
        self.session_id = session_id
        self.run_id = run_id
        self.store.create_trace(trace_id, session_id, run_id, goal)
        self.event("run_created", {"goal": sanitize(goal, 300)})

    def event(self, kind: str, payload: dict[str, Any] | None = None) -> None:
        """写一条真实事件；payload 自动脱敏与 JSON 安全化。"""
        safe = sanitize_payload(payload or {})
        self.store.append_trace_event(self.trace_id, kind, safe)

    def model_call(self, *, task: str, model: str | None, tokens: int | None, elapsed_s: float, cached: bool = False) -> None:
        self.event("model_call", {
            "task": task, "model": model or "unknown",
            "tokens": tokens,  # None 表示数据源未给出，绝不估算
            "elapsed_s": round(elapsed_s, 3), "cached": cached,
        })

    def tool_call(self, *, tool: str, tool_call_id: str, params: dict[str, Any], ok: bool,
                  summary: str, elapsed_s: float, evidence_ids: list[str] | None = None) -> None:
        self.event("tool_call", {
            "tool": tool, "tool_call_id": tool_call_id,
            "params": sanitize_payload(params), "ok": ok,
            "summary": sanitize(summary, 400),
            "elapsed_s": round(elapsed_s, 3),
            "evidence_ids": evidence_ids or [],
        })

    def decision(self, reason: str, detail: dict[str, Any] | None = None) -> None:
        self.event("agent_decision", {"reason": sanitize(reason, 300), "detail": detail or {}})

    def finish(self, status: str, reason: str, budget: dict[str, Any], result: dict[str, Any]) -> None:
        self.event("run_finished", {
            "status": status, "reason": sanitize(reason, 300),
            "facts": result.get("facts_count", 0),
        })
        self.store.update_trace(
            self.trace_id,
            status=status,
            terminate_reason=sanitize(reason, 300),
            budget=budget,
            result=result,
        )

    def snapshot(self) -> dict[str, Any]:
        trace = self.store.get_trace(self.trace_id) or {}
        return {**trace, "events": self.store.list_trace_events(self.trace_id)}


__all__ = ["TraceManager", "sanitize"]
