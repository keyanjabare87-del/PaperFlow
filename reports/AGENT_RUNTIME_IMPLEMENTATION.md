# Agent Runtime 实现报告

**日期**：2026-12-08
**范围**：迁移计划阶段 A–C（用户已确认一次性完成）
**结论**：端到端闭环已实现并通过测试；阶段 D（其他业务模块迁移）未做。

---

## 1. 实施了什么

### 1.1 新增 `app/runtime/`（薄层，5 个文件）

| 文件 | 职责 |
|---|---|
| `budget.py` | `RuntimeBudget`：iterations / model_calls / tool_calls / retries / token / timeout；`BudgetExhausted` 带具体原因 |
| `guard.py` | `ExecutionGuard`：预算检查、取消检查；取消复用 TaskManager 传入的 cancel_check |
| `trace.py` | `TraceManager`：真实执行事件持久化；递归脱敏（dict/list/密钥/路径） |
| `tool_registry.py` | `ToolRegistry`：包装现有 17 个工具，补 timeout/retry/permission/side_effect/idempotency |
| `runtime.py` | `AgentRuntime`：运行门面，委托 `ResearchService` 执行，不重写 Agent 逻辑 |

### 1.2 对现有代码的最小改动

- `app/research/service.py`：`run()` 新增可选 `iteration_check` 回调（默认 None，旧调用方零影响）。
- `app/research/store.py`：新增 `research_traces` / `research_trace_events` 表（迁移 v4，**只新增不改写**），
  以及 trace CRUD 方法。
- `app/api/main.py`：注册 `runtime.router`。
- 新增 `app/api/routers/runtime.py`：`POST /runs`、`GET /traces/{id}`、`GET /tools`。

### 1.3 典型场景（阶段 C）

`POST /api/v1/runtime/runs`：
「研究任务 → 搜索 → 证据 → 比较 → 综合」一次跑完。
返回 `result.synthesis` 与 `/api/v1/research/sessions/{id}/synthesis` **同结构**，前端零改动。

---

## 2. 迁移前后架构

**迁移前**：三个入口各自执行
```
/agent    → AgentService → LangGraph Agent → 17 tools
/workflow → WorkflowStateGraph → 业务节点
/research → ResearchService → 计划 → 执行器 → 证据
```
各自有 checkpoint / 日志，但没有统一的预算与 trace。

**迁移后**（本次）：
```
POST /api/v1/runtime/runs
  → AgentRuntime.start()
      → ResearchService.create_session / approve_plan / run
          → iteration_check = ExecutionGuard.before_iteration（预算/取消）
      → ResearchService.synthesize()
      → TraceManager（真实事件 → SQLite）
```
原有三条入口**保持可用**；Runtime 是叠加的门面，不是替换。

---

## 3. 实际调用链（实测）

真实运行 `POST /api/v1/runtime/runs` 的输出：

```
status=completed  budget=4 iter / 3 tools  facts=16
session=RS-b3059e612a86  trace=TR-232d5083b9b4
```

Trace 事件分布（真实查询）：

```
10 events:
  run_created 1, plan_created 1, agent_decision 2, plan_approved 1,
  step_started 2, tool_call 2, run_finished 1
```

---

## 4. 关键设计决策与踩坑

1. **`create_agent` 不可用**：实测 `langchain.create_agent` 不存在；保留现有 StateGraph。
2. **预算检查不能放在 progress 回调**：`ResearchService._emit` 会吞掉回调异常。
   改为通过 `iteration_check` 注入 run 循环，预算耗尽才会真正终止。
3. **progress 事件是扁平结构**：`{"event": name, **payload}`，不是 SSE 的嵌套 `data`。
   初版读错导致 trace 里 step_id/tool 为空，已修并加断言。
4. **脱敏必须递归**：初版只处理 str，dict 类型的 `params={"api_key": ...}` 会泄露密钥。
   改为 `sanitize_payload` 递归清洗，并加测试。
5. **预算耗尽不能卡 running**：`ResearchService.run` 无 finally；Runtime 捕获后显式把 session 降级为 paused。
6. **token 不估算**：模型调用拿不到 per-call token 时记 None，不编造数字。

---

## 5. 安全

- 默认本地 `qwen3:4b`，无隐式云端 fallback（沿用 Router 与 Agent 的既有约束）。
- Agent 只能选 Tool Registry 中注册的 17 个工具；无任意 Python/SQL/Shell 执行。
- 副作用工具标记 `permission=confirm`、`side_effect=true`、`idempotency_policy=confirm_required`。
- Trace 不记录 API Key、绝对路径、论文正文；递归脱敏已测试。

---

## 6. 未完成 / 风险

- **阶段 D 未做**：`/agent` 与 `/workflow` 尚未接入 Runtime。
- **模型调用 token 未逐次记录**：Router 目前只提供全局 usage.jsonl，Runtime 记 `tokens=None`。
  要精确到 per-call 需要改 Router 接口，未做（避免影响 20 个既有调用点）。
- **auto_approve=true 时跳过用户确认**：虽然副作用工具仍需 `confirmed_side_effects`，
  但默认自动批准计划是本次确认的选择。
- **新增 2 张表需要迁移 v4**：现有库会自动升级；回滚需手工删表。
