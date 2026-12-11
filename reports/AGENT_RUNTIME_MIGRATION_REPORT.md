# Agent Runtime 迁移报告

**日期**：2026-12-08
**范围**：迁移计划阶段 A–C 已完成；阶段 D 未开始。

---

## 1. 改动文件清单

### 新增（业务代码）

| 文件 | 说明 |
|---|---|
| `app/runtime/__init__.py` | 包入口 |
| `app/runtime/budget.py` | 预算模型与耗尽异常 |
| `app/runtime/guard.py` | 预算/取消守卫 |
| `app/runtime/trace.py` | 真实 trace + 递归脱敏 |
| `app/runtime/tool_registry.py` | 17 工具的统一元数据注册表 |
| `app/runtime/runtime.py` | AgentRuntime 门面 |
| `app/api/routers/runtime.py` | 3 个新端点 |
| `tests/test_agent_runtime.py` | 16 项专项测试 |

### 修改（业务代码）

| 文件 | 改动 |
|---|---|
| `app/research/service.py` | `run()` 增加可选 `iteration_check` 参数 |
| `app/research/store.py` | 迁移 v4：2 张 trace 表 + CRUD 方法 |
| `app/api/main.py` | 注册 runtime router |
| `app/research/executor.py` | 无改动（沿用既有统一结果信封） |

### 报告

- `reports/AGENT_RUNTIME_AUDIT.md`
- `reports/AGENT_RUNTIME_MIGRATION_PLAN.md`
- `reports/AGENT_RUNTIME_IMPLEMENTATION.md`
- `reports/AGENT_RUNTIME_TEST_REPORT.md`
- 本报告 `reports/AGENT_RUNTIME_MIGRATION_REPORT.md`
- `reports/AGENT_RUNTIME_ARCHITECTURE.md`

---

## 2. 迁移前后架构

**迁移前**：`/agent`、`/workflow`、`/research` 三套入口各自执行，预算分散、trace 分散。

**迁移后**：叠加统一门面（非替换）：

```
POST /api/v1/runtime/runs
  → AgentRuntime.start()
      ├─ ResearchService.create_session（计划）
      ├─ approve_plan
      ├─ run(iteration_check=ExecutionGuard)  ← 预算/取消在此生效
      ├─ synthesize
      └─ TraceManager → research_traces + research_trace_events
```

旧入口全部保留，返回结构不变。

---

## 3. API 兼容

| 前缀 | 状态 |
|---|---|
| `/api/v1/agent/*` | 未改 |
| `/api/v1/research/*` | 未改（21 个端点） |
| `/api/v1/runtime/*` | 新增 3 个：runs / traces / tools |

`result.synthesis` 与 research 的 synthesis 同结构，前端无需改动。

---

## 4. 数据迁移与回滚

- `research_traces`、`research_trace_events` 通过 `apply_migrations` v4 创建；
  不改写任何既有表。
- 回滚：删除这 2 张表并把 `schema_meta` 中 `research` 版本降回 3。
  论文库 / api_tasks / checkpoint 完全不受影响。
- 验证会话已从生产 research.sqlite 清理（session 数归零）。

---

## 5. 未迁移模块（阶段 D）

| 模块 | 状态 | 建议 |
|---|---|---|
| `app/graph/` 对话 Agent | 未接入 | 下一步把 `AgentService.chat` 包一层 Runtime budget/trace |
| `app/workflow/` 流水线 | 未接入 | 复用其 SqliteSaver，接 Runtime trace |
| `app/reports` 报告生成 | 未接入 | 作为工具注册进 Tool Registry |
| MCP | 不接入后端 | 保持 WorkBuddy 会话侧工具定位 |

---

## 6. 风险

1. `auto_approve=true` 默认跳过计划确认；副作用仍需显式 `confirmed_side_effects`。
2. per-call token 未接；trace 中 tokens 字段为 None（不估算）。
3. 多 worker 并发未验证。
4. 新增表需 v4 迁移；老库首次启动会自动升级。

---

## 7. Git 操作声明

未执行 `git reset` / `git clean` / 覆盖用户文件。工作区已有修改保持原样。
