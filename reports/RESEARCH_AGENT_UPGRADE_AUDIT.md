# PaperFlow Research Agent 升级 — Phase 0 项目审计报告

> 审计日期：2026-12-08  
> 审计范围：`D:/学习/PapperFlow` 全仓库（只读）  
> 审计方法：目录扫描 + 源文件逐层阅读 + Schema 抽取 + 调用链追踪  
> 阶段约束：**Phase 0 不修改任何业务代码、不重建数据库、不重建 Chroma 索引**。本报告为本阶段唯一交付物之一。  
> 证据口径：文中所有"已有"结论均来自实际代码核验并标注文件/行号；未做模型真机推理、未做前端 E2E 点击验证，相应结论明确标记为"静态核验，未运行验证"。

---

## 1. 执行摘要（结论先行）

1. **项目不是空底座，而是已具备完整的 LLM 统一层、Agent 执行闭环、证据校验、任务中心与独立 SQLite 迁移体系。** 用户任务书中 Phase 4（Research Agent 执行能力升级）描述的多数机制——任务理解、规划、工具白名单、参数校验、副作用隔离、有限自适应、检查点、暂停/恢复/取消、执行轨迹、事实/推断分离——在 `app/research/` 中**已经实现并有测试覆盖**。Phase 4 不应重做，而应做"统一入口 + 预算控制 + 报告质量检查"的增量补齐。
2. **Phase 1（文献库智能报告）的最大缺口不是 PDF 解析或证据核验，而是"分阶段章节级 Agent 分析"与"报告版本管理"。** 当前分析是**单次**把 ≤16000 字符的优先级拼接上下文喂给 Qwen，一次输出 10 字段 JSON（`app/analysis/paper_analyzer.py:174-233`）；结果以 `analysis_json` 单列覆盖写（`app/analysis/store.py:214-247`），没有 `report_versions`，没有中文总结/技术报告两类独立产物。
3. **Phase 2（适配度分析）几乎从零开始。** 搜索排序是纯规则加权（`app/discovery/search_service.py:51-57, 441-468`），代码注释明确"不使用模型打分"；无研究偏好表、无评分表、无批量分析入口。
4. **Phase 3（Automation Workspace）完全缺失。** 全前端 grep 无 `automation/cron/schedule/定时` 任何匹配；任务中心是"一次性后台任务 + 幂等去重"，不是可持久化、可暂停、可定时的自动化定义。
5. **Token 统计真实、可区分估算：** 真实值来自 Ollama 响应的 `prompt_eval_count` / `eval_count`（`app/llm/client.py:344-345, 396-397`），估算仅用于请求前上下文守卫（`CHARS_PER_TOKEN=3.4`，`app/llm/client.py:40, 202-209`）；本地模型 `estimated_cost` 恒为 `None`（`app/llm/usage.py:79, 198`），不伪造费用。**但缺少任务级 Token 预算与最大 LLM 调用次数限制**。
6. **数据层可安全增量扩展：** 项目已有 `app.core.schema_version.apply_migrations` 的版本化迁移机制（如 `app/api/task_store.py:80-88`、`app/research/store.py:269-270`），新表应放独立 SQLite 或走追加式迁移，无需重建旧库。
7. **发现 1 个真实代码缺陷（非本次改造引入）：** `app/library/folder_import.py:406` 读取 `getattr(analysis_outcome, "error", "")`，而 `AnalysisOutcome` 的实际字段是 `error_message`（`app/analysis/analysis_service.py:74`），导致本地导入失败原因始终为空字符串。建议在 Phase 1 顺带修复（单行改动）。

---

## 2. 技术栈与仓库现状（静态核验）

| 层 | 实际技术 | 证据 |
|---|---|---|
| Python | 3.11.18（`D:\anaconda3\envs\local-agent`） | `requirements.txt:3-5` |
| 后端 | FastAPI + uvicorn + sse-starlette | `requirements.txt:45-47`，`app/api/main.py` |
| LLM | 统一 Provider（Ollama/OpenAI兼容/Anthropic/Gemini）+ 任务级 Router | `app/llm/providers/`，`app/llm/model_router.py` |
| Agent | LangGraph（两套图）+ LangChain `@tool` + `bind_tools` | `app/graph/agent_workflow.py`，`app/workflow/graph.py` |
| 数据 | 多个独立 SQLite（`paper_registry_v2` / `api_tasks` / `research` / `model_configs` / `agent_memory` / checkpoints） | `data/database/`，`app/research/store.py:36` |
| 向量 | Chroma 1.5.x，中文路径自动落到 `%LOCALAPPDATA%/PaperFlow/chroma` | `README.md:254-258` |
| 前端 | React 18 + TS + Vite 6 + AntD 5 + React Router 6 + TanStack Query 5 + Axios | `frontend/package.json` |
| 测试 | pytest 31 个后端文件 + vitest 4 个前端文件 | `tests/`，`frontend/src/**/*.test.ts` |

**已有文档资产：** `reports/` 下已有 27 份审计/基线/进度报告（含 `DEVELOPMENT_STATUS.md` 2026-12-08 更新）。本报告的定位是**针对本次升级需求的功能映射审计**，不重复历史结论；历史报告中声称的能力均以代码为准重新核验。

---

## 3. 分层审计结果

### 3.1 LLM Layer — 已有，可复用

| 能力 | 状态 | 证据与说明 |
|---|---|---|
| 统一 LLM Router | **已有** | `app/llm/model_router.py:68-176`。优先级：显式 `config_id` > 任务绑定 > 全局默认 > 本地 Ollama 回退；显式指定失败不静默换模型（`:141-152`）。 |
| 本地优先 / 不自动上云 | **已有** | `app/llm/model_router.py:9-15, 206-226`；Agent 链路额外强制只接受 Ollama（`app/graph/agent_nodes.py:67-92`）。 |
| Provider 实现 | **已有** | `app/llm/providers/`：`ollama_provider.py`、`openai_compatible.py`、`anthropic_provider.py`、`gemini_provider.py`，统一继承 `BaseProvider`（`app/llm/base.py:230-385`）。 |
| 结构化输出 | **部分已有** | `BaseProvider.structured_output`（`app/llm/base.py:332-372`）只做 JSON 解析 + `required` 字段存在性检查，**不做完整 JSON Schema 校验**；业务层需 Pydantic 兜底（设计上是有意分层）。 |
| Tool Calling 能力声明 | **已有但保守** | `OllamaProvider.capabilities.tool_calling=False`（`app/llm/providers/ollama_provider.py:48-65`），注释说明"本项目业务链路未使用"。**但 Agent 链路确实通过 `ChatOllama.bind_tools` 使用工具调用**（`app/graph/agent_nodes.py:30-35, 341-350`）——这是两条并存的实现，能力声明与实际使用不一致，Phase 4 需统一口径。 |
| Token 真实统计 | **已有** | `app/llm/client.py:344-345, 396-397` 读取 Ollama 真实 `prompt_eval_count`/`eval_count`；失败时记 `None`（`:317-323`），不估算。 |
| Token 估算（请求前守卫） | **已有且明确区分** | `CHARS_PER_TOKEN=3.4`（`app/llm/client.py:40`），`_guard_input_size` 按字符估算并拒绝超限（`:200-209`）。 |
| 费用 | **不伪造** | `app/llm/usage.py:79, 198` `estimated_cost=None`。 |
| 有限重试 / 取消检查 | **已有** | `retry_call`（`app/llm/base.py:196-227`）：只重试 `retryable=True`，指数退避，`cancel_check` 每次尝试前检查。 |
| Prompt Registry | **缺失** | `prompts/` 下 7 个纯文本模板，无注册表/版本管理机制；版本目前靠常量（如 `PROMPT_VERSION = "structured-v1"`，`app/analysis/paper_analyzer.py:45`）。 |
| 任务级 Token 预算 / 最大调用次数 / 预算告警 | **缺失** | 仅有 Agent `MAX_STEPS=8`（`app/api/services/agent_service.py:43`）与 Research `max_steps`（默认 8，`app/api/routers/research.py:76`），无 token 维度预算。 |

### 3.2 Agent Layer — 已有双链路，需统一

项目存在**两条真实可运行的 Agent 链路**：

**链路 A：Agent 对话（自由工具选择）**
- 入口：`POST /api/v1/agent/chat`（`app/api/routers/agent.py:39-97`），前端"AI 助手 → Agent 对话"。
- 图：`memory_retrieve → agent → (tools_condition) → ToolNode → agent → memory_save`（`app/graph/agent_workflow.py:27-86`）。
- 工具：17 个 `@tool`（`app/tools/paper_tools.py:673-694`，README 写 16 个，实际 17 个）。
- 安全：删除需 `confirm=true` 二次确认（`app/tools/paper_tools.py:184-204`）；失败用显式前缀识别（`:25-33`）。
- 轨迹：`steps` 从真实 `AIMessage.tool_calls` / `ToolMessage` 提取（`app/api/services/agent_service.py:70-100`），**不是模型事后编造**。
- 上下文治理：历史按字符预算裁剪，保留 tool_call/tool_result 配对，不拆散（`app/graph/agent_nodes.py:267-338`）。
- 保护：8 步上限、300s 墙钟超时、checkpoint 恢复失败轨迹（`app/api/services/agent_service.py:42-48, 156-172, 202-223`）。
- 已知限制：超时后 worker 线程无法强制终止，会继续占用本地 LLM 槽位（代码注释 `:218-223`）。

**链路 B：Research Agent（受控计划执行）**
- 入口：`/api/v1/research/sessions/*`（`app/api/routers/research.py:104-447`），前端 `/research` 页面。
- 状态机：`planning → awaiting_approval → running → awaiting_approval | completed | paused | cancelled`（`app/research/service.py:1-15`）。
- 规划：规则优先（意图识别 `detect_intent`，`app/research/planning.py:99-125`），模型可选补充；模型输出经 `validate_plan` 严格校验（工具白名单 + 1–8 步 + 参数仅标量，`:174-209`），失败回退确定性模板（`:212-241`）。策略拆解同理（`app/research/strategy.py:180-213`）。
- 工具执行：`ResearchExecutor.execute` 白名单校验 + Pydantic `args_schema` 参数校验 + 副作用工具需显式确认 + 失败分类可重试性（`app/research/executor.py:124-180`）。
- 动态规划：`_adapt_after_step` 在空命中/可重试失败时插入"放宽检索式"步骤，**每会话最多 2 次**（`app/research/service.py:54, 349-403`）；`broaden_query` 有界（`app/research/strategy.py:400-417`）。
- 检查点/恢复：副作用步骤标记 `safe=false`，恢复时拒绝自动执行并要求显式确认（`app/research/service.py:291-304, 438-474`）。
- 结果质量：`synthesize` 强制事实/推断/建议分离，无证据时不生成推断与建议（`app/research/service.py:799-944`）；语义冲突模型输出必须逐字匹配证据原文才被采纳（`app/api/routers/research.py:355-371` 注释）。
- 事件轨迹：落 `research_events` 表，SSE 用自增 `seq` 作游标，跨进程可读（`app/api/routers/research.py:25-62, 391-447`）。

| 能力 | 状态 | 说明 |
|---|---|---|
| 统一 Agent 入口 | **缺失** | A/B 两条链路独立，入口、状态库、工具调用方式不同；无统一"自然语言 → 意图 → 选择链路"的调度层。 |
| Tool Registry（带元数据） | **部分已有** | 工具有 `TOOLS` 列表 + `ALLOWED_TOOLS` 白名单 + `SIDE_EFFECT_TOOLS` + `HIGH_COST_TOOLS`（`app/research/planning.py:29-66`），但**无统一的权限/超时/是否可重试/输出 Schema 登记表**。 |
| 动态规划 | **已有（有界）** | 见 `_adapt_after_step`，但仅覆盖检索类工具，且是规则驱动而非 LLM 自主重规划。 |
| 质量检查 | **部分已有** | Schema、证据存在性、事实/推断分离已有；**报告层面的重复内容检查、引用存在性检查、长度限制、完整性检查尚无统一入口**。 |
| 预算控制 | **部分已有** | 步数上限 + 墙钟超时已有；Token 预算、最大 LLM 调用次数、预算告警无。 |

### 3.3 Research Intelligence Layer — 报告与评分现状

**已有的结构化分析（可复用）：**
- PDF 解析：复用 `app/rag/pdf_loader.load_pdf`，新增章节切分（强/弱标题词 + 字号 + 编号递增过滤）、参考文献切分、OCR 扩展协议（`app/analysis/pdf_parser.py:613-759`）。
- 页码锚点：所有章节与证据保留 PDF 原始 1-based 页码；`build_llm_context` 注入 `[[PAGE n]]` 标记（`app/analysis/pdf_parser.py:762-827`）。
- 10 字段结构化抽取：字段定义见 `app/analysis/schemas.py:29-54`（研究问题/动机/方法/模型结构/数据集/指标/结果/贡献/局限/领域），每字段含 `summary/items/pages/evidence`。
- 证据核验：`verify_evidence` 做 NFKC 归一化、跨页匹配、剥离页眉页脚、页码纠正、模型原始标注保留供审计（`app/analysis/analysis_service.py:152-309`）。
- 缓存去重：签名含 `parsed_sha256 + prompt_version + provider + config_id + model + context_chars`（`app/analysis/analysis_service.py:594-612`）；签名不匹配重算，写失败按"重算"处理（`:624-635`）。
- 失败状态：`ok / skipped / failed / pending` 明确区分，失败不覆盖已有 `analysis_json`（`app/analysis/store.py:249-266` 只改状态与 error）。

**关键缺口：**
| 需求 | 现状 | 证据 |
|---|---|---|
| 中文总结（10 个指定维度） | **无独立产物** | 现有 10 字段是英文技术键 + 中文标签，且字段集合与需求不一致（需求要"研究背景/目标/创新点/结论/适用场景"，现有无这些独立字段）。 |
| 技术报告（14+ 维度） | **无** | 无技术路线/数学公式变量解释/算法流程/对比方法/消融实验/复现难点等字段。 |
| 分阶段章节级 Agent 分析 | **无** | `analyze_structured` 是**一次** `generate_detail` 调用（`app/analysis/paper_analyzer.py:194-207`），无章节级分析、无跨章节整合、无 Agent 决定是否深挖某章节。 |
| 报告版本管理 | **无** | `paper_analysis.analysis_json` 单列覆盖写（`app/analysis/store.py:224-247`）；无 `report_versions` 表。 |
| 用户编辑 vs 模型生成区分 | **无** | 同上。 |
| 定制分析要求 / 指定重点章节 / 分析深度 | **无** | API `POST /papers/{id}/analyze` 无此类参数（`app/api/routers/analysis.py:14-32`）。 |
| 研究偏好配置 | **无全局表** | 仅 Research Agent 会话级 `save_preference`（`app/api/routers/research.py:271-279`），存于 `research_memory`，不作用于搜索。 |
| 适配度多维评分 / 阅读优先级 | **无** | 搜索只有规则 `rank_score`（`app/discovery/search_service.py:441-468`）。 |
| 评分历史 / 重新评分 / 权重配置 | **无** | 候选存 JSON 文件（`app/discovery/candidate_store.py:48-71`），无评分字段。 |
| 多论文比较 | **已有** | `POST /api/v1/compare`（`app/api/routers/analysis.py:35-59`）+ `app/assist/comparison.py`，可作为模板 D 的复用基础。 |

**CCF/SCI 判定（符合需求，勿改动）：** 由本地权威目录确定性匹配，不由模型判断；Fail-Closed（`README.md:51-88`，`app/tools/paper_tools.py:485-535`）。CCF 等级**不得**改为 LLM 判断。

### 3.4 Automation Layer — 完全缺失

- 无 `automation_definitions` / `automation_runs` 表，无触发管理器，无调度器。
- 现有 TaskManager 是"提交一次、后台执行、幂等去重、SSE 进度"（`app/api/task_store.py:23-51`，`app/api/task_manager.py:103-176, 336-371`），**不具备**定义持久化、定时触发、暂停/恢复定义、运行历史的语义。
- 模板 A–D 中，A（导入→分析）在文件夹导入路径部分存在（`app/library/folder_import.py:399-410`），B/C/D 的各原子能力已存在但无编排层。

### 3.5 Data Layer — Schema 全景与迁移风险

**已存在的库与关键表：**

| 数据库文件 | 关键表 | 用途 |
|---|---|---|
| `paper_registry_v2.sqlite` | `papers`, `paper_metadata_provenance/history/conflicts`, `paper_analysis`, `paper_classification`, `paper_tags` | 论文主库 + 分析/分类结果 |
| `api_tasks.sqlite` | `api_tasks`, `api_idempotency` | 后台任务与幂等 |
| `research.sqlite` | `research_sessions/plans/steps/evidence/decisions/strategies/memory/relations/checkpoints/narratives/semantic_conflicts/events`（12 张） | Research Agent 状态与轨迹 |
| `model_configs.sqlite` | `model_configs`, `task_bindings` | 模型配置与任务绑定 |
| `agent_memory.sqlite` | `long_term_memory` | Agent 长期记忆 |
| `agent_checkpoints.sqlite` / `paperflow_checkpoints.sqlite` | LangGraph checkpoint | 会话/流水线断点 |

**迁移机制：** `app.core.schema_version.apply_migrations(conn, component, migrations)` 带版本记录，失败不前进版本号；已在 research/task/model 库使用。新模块应沿用，**不要修改已发布版本号**。

**数据一致性风险清单：**
1. `paper_analysis.analysis_json` 单列覆盖：重生成报告若沿用该列会丢失旧版本 —— 必须先建 `report_versions` 再改写入路径。
2. 失败生成：`mark_analysis_failed` 不覆盖 `analysis_json`，该行为**正确**，新报告生成必须保持。
3. `folder_import.py:406` 取错字段名，`analysis_error` 恒为空 —— 影响失败可见性。
4. 两个 Agent 链路各有 checkpoint/事件库，统一入口时若共享 `session_id` 需加命名空间前缀，避免串会话。
5. Chroma 中文路径问题：`%LOCALAPPDATA%/PaperFlow/chroma`，任何迁移/清理必须先备份并显式确认（`README.md:254-258`）。

### 3.6 Frontend — 现状与缺口

**已有页面（10 个路由）：** Dashboard / Discovery / Library / Import / Tasks / Research / Assistant / Memory / Models / Settings（`frontend/src/router/index.tsx:17-106`）。全部接真实 API，无 mock 数据。

**可复用：**
- `Research.tsx` + `api/research.ts` + `types.ts:753-970`：已完整展示计划、步骤、工具、证据、决策、综合、记忆、模型综述、语义冲突 —— 可作为 Agent 执行页面的基础。
- `TaskCenter.tsx` + `useTaskEvents.ts`：SSE 实时进度、任务状态标签、详情抽屉 —— 可作为 Automation 运行历史的组件基础。
- `PaperDetailDrawer.tsx`：Tab 结构（概览/结构化分析/...，`frontend/src/components/PaperDetailDrawer.tsx:527-531`）—— 可直接挂接新报告 Tab。
- `Markdown.tsx`：报告渲染组件。

**缺口：**
- 文献库：无中文总结/技术报告 Tab、无重新生成/定制/历史版本/下载（仅有"结构化分析"Tab，`:285-291`）。
- 搜索页：无偏好配置、无适配度/优先级/推荐理由；只显示规则 `rank_score`（`frontend/src/pages/Discovery.tsx:285-291`）。
- Automation Workspace：无页面、无路由、无 API 类型（全前端 grep 零匹配）。
- Agent 执行页：Research 页已覆盖"受控计划"轨迹，但**自由 Agent 对话**的步骤展示在 Assistant 页，两者未统一。

### 3.7 测试体系与预算治理

- 31 个后端测试文件 + 4 个前端测试文件；`tests/conftest.py:44-120` 有严格的 session 级生产数据隔离（patch 模块属性、函数默认参数、导入时实例、tracker 路径、Chroma 路径）。
- HTTP 协议层用 `httpx.MockTransport`，默认不访问外网、不调用真实云端模型（`README.md:227-233`）。
- `tools/verify_research_model.py` / `tools/acceptance_agent_test.py` 用于真机验证，但**未见 pytest 级的"真实 Qwen3:4B 测试"独立标记（如 `@pytest.mark.real_model`）**。Phase 5 补测时应新增 marker，避免把 Mock 通过描述成真实模型通过。
- 取消：TaskManager 协作式取消（`cancel_requested`，`app/api/task_manager.py:82-83, 336-371`）；Research 取消/暂停为进程内 flag + 持久化状态（`app/research/service.py:88-89, 418-436`）。
- 超时：Agent 300s（`app/api/services/agent_service.py:48`）、搜索 90s（`app/api/routers/search.py:1`）、重试上限（`app/llm/base.py:196-227`）。
- **无任务级 Token 预算、无预算告警、无 AI 调用次数账本**（UsageTracker 是事后记录，不是事前限额）。

---

## 4. 识别出的重复实现 / 未接通功能

| 类型 | 具体项 | 建议 |
|---|---|---|
| 双 Agent 链路 | `app/graph/`（自由工具）与 `app/research/`（受控计划）并存 | 保留两者能力，Phase 4 增加统一入口路由，不合并代码 |
| 双 Workflow | `app/workflow/`（8 节点固定流水线）与 `app/graph/agent_workflow.py`（Agent 图） | 前者服务 pipeline 任务，后者服务对话；Automation 复用两者的原子能力，不新建第三套图 |
| PDF 文本提取 | 项目存在三处同类实现（`app/analysis/pdf_parser.py:5-9` 自述为"已知债务"） | 本次不重构；新代码统一走 `app/rag/pdf_loader.load_pdf` |
| 缓存机制分散 | 分析 sidecar 签名、搜索 `_response_cache`、QA 60s TTL、Provider 实例缓存 | 不统一重构；新报告缓存复用 `app.core.cache_keys.content_signature` |
| 未接通 | `app/research/` 的 `use_model=True` 生成能力默认不在 session 创建时调用，需显式 API 触发 | 属有意设计（"不自动烧算力"），Automation 需在配置里显式声明 |

---

## 5. 数据迁移风险评级

| 变更 | 风险 | 缓解措施 |
|---|---|---|
| 新增 `report_versions`（建议独立 SQLite `data/api/report_versions.sqlite`） | **低** | 独立库，删除即回滚；不动 `paper_registry_v2.sqlite` |
| 新增 `research_preferences` / `paper_relevance_evaluations` | **低** | 独立库或追加式迁移，不写旧表 |
| 新增 `automation_definitions` / `automation_runs` | **低** | 独立库；与 `api_tasks.sqlite` 通过 `task_id` 逻辑关联 |
| 扩展 `paper_analysis` 表加列 | **中** | 仅在必要时用 `ALTER TABLE ADD COLUMN`，先检查列存在性；禁止重建表 |
| 修改 `analysis_json` 写入逻辑 | **中高** | 必须先完成版本表并双写验证，再切换读路径；失败路径保持不覆盖 |
| Chroma 任何操作 | **高** | 本次 Phase 0–1 不涉及；如后续必须，先备份 + 显式用户确认 |

---

## 6. 依赖关系与实施顺序建议

```
Phase 1（报告）
  ├─ 依赖：LLM Router（已有）、PDF 解析（已有）、证据核验（已有）、cache_keys（已有）
  ├─ 新增：report_versions 表、分阶段章节分析编排器、中文总结/技术报告生成器
  └─ 前置：先定稿报告 Schema 与版本写入策略，再改分析入口

Phase 2（适配度）
  ├─ 依赖：Preference 存储（新）、LLM structured_output（已有）
  ├─ 复用：CCF/SCI 目录判定（已有，勿改）、搜索去重（已有）
  └─ 前置：评分维度/权重规则先定稿，避免模型随意加权

Phase 3（Automation）
  ├─ 依赖：Phase 1 报告 API + Phase 2 评分 API + TaskManager（已有）
  ├─ 新增：定义库、触发管理器、运行记录
  └─ 前置：确定定时语义（错过执行、重复执行、服务未运行）后再写调度

Phase 4（Agent 升级）
  ├─ 依赖：Phase 1/2/3 产出的工具注册
  ├─ 复用：ResearchExecutor（已有）、ResearchService 状态机（已有）
  └─ 重点：统一入口、预算控制、Tool Registry 元数据、报告质量检查

Phase 5（验收）
  └─ 全链路 + 真机 Qwen3:4B 标记测试 + 数据一致性核查
```

**不建议的顺序调整：** 先做 Phase 4 统一入口而不先做 Phase 1/2，会导致新工具无处注册；先做 Phase 3 定时而不先定稿报告/评分 API，会导致自动化定义反复改 Schema。

---

## 7. 未验证事项（明确声明）

以下结论**仅基于静态代码核验**，本次 Phase 0 未做运行时验证：

1. 未启动 FastAPI 服务、未调用任何 API 端点；SSE 行为依据代码推断。
2. 未调用真实 Qwen3:4B；报告生成质量、4B 模型工具选择稳定性沿用项目既有实测记录（`README.md:266-273`），本次未复测。
3. 未运行 pytest / vitest；测试覆盖结论基于文件清单与源码阅读。
4. 未打开浏览器验证前端交互；页面能力基于源码与类型定义。
5. 未连接 Chroma 检查索引一致性；未触碰 `data/` 下任何用户数据。
6. SQLite 表清单基于 DDL 源码与文件名；未对运行中的库执行 `sqlite_master` 只读查询（避免任何写锁风险）。

---

## 8. Phase 0 完成状态

- [x] 现有模块、调用链、数据库、前端、LLM Router、Agent、任务管理、报告生成、论文入库全部审计
- [x] 可复用 / 需扩展 / 未接通 / 重复实现 / 最小新增模块识别
- [x] 数据迁移风险与依赖关系输出
- [x] 未修改任何业务代码、未改动数据库、未触碰 Chroma

**等待用户确认后进入 Phase 1。**
