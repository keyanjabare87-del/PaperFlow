# PaperFlow Agent Runtime 审计报告

**日期**：2026-12-08
**性质**：只读审计。本轮未修改任何业务代码（仅产出本报告与迁移计划）。
**方法**：直接读取源码、运行 `importlib.metadata` 查询真实版本、查询 API 返回；
凡未实际运行验证的判断均标注「代码推断」。

---

## 0. 结论摘要

项目**不是**从零开始。已有三套彼此独立的 Agent/编排实现，且各自有 persistent
checkpoint 与 tool 白名单。真正缺的是**统一的 Runtime 外壳**：统一预算、统一 trace、
统一工具元数据、统一 LLM 调用计数。

最关键的三个发现：

1. **LangGraph 1.2.24 / LangChain 1.5.2 已安装，但 `langchain.create_agent` 不存在**。
   任务书里「LangGraph 1.x 优先评估 create_agent」这条在本环境**不可行**（实测）。
   现有 `StateGraph` 是有效实现，应保留。
2. **所有业务侧模型调用都经 `get_model_router().client_for()`**（20 处），
   但有 3 处 `OllamaClient(...)` 直接实例化用于**可用性探测或 CLI**，
   不是业务推理调用。统一 Router 的覆盖率高，不需要大规模迁移。
3. **`app/research/` 已有 3901 行**，包含计划、执行器、证据、综合、策略、引用图、
   持久化和 21 个 API 端点。再新建一套「Agent Runtime」模块会重复。
   正确做法是把现有 `ResearchService` 提升为 Runtime 门面，而不是新建一个平行模块。

---

## 1. 实际版本（实测）

```
langchain              1.5.2
langchain-core         1.8.4
langgraph              1.2.24
langchain-ollama       1.2.0
langchain-text-splitters 1.2.0
langchain-chroma       1.2.0
chromadb               1.5.9
pydantic               2.14.4
httpx                  0.28.1
```

框架能力实测：

| 能力 | 结果 |
|---|---|
| `langchain.create_agent` | **不存在**（`hasattr=False`） |
| `langgraph.checkpoint.sqlite.SqliteSaver` | 存在 |
| `langgraph.types.interrupt` / `Command` | 存在 |

**含义**：不能照搬新版 `create_agent` 示例；保留 `StateGraph` + 自定义节点是兼容选择。

---

## 2. LLM 调用入口与调用链

### 2.1 统一入口

- `app/llm/model_router.py`：任务级路由，配置驱动，支持多供应商；`client_for(task, config_id, timeout)`。
- `app/llm/router.py`：兼容层，把 tier 映射到 task，并**保证本地客户端名不被云端配置污染**。
- `app/llm/client.py` + `app/llm/providers/*`：真实 HTTP 调用、重试、真实 usage 记录。
- `app/llm/usage.py` + `data/api/usage.jsonl`：真实 token 用量落盘（无估算）。

### 2.2 调用点统计（实测）

- `client_for(` 业务调用：**20 处**
- `.generate(` 业务调用：**17 处**
- 前者多于后者，说明部分调用只做配置解析/能力探测。

使用统一 Router 的模块（节选）：
`analysis/paper_analyzer.py`、`assist/qa.py`、`assist/comparison.py`、
`assist/deep_reading.py`、`assist/research.py`、`classification/classifier.py`、
`discovery/venue_extractor.py`、`graph/agent_nodes.py`、`api/services/api_service.py`、
`api/main.py`、`research/service.py`（间接）。

### 2.3 绕过 Router 的 3 处（实测）

| 位置 | 用途 | 判定 |
|---|---|---|
| `analysis/paper_analyzer.py:133` | 构造默认 `OllamaClient(model=model)` | 回退路径，仍是本地模型 |
| `classification/classifier.py:314` | 同上 | 回退路径，仍是本地模型 |
| `api/main.py:159`、`api/services/api_service.py:1163` | `OllamaClient().is_available()` | **可用性探测，不产生推理** |
| `assist/run_assist.py:121`、`workflow/run_workflow.py:382` | CLI 自建客户端 | CLI 路径，非 API 链路 |

**结论**：不存在"业务推理绕过 Router 调云端"的情况。本地优先策略在
`graph/agent_nodes.py:resolve_agent_model_config()` 中显式强制：非 ollama 配置直接拒绝。

---

## 3. 工具与工具注册

### 3.1 现有工具

- `app/tools/paper_tools.py`：**17 个** `@tool` 装饰的 LangChain StructuredTool，
  统一导出 `TOOLS`。
- `app/workflow/tools.py`：工作流侧工具封装，注释记录了 `@tool` 名字重复绑定的历史坑。
- `app/research/planning.py`：`ALLOWED_TOOLS` / `SIDE_EFFECT_TOOLS` / `HIGH_COST_TOOLS`
  白名单，`executor.py` 做 Pydantic schema 校验与副作用确认。

**缺口**：工具元数据分散。现有 `@tool` 提供 name/description/input_schema，但
`timeout`、`retry_policy`、`permission`、`side_effect`、`idempotency_policy` 只在
research 层以集合形式存在，没有每工具级别的完整记录。

### 3.2 MCP

`~/.workbuddy-ai/mcp.json` 配置 6 个 MCP，全部 `disabled=true`：
`windows-mcp`、`context7`、`playwright`、`filesystem`、`sequential-thinking`、
`paper-search-mcp`。

实测结论（前轮）：
- dblp API 返回 HTTP 202 反爬页；
- OpenReview `/notes` 403，`/notes/search` 200 但混 DBLP 导入记录；
- S2 匿名引用接口 429。

**判定**：MCP 不应进入 PaperFlow 后端运行时。它们是 WorkBuddy 会话侧工具，
与 PaperFlow 的服务内 Tool Registry 不在同一层。

---

## 4. 现有 Graph / Agent 实现

| 模块 | 职责 | 状态 |
|---|---|---|
| `app/graph/agent_workflow.py` | 对话 Agent：`memory_retrieve → agent → tools → memory_save`，`ToolNode` + `tools_condition` | 可用，带 SqliteSaver |
| `app/graph/agent_nodes.py` | Agent 节点、历史裁剪、模型配置校验 | 可用 |
| `app/workflow/graph.py` | 业务流程 StateGraph（检索→审核→下载→分析→分类） | 可用，支持 interrupt/Command |
| `app/workflow/nodes.py` | 1189 行业务节点实现 | 可用 |
| `app/api/services/agent_service.py` | Agent 对话服务封装，超时/线程/消息恢复 | 可用 |
| `app/research/service.py` | 研究编排：意图→计划→受控执行→证据→综合 | 可用，953 行 |

**问题**：三套编排入口并存（graph / workflow / research），没有统一生命周期与预算门面。
这不是"缺 Agent"，而是"缺统一的 Agent Runtime 外壳"。

---

## 5. Memory / Checkpoint / Task / Usage / Trace

### 5.1 已有

- **Checkpoint**：`SqliteSaver` 已用于 `agent_service.py:148` 和 `workflow/run_workflow.py:421`。
  `InMemorySaver` 仅在 `workflow/tools.py` 的无检查点测试路径出现。
- **Task**：`app/api/task_store.py` + `task_manager.py`，独立 SQLite `api_tasks.sqlite`，
  支持 cancel / resume / 心跳 / 幂等键 / 重复检测。
- **Memory**：`app/memory/store.py` 长期记忆；`app/research/store.py` 分层会话记忆
  （task_state / preference / evidence_facts）。
- **Usage**：`app/llm/usage.py` + `data/api/usage.jsonl`，记录真实 token。
- **Trace 雏形**：`app/api/observability.py` 记录 HTTP 请求日志；
  `research_steps` / `research_decisions` / `research_events` 记录真实执行事件。

### 5.2 缺口

- 没有跨三套编排的**统一 trace_id 串联**（模型调用、工具调用、决策、结果各自记在不同表/日志）。
- 没有 Agent 级的 token 预算与调用计数门面（usage 是全局的，不是 per-run）。
- `research_events` 是进程内写入 SQLite 的事件流，但 trace 未包含模型调用明细。

---

## 6. 论文搜索 / PDF / RAG / 报告 / 数据库接口

全部存在且可复用：

- 检索：`app/discovery/search_service.py` + 5 个源客户端（含本轮新增 `openreview_client.py`）。
- PDF：`app/analysis/pdf_parser.py`、`app/rag/pdf_loader.py`（pymupdf）。
- RAG：`app/rag/vector_store.py`、`app/assist/qa.py`。
- 报告：`app/reports/service.py`（由 `api_service.py:189` 惰性加载）。
- 数据库：`app/database/paper_registry.py`、`data/database/*`。

**无需重写**。Runtime 应以工具形式调用它们。

---

## 7. 测试与 API 影响面

### 7.1 测试基线（实测）

```
后端：653 passed / 1 skipped / 3 subtests（pytest -q）
前端：tsc -b 0 错误；vitest 21 passed
```

Agent 相关测试文件：
`test_agent_history.py`、`test_workflow.py`、
`test_research_agent.py`、`test_research_agent_advanced.py`、
`test_research_enhanced.py`。

### 7.2 API 兼容面

`/api/v1/agent/*`（对话 Agent）与 `/api/v1/research/*`（研究 Agent，21 个端点）
均已被前端使用。迁移必须保留这两个前缀，或提供兼容层。

前端 `Research.tsx` 依赖 researchApi 的解包契约（本轮刚修复 envelope 层级 bug），
后端返回结构不得随意改变。

---

## 8. 关键风险

1. **`create_agent` 不可用**：任务书第 5 节的第一选项在本环境不成立。
2. **模块膨胀**：`app/research/` 3901 行 + `app/workflow/` 3726 行。
   若新建独立 runtime 包，总量会继续膨胀，维护成本上升。
3. **预算控制分散**：`agent_service.MAX_STEPS=8`、`research_service.max_steps=8`、
   `recursion_limit=max_steps*2`，但模型调用数/token 无上限。
4. **Trace 不统一**：usage.jsonl、research_events、api_tasks、observability 四套日志
   各有 ID 体系，无法还原单次运行的完整链路。
5. **本地优先已强制，但云端模型在部分任务可配置**：迁移时不能隐式打开 fallback。

---

## 9. 审计边界声明

- 本报告中的版本号、框架能力、测试通过数、API 端点数、MCP 禁用状态均为**本轮实测**。
- 关于「某模块是否可复用」的判断基于源码阅读，属于**代码推断**，未经运行时全量验证。
- 未执行任何 git reset / clean / 覆盖操作；工作区已有修改保持原样。
