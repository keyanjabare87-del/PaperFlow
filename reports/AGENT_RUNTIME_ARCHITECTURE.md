# Agent Runtime 架构说明

**日期**：2026-12-08

---

## 1. 分层

```
┌─────────────────────────────────────────────┐
│ API 层                                       │
│  /runtime/runs  /runtime/traces  /runtime/tools │
│  /research/*（兼容）  /agent/*（兼容）         │
├─────────────────────────────────────────────┤
│ Runtime 门面（本次新增）                      │
│  AgentRuntime.start()                        │
│    ├ RuntimeBudget     预算记账与耗尽原因     │
│    ├ ExecutionGuard    迭代/工具/取消守卫     │
│    ├ TraceManager      真实事件 + 脱敏        │
│    └ ToolRegistry      17 工具元数据          │
├─────────────────────────────────────────────┤
│ 执行内核（既有，未重写）                      │
│  ResearchService                             │
│    计划 → 执行 → 证据 → 综合                  │
│    ResearchExecutor（schema 校验/副作用确认） │
├─────────────────────────────────────────────┤
│ 基础设施（既有）                              │
│  LLM Router（本地优先） / SqliteSaver         │
│  TaskManager / usage.jsonl / 论文库 / Chroma  │
└─────────────────────────────────────────────┘
```

---

## 2. Agent Loop 的实际实现

```
用户目标
  → create_session（意图识别 + 计划生成，模型可选）
  → approve_plan（可部分批准/改参数）
  → run 循环：
       iteration_check（预算/取消）
       → checkpoint
       → 工具执行（schema 校验 + 副作用确认）
       → Observation 写入 evidence
       → _adapt_after_step（空命中改词/调整）
  → synthesize（事实/推断/建议分离）
  → trace.finish
```

**有限循环**：`max_steps` + `max_agent_iterations` + `max_tool_calls` 三重上限。

---

## 3. 状态与 ID

| 概念 | 标识 | 存储 |
|---|---|---|
| 对话线程 | `session_id` | `research_sessions` |
| 任务实例 | `run_id` | `research_traces.run_id` |
| 执行轨迹 | `trace_id` | `research_traces` / `research_trace_events` |
| 工具调用 | `tool_call_id` | `research_steps` / trace event |
| 证据 | `evidence_id` | `research_evidence` |

三者显式区分，避免把 thread 当 task 用。

---

## 4. 预算语义

| 参数 | 默认 | 生效点 |
|---|---|---|
| max_agent_iterations | 8 | run 循环每轮 |
| max_model_calls | 24 | Runtime 记账 |
| max_tool_calls | 24 | run 循环每轮（经 iteration_check） |
| max_retries | 2 | Tool Registry retry_policy |
| token_budget | None | 仅记录不限制 |
| task_timeout_s | 300 | budget.check() |

耗尽时：`status=budget_exhausted` 或 `cancelled`，返回部分结果 + `terminate_reason`，**不伪装成功**。

---

## 5. Trace 数据模型

`research_traces`：一个 run 一行（goal/status/终止原因/budget 快照/结果摘要）。
`research_trace_events`：事件流（run_created / plan_created / agent_decision /
step_started / tool_call / model_call / run_finished / run_error）。

所有事件来自**真实执行点**，模型不生成日志。
密钥、绝对路径、论文正文不落 trace（递归脱敏已测试）。

---

## 6. 与既有模块的关系

- **不重写**：LangGraph StateGraph、ToolNode、workflow 节点、
  ResearchService 计划/执行器、SqliteSaver、TaskManager、LLM Router。
- **只叠加**：Runtime 门面 + trace 表 + 3 个 API。
- **本地优先**：默认 qwen3:4b；非 ollama 配置在 Agent 链路被显式拒绝。
- **MCP 不进后端**：保持会话侧工具定位。

---

## 7. 已知架构限制

1. per-call token 未接，trace 中记 None（不估算）。
2. 多 worker 并发 run 未验证（事件跨进程可读，任务分派单进程）。
3. `/agent` 与 `/workflow` 尚未走 Runtime（阶段 D）。
4. `auto_approve` 默认 true，跳过计划确认（副作用仍需显式确认）。
