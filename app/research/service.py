"""研究 Agent 编排服务：目标 → 策略 → 计划 → 逐步执行 → 检查/调整 → 综合。

状态机
------
``planning → awaiting_approval → running → awaiting_approval | completed | paused | cancelled``

设计原则
--------
- **执行前必须展示计划**：``create_session`` 只生成策略与计划，不执行任何工具。
- **每步都检查阶段结果**：空命中/可重试失败会生成有上限的改词步骤，而不是盲跑到底。
- **逐步可追踪**：每步有目标、理由、工具、参数、时间、结果指标、失败原因与调整原因。
- **可调整**：用户可跳过、重试、改参数；变更写入 decisions 审计。
- **副作用隔离**：下载/导入/删除/改元数据默认拒绝执行，需显式确认；恢复前检查半完成步骤。
- **不自动重试非幂等操作**：副作用工具失败后只标记 retryable=False。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Callable

from app.research.command import CommandResult, interpret_command
from app.research.enhanced import (
    build_long_narrative,
    detect_semantic_conflicts,
    render_long_narrative,
)
from app.research.executor import ResearchExecutor, ToolOutcome
from app.research.planning import (
    SIDE_EFFECT_TOOLS,
    IntentResult,
    detect_intent,
    generate_plan,
)
from app.research.store import DEFAULT_RESEARCH_DB, ResearchStore
from app.research.strategy import (
    ResearchStrategy,
    build_strategy,
    broaden_query,
    strategy_steps,
)
from app.research.synthesis import (
    build_comparison,
    build_gaps,
    detect_conflicts,
    render_narrative,
)

ProgressCb = Callable[[dict[str, Any]], None]
CancelCheck = Callable[[], bool]
IterationCheck = Callable[[], None]

MAX_ADAPTATIONS = 2


def _emit(cb: ProgressCb | None, event: str, **payload: Any) -> None:
    if cb is None:
        return
    try:
        cb({"event": event, **payload})
    except Exception:  # noqa: BLE001 - 进度回调不能阻断业务
        pass


class ResearchService:
    def __init__(
        self,
        store: ResearchStore | None = None,
        executor: ResearchExecutor | None = None,
        db_path: str | Path | None = None,
        *,
        strategy_client: Any = None,
        plan_client: Any = None,
        narrative_client: Any = None,
        conflict_client: Any = None,
    ) -> None:
        # 调用时读模块属性：测试 conftest patch DEFAULT_RESEARCH_DB 才能生效
        from app.research import store as store_module

        resolved = db_path or store_module.DEFAULT_RESEARCH_DB
        self.store = store or ResearchStore(resolved)
        self.executor = executor or ResearchExecutor()
        self._strategy_client = strategy_client
        self._plan_client = plan_client
        self._narrative_client = narrative_client
        self._conflict_client = conflict_client
        self._cancel_flags: dict[str, bool] = {}
        self._pause_flags: dict[str, bool] = {}

    # ---------------- 会话与计划 ---------------- #

    def create_session(self, goal: str, *, session_id: str | None = None) -> dict[str, Any]:
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("研究目标不能为空")
        session_id = session_id or f"RS-{uuid.uuid4().hex[:12]}"
        intent = detect_intent(goal)

        strategy, strategy_source = build_strategy(
            goal, intent.intent, client=self._strategy_client
        )
        steps = strategy_steps(strategy)
        if not steps:
            steps, _plan_source = generate_plan(
                goal, intent, client=self._plan_client
            )
        plan_id = f"RP-{uuid.uuid4().hex[:12]}"
        summary = (
            f"{intent.intent} 意图 · {len(strategy.subquestions)} 个子问题 · "
            f"{len(steps)} 步（策略来源：{strategy_source}）"
        )
        scope: dict[str, Any] = {
            "goal_source": "user",
            "intent_uncertain": intent.uncertain,
            "strategy_id": strategy.strategy_id,
            "strategy_source": strategy_source,
            "adaptations": 0,
        }

        self.store.create_session(session_id, goal, intent.intent, scope)
        self.store.save_strategy(session_id, strategy.to_dict(), strategy_source)
        self.store.save_plan(plan_id, session_id, steps, summary)
        self.store.add_steps(plan_id, session_id, steps)
        self.store.set_memory(
            session_id, "task_state", "goal", {"goal": goal, "intent": intent.intent},
            "user:create_session",
        )
        self.store.add_decision(
            session_id,
            "plan_created",
            {"plan_id": plan_id, "strategy_id": strategy.strategy_id, "source": strategy_source},
        )
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"会话不存在：{session_id}")
        plan = self.store.latest_plan(session_id)
        steps = self.store.list_steps(session_id)
        evidence = self.store.list_evidence(session_id)
        decisions = self.store.list_decisions(session_id)
        strategy = self.store.latest_strategy(session_id)
        return {
            **session,
            "plan": plan,
            "steps": steps,
            "evidence": evidence,
            "decisions": decisions,
            "strategy": strategy,
            "relations": self.store.list_relations(session_id),
            "checkpoint": self.store.latest_checkpoint(session_id, safe_only=True),
        }

    def list_sessions(self) -> list[dict[str, Any]]:
        return self.store.list_sessions()

    def approve_plan(
        self,
        session_id: str,
        *,
        approved_step_ids: list[str] | None = None,
        modifications: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """批准计划（可只批准部分步骤、可改参数）。"""
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"会话不存在：{session_id}")
        steps = self.store.list_steps(session_id)
        allowed = set(approved_step_ids or [step["step_id"] for step in steps])
        for step in steps:
            if step["step_id"] not in allowed:
                self.store.update_step(step["step_id"], status="skipped", adjust_reason="用户未批准")
        for change in modifications or []:
            step_id = str(change.get("step_id") or "")
            if not any(step["step_id"] == step_id for step in steps):
                continue
            fields: dict[str, Any] = {}
            if change.get("objective"):
                fields["objective"] = str(change["objective"])[:300]
            if change.get("rationale"):
                fields["rationale"] = str(change["rationale"])[:300]
            if isinstance(change.get("params"), dict):
                fields["params_digest"] = change["params"]
            if fields:
                self.store.update_step(step_id, **fields)
        self.store.add_decision(
            session_id,
            "plan_approved",
            {"approved": sorted(allowed), "modifications": modifications or []},
        )
        self.store.update_session(session_id, status="approved")
        return self.get_session(session_id)

    # ---------------- 执行 ---------------- #

    def run(
        self,
        session_id: str,
        *,
        progress: ProgressCb | None = None,
        confirmed_side_effects: bool = False,
        max_steps: int = 8,
        cancel_check: CancelCheck | None = None,
        iteration_check: IterationCheck | None = None,
    ) -> dict[str, Any]:
        """逐步执行已批准计划；每步之后检查结果并决定是否调整。

        ``iteration_check`` 由 Agent Runtime 注入，在每轮开始调用；
        抛异常即安全终止（预算耗尽/取消），默认 None 保持旧调用方兼容。
        """
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"会话不存在：{session_id}")
        if session["status"] not in ("approved", "running", "paused", "awaiting_approval"):
            raise ValueError(f"当前状态不允许执行：{session['status']}")

        self._cancel_flags[session_id] = False
        self._pause_flags[session_id] = False
        self.store.update_session(session_id, status="running")
        # 上一次运行遗留的 failed 步骤在显式 run 时重新排队；blocked 步骤必须改计划/重试。
        for previous in self.store.list_steps(session_id):
            if previous["status"] == "failed":
                self.store.update_step(previous["step_id"], status="pending")
        executed = 0

        while executed < max_steps:
            if iteration_check is not None:
                iteration_check()  # Runtime 预算/取消守卫；异常由调用方转成终止状态
            pending = [
                s for s in self.store.list_steps(session_id) if s["status"] == "pending"
            ]
            if not pending:
                break
            step = pending[0]
            if (self._cancel_flags.get(session_id) or (cancel_check and cancel_check())):
                self._finish_cancel(session_id, progress)
                break
            if self._pause_flags.get(session_id):
                self._finish_pause(session_id, step, progress)
                break

            self._checkpoint(session_id, step)
            _emit(
                progress, "step_started",
                session_id=session_id, step_id=step["step_id"],
                tool=step["tool"], objective=step["objective"],
            )
            self.store.update_step(
                step["step_id"], status="running", started_at=self._now(),
                tool_call_id=f"TC-{uuid.uuid4().hex[:12]}",
            )

            outcome = self.executor.execute(
                step["tool"], step["params"], confirmed=confirmed_side_effects
            )
            self._record_outcome(session_id, step, outcome)
            executed += 1
            _emit(
                progress, "step_finished",
                session_id=session_id, step_id=step["step_id"], tool=step["tool"],
                ok=outcome.ok, needs_confirmation=outcome.needs_confirmation,
                retryable=outcome.retryable, summary=outcome.summary,
                metrics=outcome.metrics,
            )

            if outcome.needs_confirmation:
                self.store.update_session(
                    session_id, status="awaiting_approval", current_step=step["ordinal"]
                )
                _emit(progress, "awaiting_confirmation", session_id=session_id, step_id=step["step_id"])
                break

            adjustment = self._adapt_after_step(session_id, step, outcome, progress)
            if adjustment:
                _emit(progress, "plan_adapted", session_id=session_id, **adjustment)

        current = self.store.get_session(session_id)
        if current and current["status"] == "running":
            evidence = self.store.list_evidence(session_id)
            if not any(item.get("quote") or item.get("paper_id") for item in evidence):
                self._request_input(session_id, progress)
            self.store.update_session(session_id, status="completed", completed_at=self._now())
            _emit(progress, "completed", session_id=session_id, executed=executed)
        return self.get_session(session_id)

    def _finish_cancel(self, session_id: str, progress: ProgressCb | None) -> None:
        self.store.update_session(session_id, status="cancelled")
        _emit(progress, "cancelled", session_id=session_id)

    def _finish_pause(self, session_id: str, step: dict[str, Any], progress: ProgressCb | None) -> None:
        self._checkpoint(session_id, step)
        self.store.update_session(session_id, status="paused")
        self.store.add_decision(session_id, "paused", {"next_step": step["step_id"]})
        _emit(progress, "paused", session_id=session_id, next_step=step["step_id"])

    def _checkpoint(self, session_id: str, step: dict[str, Any]) -> None:
        """每步之前落安全检查点；副作用步骤不做自动恢复承诺。"""
        side_effect = step.get("tool") in SIDE_EFFECT_TOOLS
        self.store.add_checkpoint(
            session_id,
            step["step_id"],
            int(step.get("ordinal", 0)),
            {
                "tool": step.get("tool", ""),
                "objective": step.get("objective", ""),
                "side_effect": side_effect,
            },
            safe=not side_effect,
        )

    def _record_outcome(self, session_id: str, step: dict[str, Any], outcome: ToolOutcome) -> None:
        if outcome.relations:
            self.store.add_relations(session_id, outcome.relations)
        if outcome.ok:
            self.store.update_step(
                step["step_id"],
                status="completed",
                result_summary=outcome.summary,
                tool_call_id=outcome.tool_call_id,
                result_metrics=outcome.metrics,
                trace_id=outcome.trace_id,
                ended_at=self._now(),
            )
            if outcome.evidence:
                self.store.add_evidence(session_id, step["step_id"], outcome.evidence)
            self.store.set_memory(
                session_id, "task_state", f"step:{step['step_id']}",
                {"status": "completed", "tool": step["tool"], "metrics": outcome.metrics},
                outcome.trace_id,
            )
            return

        status = "failed" if outcome.retryable else "blocked"
        reason = (
            f"可重试：{outcome.error}" if outcome.retryable
            else f"需调整计划：{outcome.error}"
        )
        self.store.update_step(
            step["step_id"],
            status=status,
            error=outcome.error,
            retryable=outcome.retryable,
            adjust_reason=reason,
            result_metrics=outcome.metrics,
            trace_id=outcome.trace_id,
            ended_at=self._now(),
        )
        self.store.set_memory(
            session_id, "task_state", f"step:{step['step_id']}",
            {"status": status, "tool": step["tool"], "error": outcome.error[:300]},
            outcome.trace_id,
        )

    def _adapt_after_step(
        self,
        session_id: str,
        step: dict[str, Any],
        outcome: ToolOutcome,
        progress: ProgressCb | None,
    ) -> dict[str, Any] | None:
        """检查阶段结果，必要时插入一条改词步骤；每会话最多两次。"""
        session = self.store.get_session(session_id) or {}
        scope = dict(session.get("scope") or {})
        used = int(scope.get("adaptations", 0))
        if used >= MAX_ADAPTATIONS:
            return None
        if step.get("tool") not in ("search_papers_online", "list_papers", "rag_paper_qa"):
            return None

        empty_hits = outcome.ok and outcome.metrics.get("hit_count", 1) == 0
        retryable_failure = (not outcome.ok) and outcome.retryable
        if not (empty_hits or retryable_failure) or step.get("params", {}).get("broadened"):
            return None

        reason = (
            "首轮检索无命中，放宽检索式后重试"
            if empty_hits else f"工具可重试失败，改用更宽检索式：{outcome.error[:120]}"
        )
        new_params = broaden_query(step, outcome.metrics)
        latest_plan = self.store.latest_plan(session_id)
        plan_id = str((latest_plan or {}).get("plan_id") or step.get("plan_id") or "")
        all_steps = self.store.list_steps(session_id)
        ordinal = max((int(item.get("ordinal", 0)) for item in all_steps), default=-1) + 1
        followup = {
            "step_id": f"R-{uuid.uuid4().hex[:12]}",
            "objective": f"调整检索式后重试：{step['objective']}",
            "rationale": reason,
            "tool": step["tool"],
            "params": new_params,
            "needs_confirm": False,
            "status": "pending",
            "ordinal": ordinal,
        }
        self.store.add_steps(plan_id, session_id, [followup])
        scope["adaptations"] = used + 1
        self.store.update_session(session_id, scope=scope)
        self.store.add_decision(
            session_id, "plan_adapted",
            {
                "from_step": step["step_id"], "to_step": followup["step_id"],
                "reason": reason, "params": new_params,
                "trigger": {"ok": outcome.ok, "metrics": outcome.metrics, "error": outcome.error[:200]},
            },
        )
        return {
            "from_step": step["step_id"], "to_step": followup["step_id"],
            "reason": reason, "query": new_params.get("query", ""),
        }

    def _request_input(self, session_id: str, progress: ProgressCb | None) -> None:
        session = self.store.get_session(session_id) or {}
        scope = dict(session.get("scope") or {})
        scope["needs_input"] = {
            "question": "当前检索没有产生可定位的论文证据。请补充更具体的关键词、时间范围或数据源；也可以修改计划后重试。",
            "reason": "无工具证据，不生成论文层面的事实或建议",
        }
        self.store.update_session(session_id, scope=scope)
        self.store.add_decision(session_id, "needs_input", scope["needs_input"])
        _emit(progress, "needs_input", session_id=session_id, **scope["needs_input"])

    # ---------------- 控制 ---------------- #

    def cancel(self, session_id: str) -> dict[str, Any]:
        self._cancel_flags[session_id] = True
        self._pause_flags[session_id] = False
        self.store.add_decision(session_id, "cancelled", {})
        self.store.update_session(session_id, status="cancelled")
        return self.get_session(session_id)

    def pause(self, session_id: str) -> dict[str, Any]:
        """请求暂停：在**当前步骤结束后**生效，不打断副作用步骤。"""
        self._pause_flags[session_id] = True
        next_step = next(
            (step for step in self.store.list_steps(session_id)
             if step["status"] in ("pending", "running", "failed")),
            None,
        )
        if next_step:
            self._checkpoint(session_id, next_step)
            self.store.update_session(session_id, status="paused", current_step=next_step["ordinal"])
        return self.get_session(session_id)

    def resume_session(self, session_id: str, *, checkpoint_id: str | None = None) -> dict[str, Any]:
        """从安全检查点恢复；恢复前核对半完成的副作用步骤。"""
        if checkpoint_id:
            checkpoint = self.store.get_checkpoint(checkpoint_id)
            if checkpoint is None:
                raise KeyError(f"检查点不存在：{checkpoint_id}")
            if checkpoint["session_id"] != session_id:
                raise ValueError("检查点与会话不匹配")
            if not checkpoint["safe"]:
                raise ValueError("该检查点包含未确认的副作用步骤，请用原步骤重试并显式确认")
        return self._resume_session(session_id, checkpoint_id)

    def _resume_session(self, session_id: str, checkpoint_id: str | None) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"会话不存在：{session_id}")
        if session["status"] not in ("planning", "paused", "cancelled", "approved", "completed"):
            raise ValueError(f"当前状态不允许恢复：{session['status']}")
        for step in self.store.list_steps(session_id):
            if (
                step.get("started_at") and not step.get("ended_at")
                and step.get("tool") in SIDE_EFFECT_TOOLS
            ):
                self.store.update_step(
                    step["step_id"], status="blocked",
                    adjust_reason="恢复时发现未完成的副作用步骤，需用户显式确认后重试",
                )
                self.store.add_decision(
                    session_id, "resume_blocked", {"step_id": step["step_id"]}
                )
        self._cancel_flags[session_id] = False
        self._pause_flags[session_id] = False
        self.store.update_session(session_id, status="approved")
        self.store.add_decision(
            session_id, "resumed", {"checkpoint_id": checkpoint_id or ""}
        )
        return self.get_session(session_id)

    def retry_step(self, session_id: str, step_id: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        step = self.store.get_step(step_id)
        if step is None or step["session_id"] != session_id:
            raise KeyError("步骤不存在")
        if not step["retryable"] and params is None:
            raise ValueError("该步骤不可重试；请提供修改后的参数或改计划")
        if params is not None:
            self.store.update_step(step_id, params_digest=params)
        self.store.update_step(
            step_id, status="pending", error="", retryable=False, adjust_reason="",
            started_at=None, ended_at=None,
        )
        self.store.add_decision(session_id, "retry_step", {"step_id": step_id, "params": params or {}})
        self.store.update_session(session_id, status="approved")
        return self.get_session(session_id)

    def skip_step(self, session_id: str, step_id: str, reason: str = "") -> dict[str, Any]:
        self.store.update_step(
            step_id, status="skipped", adjust_reason=reason or "用户跳过"
        )
        self.store.add_decision(session_id, "skip_step", {"step_id": step_id, "reason": reason})
        return self.get_session(session_id)

    def explain(self, session_id: str) -> dict[str, Any]:
        """解释当前计划的依据（只讲决策，不编造论文事实）。"""
        session = self.get_session(session_id)
        steps = session["steps"]
        strategy = session.get("strategy") or {}
        return {
            "goal": session["goal"],
            "intent": session["intent"],
            "plan_summary": (session.get("plan") or {}).get("summary", ""),
            "strategy_source": strategy.get("source", ""),
            "scope_notes": strategy.get("content", {}).get("scope_notes", []),
            "subquestions": strategy.get("content", {}).get("subquestions", []),
            "steps": [
                {
                    "step_id": s["step_id"],
                    "objective": s["objective"],
                    "rationale": s["rationale"],
                    "tool": s["tool"],
                    "status": s["status"],
                    "adjust_reason": s["adjust_reason"],
                }
                for s in steps
            ],
            "decisions": session["decisions"],
            "evidence_count": len(session["evidence"]),
        }

    # ---------------- 会话记忆与自然语言指令 ---------------- #

    def save_preference(self, session_id: str, key: str, value: Any) -> dict[str, Any]:
        """保存用户**显式**偏好；与任务状态、证据事实分层，不混写。"""
        if not key.strip():
            raise ValueError("偏好键不能为空")
        self.store.set_memory(session_id, "preference", key.strip()[:200], value, "user")
        self.store.add_decision(session_id, "preference_saved", {"key": key.strip()[:200]})
        return self.memory_snapshot(session_id)

    def memory_snapshot(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"会话不存在：{session_id}")
        memory = self.store.list_memory(session_id)
        evidence_facts = [
            {
                "evidence_id": item["evidence_id"],
                "paper_id": item.get("paper_id", ""),
                "quote": str(item.get("quote") or "")[:200],
                "source_tool": item.get("source_tool", ""),
            }
            for item in self.store.list_evidence(session_id)
            if item.get("quote")
        ]
        return {
            "session_id": session_id,
            "task_state": [item for item in memory if item["tier"] == "task_state"],
            "preferences": [item for item in memory if item["tier"] == "preference"],
            "evidence_facts": evidence_facts,
            "note": "任务状态由执行过程写入；偏好仅由用户明确保存；证据事实只来自工具返回。",
        }

    def interpret(self, session_id: str, text: str) -> CommandResult:
        session = self.get_session(session_id)
        return interpret_command(text, session)

    def apply_command(
        self, session_id: str, text: str, *, confirmed: bool = False
    ) -> dict[str, Any]:
        command = self.interpret(session_id, text)
        if command.action == "ask_user":
            return {"applied": False, "command": command.to_dict()}
        if command.needs_confirm and not confirmed:
            return {"applied": False, "command": command.to_dict()}
        action = command.action
        if action == "cancel":
            result = self.cancel(session_id)
        elif action == "resume":
            result = self.resume_session(session_id)
        elif action == "approve":
            result = self.approve_plan(session_id)
        elif action == "explain":
            result = self.explain(session_id)
        elif action == "skip":
            result = self.skip_step(session_id, command.step_id, command.reason)
        elif action == "retry":
            result = self.retry_step(session_id, command.step_id)
        elif action == "modify_params":
            result = self.approve_plan(
                session_id, modifications=[command.params]
            )
        else:
            return {"applied": False, "command": command.to_dict()}
        self.store.add_decision(
            session_id, "natural_language_command",
            {"text": text[:300], "action": action, "step_id": command.step_id},
        )
        return {"applied": True, "command": command.to_dict(), "data": result}

    # ---------------- 模型增强（显式调用，不自动烧算力） ---------------- #

    def _resolve_client(
        self, injected: Any, config_id: str | None
    ) -> tuple[Any | None, dict[str, Any]]:
        if injected is not None:
            return injected, {"client": "injected"}
        if config_id is not None and not str(config_id).strip():
            raise ValueError("模型配置 ID 不能为空")
        try:
            from app.llm.model_router import get_model_router

            client = get_model_router().client_for("research", config_id=config_id or None)
        except Exception as exc:  # noqa: BLE001 - 模型不可用则回退模板
            return None, {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        return client, {"task": "research", "config_id": config_id or ""}

    def generate_long_narrative(
        self,
        session_id: str,
        *,
        config_id: str | None = None,
        force: bool = False,
        use_model: bool = False,
    ) -> dict[str, Any]:
        """生成长文综述；仅在显式调用时触发模型，失败回退确定性模板。"""
        self._require_session(session_id)
        existing = self.store.get_narrative(session_id)
        if existing and not force:
            return {
                "session_id": session_id,
                "source": existing["source"],
                "content": existing["content"],
                "text": render_long_narrative(existing["content"]),
                "fallback_reason": "",
                "model_info": existing.get("model_info", {}),
                "reused": True,
            }

        synthesis = self.synthesize(session_id)
        client, model_info = (
            self._resolve_client(self._narrative_client, config_id)
            if (self._narrative_client is not None or use_model)
            else (None, {"reason": "未启用模型调用"})
        )
        if client is None:
            result = {
                "content": {
                    "sections": [{
                        "key": "findings", "heading": "证据摘要",
                        "text": synthesis["narrative"], "evidence_ids": [],
                    }],
                    "dropped_sections": [],
                    "disclaimer": "模型不可用，当前为确定性模板输出；未调用模型。",
                },
                "source": "template",
                "fallback_reason": model_info.get("error") or model_info.get("reason") or "模型客户端不可用",
                "model_info": model_info,
            }
        else:
            result = build_long_narrative(
                synthesis, client, fallback_text=synthesis["narrative"], model_info=model_info
            )
        stored = self.store.save_narrative(
            session_id, result["content"], source=result["source"],
            model_info=result.get("model_info") or {},
        )
        self.store.add_decision(
            session_id, "narrative_generated",
            {
                "source": result["source"],
                "fallback_reason": result.get("fallback_reason", "")[:200],
                "model_info_keys": sorted((result.get("model_info") or {}).keys()),
            },
        )
        return {
            "session_id": session_id,
            "source": result["source"],
            "content": stored["content"],
            "text": render_long_narrative(stored["content"]),
            "fallback_reason": result.get("fallback_reason", ""),
            "model_info": stored.get("model_info", {}),
            "reused": False,
        }

    def analyze_semantic_conflicts(
        self,
        session_id: str,
        *,
        config_id: str | None = None,
        force: bool = False,
        use_model: bool = False,
    ) -> dict[str, Any]:
        """跨语言语义冲突判定；模型结果必须回抄证据原文才被采纳。"""
        self._require_session(session_id)
        existing = self.store.list_semantic_conflicts(session_id)
        if existing and not force:
            return {
                "session_id": session_id, "items": existing,
                "rejected": [], "fallback_reason": "", "reused": True,
            }

        synthesis = self.synthesize(session_id)
        client, model_info = (
            self._resolve_client(self._conflict_client, config_id)
            if (self._conflict_client is not None or use_model)
            else (None, {"reason": "未启用模型调用"})
        )
        if client is None:
            result = {
                "items": [], "rejected": [],
                "fallback_reason": model_info.get("error") or model_info.get("reason") or "模型客户端不可用",
            }
        else:
            result = detect_semantic_conflicts(
                synthesis["facts"], client, model_info=model_info
            )
        stored = self.store.replace_semantic_conflicts(session_id, result["items"])
        self.store.add_decision(
            session_id, "semantic_conflicts_analyzed",
            {
                "accepted": len(stored), "rejected": len(result.get("rejected", [])),
                "fallback_reason": result.get("fallback_reason", "")[:200],
            },
        )
        return {
            "session_id": session_id, "items": stored,
            "rejected": result.get("rejected", []),
            "fallback_reason": result.get("fallback_reason", ""),
            "reused": False,
        }

    def recover_interrupted(self, *, auto_resume: bool = False) -> dict[str, Any]:
        """服务启动时恢复中断会话。

        规则
        ----
        - 进程重启后 ``running`` 的执行线程已消失，一律降级为 ``paused``；
        - ``auto_resume=False`` 时只标记，等用户确认（默认，避免重启后自动执行副作用）；
        - 只有**不含未完成副作用步骤**的会话才允许自动续跑；其余保持 paused 并记录原因。
        """
        paused = self.store.recover_running_to_paused()
        resumed: list[str] = []
        blocked: list[dict[str, Any]] = []

        if auto_resume:
            for session in self.store.list_by_status(["paused"]):
                session_id = session["session_id"]
                risky = [
                    step for step in self.store.list_steps(session_id)
                    if step.get("tool") in SIDE_EFFECT_TOOLS
                    and step["status"] in ("running", "pending")
                ]
                if risky:
                    blocked.append({"session_id": session_id, "reason": "含未完成副作用步骤"})
                    continue
                self._resume_session(session_id, None)
                resumed.append(session_id)

        return {
            "paused": paused,
            "resumed": resumed,
            "blocked": blocked,
            "auto_resume": auto_resume,
        }

    def _require_session(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"会话不存在：{session_id}")
        return session

    # ---------------- 引用图 ---------------- #

    def citation_graph(
        self,
        identifier: str,
        *,
        direction: str = "both",
        limit: int = 20,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """查询真实引用边；数据源不可用时如实返回原因，不虚构引用关系。"""
        from app.research.citations import build_citation_graph

        if session_id:
            self._require_session(session_id)
        result = build_citation_graph(identifier, direction=direction, limit=limit)
        if session_id:
            self.store.add_decision(
                session_id,
                "citation_graph_queried",
                {
                    "identifier": identifier[:200],
                    "available": result["available"],
                    "references": len(result["references"]),
                    "citations": len(result["citations"]),
                },
            )
        return result

    # ---------------- 综合 ---------------- #

    def synthesize(self, session_id: str) -> dict[str, Any]:
        """把会话结果分成事实 / 推断 / 建议，强制标注证据与不确定性。"""
        session = self.get_session(session_id)
        raw_evidence = session["evidence"]
        steps = session["steps"]

        facts: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw_evidence:
            if item["evidence_id"] in seen:
                continue
            seen.add(item["evidence_id"])
            quote = str(item.get("quote") or "").strip()
            paper_id = str(item.get("paper_id") or "").strip()
            candidate = str(item.get("candidate_id") or "").strip()
            coverage = item.get("coverage", "metadata")
            title = str(item.get("title") or "").strip()

            if coverage == "candidate":
                # 在线检索候选不是"论文事实"，但它是**检索发现事实**：
                # 明确用 candidate_id 定位、标注 coverage=candidate，
                # 绝不冒充原文结论。此前直接 continue 会让"只检索未下载"的
                # 会话综合面板永远为空（用户以为系统没工作）。
                if not candidate and not title:
                    continue
                facts.append(
                    {
                        "statement": f"检索到候选论文：{title}" if title else f"检索到候选 {candidate}",
                        "paper_id": "",
                        "candidate_id": candidate,
                        "title": title,
                        "page": None,
                        "evidence_id": item["evidence_id"],
                        "source_tool": item.get("source_tool", ""),
                        "coverage": "candidate",
                        "verified": None,
                        "kind": "candidate",
                    }
                )
                continue

            if not quote and not paper_id:
                continue
            facts.append(
                {
                    "statement": quote[:400] if quote else f"检索到论文 {paper_id}",
                    "paper_id": paper_id,
                    "title": title,
                    "page": item.get("page"),
                    "evidence_id": item["evidence_id"],
                    "source_tool": item.get("source_tool", ""),
                    "coverage": coverage,
                    "verified": item.get("verified"),
                    "kind": "paper",
                }
            )

        conflicts = detect_conflicts(facts)
        comparison = build_comparison(raw_evidence)
        gaps = build_gaps(facts, conflicts)

        failed_steps = [
            {
                "step_id": s["step_id"],
                "objective": s["objective"],
                "error": s["error"],
                "retryable": s["retryable"],
                "adjust_reason": s["adjust_reason"],
            }
            for s in steps
            if s["status"] in ("failed", "blocked", "skipped")
        ]

        inferences: list[dict[str, Any]] = []
        suggestions: list[dict[str, Any]] = []
        if not facts:
            reason = "没有可用的工具证据；不生成推断或建议，以免编造"
        else:
            coverage_counts: dict[str, int] = {}
            for fact in facts:
                coverage_counts[fact["coverage"]] = coverage_counts.get(fact["coverage"], 0) + 1
            inferences.append(
                {
                    "statement": f"当前证据来自 {len({f['source_tool'] for f in facts})} 个工具，"
                    f"覆盖类型：{', '.join(f'{k}={v}' for k, v in coverage_counts.items())}",
                    "uncertainty": "low",
                    "supporting_evidence": [f["evidence_id"] for f in facts[:8]],
                }
            )
            if any(f["coverage"] != "full_text" for f in facts):
                inferences.append(
                    {
                        "statement": "部分结论仅基于摘要/元数据，未取得全文验证",
                        "uncertainty": "medium",
                        "supporting_evidence": [
                            f["evidence_id"] for f in facts if f["coverage"] != "full_text"
                        ][:8],
                    }
                )
            suggestions.extend(gaps)
            if not gaps:
                suggestions.append(
                    {
                        "statement": "如需更强的综合结论，建议先为缺少全文的论文补充原文证据，再重新执行比较步骤",
                        "uncertainty": "medium",
                        "supporting_evidence": [f["evidence_id"] for f in facts[:4]],
                        "supporting_papers": sorted({f["paper_id"] for f in facts if f["paper_id"]}),
                        "counter_papers": [],
                        "reasoning_chain": ["证据覆盖不足", "推理：全文证据能提高结论可信度"],
                    }
                )

        no_evidence_reason = "" if facts else reason
        narrative = render_narrative(
            goal=session["goal"], facts=facts, inferences=inferences,
            suggestions=suggestions, conflicts=conflicts, comparison=comparison,
            no_evidence_reason=no_evidence_reason,
        )
        stored_narrative = self.store.get_narrative(session_id)
        narrative_content = stored_narrative["content"] if stored_narrative else None
        semantic_conflicts = self.store.list_semantic_conflicts(session_id)
        if stored_narrative and stored_narrative.get("source") == "model":
            narrative = render_long_narrative(narrative_content or {})
        return {
            "session_id": session_id,
            "goal": session["goal"],
            "facts": facts,
            "inferences": inferences,
            "suggestions": suggestions,
            "conflicts": conflicts,
            "semantic_conflicts": semantic_conflicts,
            "comparison": comparison,
            "narrative": narrative,
            "narrative_source": stored_narrative.get("source", "template") if stored_narrative else "template",
            "narrative_content": narrative_content,
            "failed_steps": failed_steps,
            "no_evidence_reason": no_evidence_reason,
            "relations": session["relations"],
            "relation_note": (
                "当前工具未提供显式引用/被引边；主题相关不等于引用关系。"
                if not any(item.get("relation") in ("cites", "cited_by") for item in session["relations"])
                else "引用边仅来自工具显式返回；其余为主题相关。"
            ),
            "needs_input": (session.get("scope") or {}).get("needs_input"),
            "disclaimer": "事实来自工具返回的证据；推断与建议是分析性输出，不代表论文原文结论。",
        }

    @staticmethod
    def _now() -> str:
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = ["ResearchService"]
