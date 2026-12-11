# PaperFlow Agent Runtime 迁移计划

**日期**：2026-12-08
**状态**：待用户确认。**本计划尚未实施**。
**依据**：`reports/AGENT_RUNTIME_AUDIT.md` 的实测结论。

---

## 0. 核心判断（先说清楚）

任务书要求「建立统一 Agent Runtime」，但审计发现项目已有三套编排实现和 3901 行的
`app/research/`。因此本计划**不新建一套平行 Runtime**，而是：

> 把 `ResearchService` 提升为统一的 Agent Runtime 门面，新增薄薄的
> `AgentRuntime` 外壳负责预算、模型计数与统一 trace；现有 graph/workflow
> 保持兼容，按阶段接入。

这样避免「新建一套 → 两套并存 → 用户不知道用哪个」的结果。

---

## 1. 分期方案

### 阶段 A：Runtime 门面 + 统一预算/trace（先交付闭环）

**目标**：一个典型场景端到端跑通——
「研究任务 → 搜索本地论文 → 检索证据 → 比较 → 生成结果」。

新增文件（薄层，预计 < 500 行）：

| 文件 | 职责 | 复用点 |
|---|---|---|
| `app/runtime/__init__.py` | 包入口 | — |
| `app/runtime/budget.py` | `RuntimeBudget`：iterations / model_calls / tool_calls / retries / tokens / timeout | 复用 `app/llm/usage.py` 的真实 usage |
| `app/runtime/trace.py` | `TraceManager`：单次 run 的 trace_id，记录计划/模型调用/工具/决策/终止原因 | 复用 `research_events` 表与 `ResearchStore` |
| `app/runtime/guard.py` | `ExecutionGuard`：预算检查、超时、取消、安全终止 | 复用 `TaskManager` 的 cancel Event |
| `app/runtime/runtime.py` | `AgentRuntime`：编排门面，委托 `ResearchService` 执行 | **不重写计划/执行器** |

对现有代码的最小改动：

- `ResearchService.run()` 增加可选 `budget=` / `trace=` 参数（默认 None，保持兼容）；
- `ResearchExecutor.execute()` 的 `ToolOutcome` 增加 `duration_ms` 与实际 token（若可得）；
- `ResearchStore` 增加 `research_traces` / `research_trace_events` 两张表（迁移版本 +1，
  **不改现有表**，可删除新表回滚）。

**不做**：
- 不动 `langchain.create_agent`（实测不存在）；
- 不动 `app/graph/agent_workflow.py` 的 StateGraph；
- 不动 `app/workflow/`；
- 不改任何前端 API 返回结构。

### 阶段 B：统一 Tool Registry 元数据

在 `app/runtime/tool_registry.py` 建立**注册表**，包装现有 17 个 `@tool` 与 research 白名单：

每条工具记录：
```
name / description / input_schema / handler /
timeout / retry_policy / permission / side_effect / idempotency_policy
```

来源：
- name/description/schema/handler → 现有 `StructuredTool`；
- permission/side_effect → 现有 `SIDE_EFFECT_TOOLS` / `HIGH_COST_TOOLS`；
- timeout/retry → 新增声明式配置（默认值来自 `DiscoveryConfig`）。

**Agent 只能从注册表选工具**——现有 `ALLOWED_TOOLS` 已是这个语义，改为引用注册表。

### 阶段 C：迁移一个典型场景

选择场景：**「查找近三年多模态对齐综述 → 搜索 → 证据 → 比较 → 结果」**。

具体：
1. 新增 `POST /api/v1/runtime/runs`（创建 run，返回 run_id/trace_id）；
2. 复用 `ResearchService.create_session` → `approve_plan` → `run`；
3. 通过 `AgentRuntime` 注入 budget 与 trace；
4. 输出与 `/api/v1/research/sessions/{id}/synthesis` **同结构**的结果（前端零改动）；
5. 前端可选新增入口，先不强制迁移。

### 阶段 D：其余模块逐步接入（本次不做）

- `app/graph/` 对话 Agent 接入 Runtime；
- `app/workflow/` 流水线接入 Runtime；
- 报告生成接入 Runtime；
- 全部完成后再考虑是否废弃旧入口。

---

## 2. LLM 调用约束

- 所有模型调用继续经 `get_model_router().client_for()`（已有 20 处符合）。
- 默认本地 `qwen3:4b`。
- `AgentService` 现有「非 ollama 配置直接拒绝」策略延续到 Runtime。
- **不实现隐式云端 fallback**。
- Runtime 每次模型调用前检查 `budget.model_calls`，调用后从真实 usage 累加 token。
  拿不到 usage 时记 `None`，**不估算**。

> 关于任务书第 5 节「LangGraph 1.x 优先评估 create_agent」：
> 实测 `langchain.create_agent` 不存在。因此采用现有 `StateGraph` + 自定义节点，
> 这是兼容当前版本的唯一现实选择。

---

## 3. 预算与安全

| 参数 | 默认值 | 来源 |
|---|---|---|
| `max_agent_iterations` | 8 | 对齐现有 `MAX_STEPS` |
| `max_model_calls` | 24 | 新增（约为 iterations × 3 上限） |
| `max_tool_calls` | 24 | 新增 |
| `max_retries` | 2 | 对齐 `DiscoveryConfig` |
| `token_budget` | None（不限制，仅记录） | 避免误伤本地模型 |
| `task_timeout` | 300s | 对齐现有 agent 超时 |
| `cancellation` | 复用 `TaskManager` cancel Event | 不重复实现 |
| `safe_termination` | 预算耗尽返回 `status=budget_exhausted` + 部分结果 | 不伪装成功 |

禁止：任意 Python / SQL / Shell / 文件操作工具注册进 Runtime。
现有 `ALLOWED_TOOLS` 白名单延续。

---

## 4. 持久化与恢复

- 使用 `SqliteSaver`（已验证可用）。
- 新增 `research_traces` / `research_trace_events` 表，**只新增不改写**。
- 迁移脚本遵循项目 `apply_migrations` 规范，版本 +1。
- 回滚：删除新表即可，现有 `research_sessions` / `api_tasks` / 论文库不动。
- ID 体系：
  - `thread_id` = 会话（现有 `session_id`）
  - `task_id` = 单次运行（新增 `run_id`）
  - `trace_id` = 可观测轨迹（新增）
  三者显式区分，避免混用。

---

## 5. Trace 记录内容

来自**真实执行事件**，不由模型生成：

- 用户目标；
- Agent 计划（来自 `research_plans`）；
- 每次模型调用：时间、任务类型、模型名、真实 token、耗时、是否缓存命中；
- 工具选择与参数摘要（脱敏后）；
- 工具结果摘要、证据 ID、耗时；
- 错误与重试；
- 终止原因（completed / budget_exhausted / cancelled / timeout / error）；
- 最终结果评估结果（facts/inferences/suggestions 数量）。

敏感信息处理：不记录 API Key、不记录绝对路径、不记录完整论文正文。

---

## 6. 测试计划

优先 Mock，最后用真实 Qwen3:4B 跑一次端到端：

| 测试项 | 方法 |
|---|---|
| 正常工具循环 | Mock executor |
| 多工具连续调用 | Mock executor |
| Agent 主动结束 | Mock planner 返回 finish |
| Agent 重新规划 | 首轮空结果 → 改词步骤 |
| 工具报错有限重试 | Mock 抛错 + retry_policy |
| 参数错误 / 权限拒绝 | schema 校验 + 副作用工具未确认 |
| 预算耗尽 | 小 budget，断言 status |
| 超时与取消 | 短 timeout + cancel Event |
| Checkpoint 恢复 | SqliteSaver + resume |
| 重复执行幂等 | 同 thread_id 两次 run |
| Structured Output 失败 | Mock 返回非法 JSON → 回退规则 |
| 模型不可用 | Mock client 抛错 |
| Trace 完整性 | 断言事件序列含真实 tool_call_id |
| 旧 API 兼容 | 回归 `/api/v1/research/*` 与 `/api/v1/agent/*` |

验收基线：现有 **653 passed / 1 skipped** 不得下降。

---

## 7. 交付物（实施阶段）

任务书要求的四份报告将在实施后产出：
- `reports/AGENT_RUNTIME_IMPLEMENTATION.md`
- `reports/AGENT_RUNTIME_TEST_REPORT.md`
- `reports/AGENT_RUNTIME_MIGRATION_REPORT.md`
- `reports/AGENT_RUNTIME_ARCHITECTURE.md`

当前已产出审计与计划两份。

---

## 8. 待用户确认的选择点

1. **是否接受「不新建平行 Runtime，而是提升 ResearchService 为门面」？**
   这是本计划的核心前提。若您坚持要独立 `app/runtime/` 重写，请明确。
2. 阶段 A–C 是否一次性实施，还是先只做阶段 A？
3. `token_budget` 默认不限制（仅记录）是否接受？本地 4B 模型 token 便宜，
   硬限制可能误伤长任务。
4. 前端是否本轮就接入 `/api/v1/runtime/runs`，还是先保持现有 `/research` 页面不动？

---

## 9. 明确不做的（避免范围蔓延）

- 不升级任何依赖。
- 不重写论文管理 / RAG / 前端 / 数据库 / 任务系统。
- 不启用 MCP 到后端运行时。
- 不实现云端 fallback。
- 不执行 git reset / clean / 覆盖用户文件。
