"""Agent Runtime：统一运行入口与生命周期。

不是新的 Agent 实现——执行内核仍是 ResearchService。
Runtime 负责：预算、trace、取消、安全终止，以及统一的 run 结果信封。

典型调用链（阶段 C 场景）：
    AgentRuntime.start(goal)
      → ResearchService.create_session（计划）
      → approve_plan
      → run(progress=..., cancel_check=...)（逐步执行）
      → synthesize
      → trace.finish
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable

from app.research.service import ResearchService
from app.runtime.budget import BudgetExhausted, RuntimeBudget
from app.runtime.guard import ExecutionGuard
from app.runtime.tool_registry import ToolRegistry
from app.runtime.trace import TraceManager

ProgressCb = Callable[[dict[str, Any]], None]


class AgentRuntime:
    def __init__(
        self,
        service: ResearchService | None = None,
        *,
        tools: ToolRegistry | None = None,
    ) -> None:
        self.service = service or ResearchService()
        self.tools = tools or ToolRegistry()

    # ---------------- 主入口 ---------------- #

    def start(
        self,
        goal: str,
        *,
        budget: RuntimeBudget | None = None,
        auto_approve: bool = True,
        progress: ProgressCb | None = None,
        confirmed_side_effects: bool = False,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """接收自然语言目标，跑一个完整受控循环，返回统一结果信封。"""
        budget = budget or RuntimeBudget()
        guard = ExecutionGuard(budget, cancel_check)

        session = self.service.create_session(goal)
        session_id = session["session_id"]
        run_id = f"RUN-{uuid.uuid4().hex[:12]}"
        trace_id = f"TR-{uuid.uuid4().hex[:12]}"
        trace = TraceManager(self.service.store, trace_id, session_id, run_id, goal)

        plan = session.get("plan") or {}
        trace.event("plan_created", {
            "source": plan.get("summary", ""), "steps": len(session.get("steps", [])),
        })
        trace.decision("生成计划；执行前展示给用户", {"auto_approve": auto_approve})

        try:
            # 初始检查消耗一次迭代；run 内每轮再检查，第二条预算生效。
            guard.before_iteration()
            if auto_approve:
                self.service.approve_plan(session_id)
                trace.event("plan_approved", {"steps": len(session.get("steps", []))})

            # 模型调用计数：计划生成若由模型完成，这里记一次（真实来源从 plan.summary 判定）
            if "model" in str(plan.get("summary", "")).lower():
                guard.before_model_call()
                guard.after_model_call(tokens=None)  # Router 未暴露 per-call token 时不估算
                trace.model_call(task="planning", model=None, tokens=None, elapsed_s=0.0)

            def wrapped_progress(event: dict[str, Any]) -> None:
                name = str(event.get("event") or "")
                # ResearchService._emit 传的是扁平结构：{"event": name, **payload}，
                # 不是 SSE 的 {"event": name, "data": {...}}。
                if name == "step_started":
                    # 工具预算在 iteration_check 中检查；这里只记 trace。
                    # progress 回调的异常会被 ResearchService._emit 吞掉，不能在此抛预算异常。
                    trace.event("step_started", {"step_id": event.get("step_id", ""), "tool": event.get("tool", "")})
                elif name == "step_finished":
                    trace.tool_call(
                        tool=str(event.get("tool") or ""),
                        tool_call_id="",  # 扁平事件里没有 tool_call_id，步骤落库中有
                        params={},
                        ok=bool(event.get("ok")),
                        summary=str(event.get("summary") or ""),
                        elapsed_s=0.0,
                    )
                if progress:
                    progress(event)

            def check_iteration() -> None:
                # 每轮检查：迭代 + 工具调用预算（progress 回调异常会被吞，必须在这里）
                # 一个研究步骤通常对应一次工具调用，按轮记账即可
                guard.before_iteration()
                guard.before_tool_call()

            result = self.service.run(
                session_id,
                progress=wrapped_progress,
                confirmed_side_effects=confirmed_side_effects,
                max_steps=budget.max_agent_iterations,
                cancel_check=cancel_check,
                iteration_check=check_iteration,
            )

            synthesis = self.service.synthesize(session_id)
            facts_count = len(synthesis.get("facts", []))
            trace.decision("结果已综合", {"facts": facts_count})

            payload = {
                "session_id": session_id,
                "run_id": run_id,
                "trace_id": trace_id,
                "status": "completed" if result.get("status") == "completed" else result.get("status"),
                "terminate_reason": "",
                "budget": budget.snapshot(),
                "result": {
                    "steps": result.get("steps", []),
                    "synthesis": synthesis,
                    "facts_count": facts_count,
                },
            }
            trace.finish(payload["status"], "", budget.snapshot(), {"facts_count": facts_count})
            return payload

        except BudgetExhausted as exc:
            # 预算耗尽是明确终止状态，不是伪装成功。
            # run 内部没有 finally，异常时 session 会卡在 running；
            # 显式降级为 paused，保留安全检查点供后续恢复。
            try:
                self.service.store.update_session(session_id, status="paused")
                self.service.store.add_decision(session_id, "runtime_budget_stop", {"reason": exc.reason})
            except Exception:  # noqa: BLE001
                pass
            try:
                partial = self.service.synthesize(session_id)
                facts_count = len(partial.get("facts", []))
            except Exception:  # noqa: BLE001
                partial, facts_count = {}, 0
            payload = {
                "session_id": session_id,
                "run_id": run_id,
                "trace_id": trace_id,
                "status": "budget_exhausted" if "取消" not in exc.reason else "cancelled",
                "terminate_reason": exc.reason,
                "budget": budget.snapshot(),
                "result": {"synthesis": partial, "facts_count": facts_count, "partial": True},
            }
            trace.finish(payload["status"], exc.reason, budget.snapshot(), {"facts_count": facts_count})
            return payload

        except Exception as exc:  # noqa: BLE001 - 统一失败信封，不抛堆栈给前端
            reason = f"{type(exc).__name__}: {str(exc)[:200]}"
            trace.event("run_error", {"reason": reason})
            payload = {
                "session_id": session_id,
                "run_id": run_id,
                "trace_id": trace_id,
                "status": "failed",
                "terminate_reason": reason,
                "budget": budget.snapshot(),
                "result": {"partial": True},
            }
            trace.finish("failed", reason, budget.snapshot(), {})
            return payload

    # ---------------- 查询 ---------------- #

    def trace(self, trace_id: str) -> dict[str, Any] | None:
        store = self.service.store
        data = store.get_trace(trace_id)
        if data is None:
            return None
        return {**data, "events": store.list_trace_events(trace_id)}

    def tools(self) -> list[dict[str, Any]]:
        return self.tools.describe()


__all__ = ["AgentRuntime"]
