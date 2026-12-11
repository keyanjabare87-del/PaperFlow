# PaperFlow Research Agent 升级 — 功能实现映射表（Phase 0）

> 审计日期：2026-12-08  
> 配套文档：`reports/RESEARCH_AGENT_UPGRADE_AUDIT.md`（审计报告）  
> 状态定义：
> - **✅ 已有**：代码存在且行为可直接复用，字段/接口基本满足
> - **◐ 部分**：底层能力存在，但形态/覆盖度不满足本次需求，需扩展
> - **❌ 缺失**：无对应实现，需新增
> - **⛔ 禁止改动**：现有行为符合需求，改造会引入风险
>
> 本文件只做映射与规划，**不含任何代码改动**。

---

## 1. 产品目标总览映射

| # | 产品目标 | 状态 | 依赖的现有能力 | 主要缺口 |
|---|---|---|---|---|
| 1 | 入库自动生成中文总结 + 技术报告 | ◐ | PDF 解析、证据核验、缓存签名、文件夹导入触发 | 两类报告产物不存在；下载/手动入库不触发 |
| 2 | 定制分析要求 + 重新生成 + 历史版本 | ❌ | `analyze(force=)`、`Idempotency-Key` | 无版本表、无用户指令参数、无编辑版本 |
| 3 | 搜索论文 LLM 适配度 + 阅读优先级 | ❌ | 多源检索、去重、CCF/SCI 目录判定 | 无偏好表、无评分表、无批量分析 |
| 4 | 网页自定义自动化任务 | ❌ | TaskManager + SSE + 任务中心 UI（运行侧） | 无定义层、触发层、运行历史语义 |
| 5 | Agent 理解/规划/调用工具/验证/完成 | ✅/◐ | ResearchService 全闭环 + Agent 对话 | 两个入口未统一 |
| 6 | 分阶段发挥 Qwen3:4B，而非固定 Prompt | ❌ | 章节解析、结构化输出、有限重试 | 当前是单次 16k 上下文一次性抽取 |
| 7 | 确定性程序控制安全/数据/状态/预算/引用/工具 | ◐ | 白名单、参数校验、副作用确认、真实证据核验 | 无 Token 预算、无统一 Tool Registry 元数据 |

---

## 2. 功能一：文献库自动生成中文总结与技术报告

### 2.1 自动触发与去重

| 需求 | 状态 | 复用模块 | 需修改 | 需新增 |
|---|---|---|---|---|
| 搜索后导入触发 | ◐ | `app/api/services/api_service.py` 下载/入库流程 | 在入库成功后提交报告任务 | — |
| 手动上传 PDF | ❌（前端未见上传入口） | `paper_ingestion_service.ingest_pdf` | — | 上传 API + 前端入口（或复用本地导入） |
| 本地文件夹导入 | ◐ | `app/library/folder_import.py:399-410` 已触发 `analysis_service.analyze` | 把 analyze 换成/追加两类报告生成 | — |
| 库中未生成报告的论文 | ◐ | `AnalysisService.analyze_pending`（`app/analysis/analysis_service.py:692-717`） | 新增"按 report_type 查缺"逻辑 | — |
| 用户手动重新分析 | ✅ | `POST /papers/{id}/analyze`（`app/api/routers/analysis.py:14-32`） | 扩展报告类型参数 | — |
| 去重（同一论文不重复生成） | ◐ | `app/core/cache_keys.py` 签名机制；分析签名 6 要素（`:594-612`） | 签名增加 `report_type` / `user_instruction` / `report_template` | — |
| 内容变化允许重分析 | ✅ | 签名含 `parsed_sha256` | — | — |

**去重签名建议（新增维度）：**
`parsed_sha256 + report_type + prompt_version + model + config_id + user_instruction_hash + template_id + analysis_depth`

### 2.2 中文总结

| 需求维度 | 现有字段映射 | 状态 |
|---|---|---|
| 研究背景 | `research_motivation` 部分对应 | ◐ |
| 研究问题 | `research_problem` | ✅ |
| 研究目标 | 无独立字段 | ❌ |
| 核心方法 | `methodology` | ✅ |
| 主要创新点 | `contributions` 部分对应 | ◐ |
| 数据集 | `dataset` | ✅ |
| 实验结果 | `experimental_results` | ✅ |
| 研究结论 | 无独立字段 | ❌ |
| 局限性 | `limitations` | ✅ |
| 适用场景 | 无独立字段 | ❌ |
| 未说明显式标记 | `_clean_str` 把空值归为 `None`（`app/analysis/schemas.py:66-73, 71`），但无"未说明"字面标记 | ◐ |

**结论：** 不能把现有 `PaperAnalysis` 直接当中文总结交付。需定义独立的 `ChineseSummary` Schema（10 个需求维度 + 每维 evidence），由 Phase 1 新生成器产出。

### 2.3 技术分析报告

| 需求维度 | 现有覆盖 | 来源 |
|---|---|---|
| 论文技术路线 / 整体架构 / 核心模块 | `model_architecture`, `methodology` | ◐ |
| 数学公式与变量解释 | 无 | ❌ |
| 算法流程 | 无 | ❌ |
| 数据集与预处理 | `dataset`（无预处理） | ◐ |
| 实验设置 / 对比方法 | 无 | ❌ |
| 评价指标 | `evaluation_metrics` | ✅ |
| 消融实验 | 无 | ❌ |
| 核心实验结论 / 方法优势 / 局限 | `experimental_results`, `contributions`, `limitations` | ◐ |
| 复现难点 / 可借鉴设计 | 无 | ❌ |
| 按论文类型调整重点 | 无（当前所有论文同样 10 字段） | ❌ |

**实现建议：** 新增 `TechnicalReport` Schema；在章节解析阶段识别论文类型（算法/多模态/理论/实验），由 Agent 决定深挖哪些章节（复用 `ParsedPaper.section_by_keyword`，`app/analysis/schemas.py:375-382`），避免强制同构。

### 2.4 分阶段 LLM 分析

| 阶段 | 现有对应 | 状态 |
|---|---|---|
| PDF 解析 | `app/analysis/pdf_parser.py:613-759` | ✅ 可复用 |
| 章节识别 | 同上（强/弱标题 + 字号 + 编号过滤） | ✅ 可复用 |
| 内容分块 | `build_llm_context`（`:762-827`），按优先级切分但**一次拼接** | ◐ |
| 章节级分析 | 无 | ❌ |
| 关键内容抽取 | 10 字段一次性抽取（`app/analysis/paper_analyzer.py:174-233`） | ◐ |
| 跨章节整合 | 无 | ❌ |
| 中文报告生成 | 无 | ❌ |
| 证据校验 | `verify_evidence`（`app/analysis/analysis_service.py:152-309`） | ✅ 可复用 |
| 保存报告 | `AnalysisStore.save_analysis` 单版本覆盖 | ◐ 需改造 |
| Agent 决定是否深挖章节 | 无 | ❌ |
| 调用次数/Token/超时/重试上限 | 重试上限有（`max_retries=1`），次数/Token 预算无 | ◐ |

**最小新增：** 一个"章节分析编排器"（可放在 `app/analysis/` 新文件），调用现有 `PaperAnalyzer` 的 `generate_detail` 逐章节分析；中间结果复用现有签名落盘；最后复用 `verify_evidence`。**不要新建 Agent 框架。**

### 2.5 重新生成与定制

| 需求 | 状态 | 实现路径 |
|---|---|---|
| 重新生成中文总结/技术报告 | ◐ | 扩展 `POST /papers/{id}/analyze` 增加 `report_type` + `force` |
| 修改分析要求后生成 | ❌ | 请求新增 `user_instruction`，进入签名与 Prompt |
| 指定重点章节 | ❌ | 请求新增 `focus_sections`，编排器据此筛选章节 |
| 指定分析深度 | ❌ | 请求新增 `depth`（如 quick/standard/deep）影响章节数与预算 |
| 选择报告模板 | ❌ | 新增 `template_id` + 模板目录 |
| 查看生成历史 | ❌ | 依赖 `report_versions` 表 |
| 查看模型和 Prompt 版本 | ✅/◐ | `paper_analysis.model/prompt_version` 已有，新表沿用 |
| 比较不同版本 | ❌ | 新 API `GET /reports/{id}/diff` |
| 恢复历史版本 | ❌ | 新 API `POST /reports/{id}/restore`（生成新版本，不回滚覆盖） |
| 用户编辑报告 | ❌ | 新版本 `source=user_edit` |

### 2.6 报告版本管理（全部缺失）

| 字段 | 现有 | 新表设计 |
|---|---|---|
| report_id | ❌ | `RPT-{uuid}` 主键 |
| paper_id | ✅ | 逻辑关联 `papers.paper_id` |
| report_type | ❌ | `chinese_summary` / `technical_report` |
| generation_version | ❌ | 同 `(paper_id, report_type)` 内自增 |
| model_name / prompt_version | ◐ | 从现有字段沿用 |
| user_instruction | ❌ | 原文保存 |
| created_at / status / content / evidence / error | ◐ | 按需求字段设计 |

**写入约束（必须保持）：** 失败生成不得覆盖成功版本；新版本追加写入，不 UPDATE 旧行。现有 `mark_analysis_failed` 的"只改状态与 error、保留 content"行为是正确范例（`app/analysis/store.py:249-266`）。

---

## 3. 功能二：搜索论文 LLM 智能适配度分析

| 需求 | 状态 | 复用模块 | 需新增 |
|---|---|---|---|
| 用户研究方向等技术偏好 | ❌ | — | `research_preferences` 表 + CRUD API + 前端配置页 |
| 偏好不硬编码在 Prompt | ✅（当前无偏好，天然满足） | — | 生成 Prompt 时从存储注入 |
| Topic/Method/Problem/Research Value/Reproduction/Learning/Reading Priority 七维评分 | ❌ | `BaseProvider.structured_output` | 评分 Schema + 评分 Prompt |
| 每维 Score/Reason/Evidence/Missing Info（0–100） | ❌ | — | 评分结果 Schema（Pydantic） |
| 综合阅读推荐指数用可配置规则 | ❌ | — | 权重配置 + 确定性计算函数（不让模型自由加权） |
| 推荐等级（四档）由规则 + 必要条件决定 | ❌ | — | 规则引擎 |
| 推荐理由/值得阅读章节/注意问题/信息不足提示 | ❌ | — | 评分输出字段 |
| 不虚构 CCF 等级 | ⛔ 禁止改动 | `app/discovery/ccf.py` 目录匹配 + Fail-Closed | — |
| 不虚构 SCI 分区 | ⛔ 禁止改动 | `app/discovery/sci.py` | — |
| 保存评分 / 查看历史 / 重新评分 | ❌ | — | `paper_relevance_evaluations` 表（版本化） |
| 修改权重后重新计算 | ❌ | — | "确定性重算"路径（不调模型） |
| 自定义评分 Prompt | ❌ | — | Prompt 模板参数化 |
| 偏好/内容变化判断是否需要重调模型 | ❌ | — | 复用 `content_signature` 做评分签名 |
| 批量分析 | ❌ | — | 批量 API（走 TaskManager） |

**流程映射：**
```
搜索引擎检索   → SearchService.search()                    ✅ 已有
基础去重元数据 → Deduplicator + _apply_filters()           ✅ 已有
LLM 分析候选   → 新增 RelevanceAnalyzer                    ❌ 需新增
适配度评分     → 新增 structured_output + Pydantic 校验    ❌ 需新增
阅读优先级     → 新增确定性权重计算                        ❌ 需新增
用户选择导入   → POST /download + ingest                   ✅ 已有
```

**评分缓存判定：** 候选 `paper_id` + 候选内容 hash + preferences hash + weight hash + prompt_version + model/config → 复用则跳过模型，权重单独变化只做确定性重算。

---

## 4. 功能三：Automation Workspace

| 需求 | 状态 | 复用模块 | 需新增 |
|---|---|---|---|
| 自然语言创建任务 | ◐ | `app/research/planning.py` 的 `generate_plan` + `validate_plan`（模型→结构化+校验模式） | 任务配置 Schema + 解析 Prompt（复用模式，不复用意图） |
| 用户查看/修改/确认 | ◐ | Research 页"计划可编辑 + 批准"交互（`app/api/routers/research.py:127-138`） | Automation 配置编辑页 |
| 任务配置 Schema（17 项字段） | ❌ | — | `AutomationDefinition` |
| 触发方式：手动 | ◐ | TaskManager.submit | 定义层关联 |
| 触发方式：导入触发 | ◐ | `folder_import.import_files` 钩子 | 事件总线/回调注册 |
| 触发方式：搜索完成触发 | ◐ | `SearchService.search` 返回后 | 同上 |
| 触发方式：定时 | ❌ | — | 轻量调度器（见下） |
| 服务未运行/错过执行/重复执行 | ❌ | — | 明确语义 + 状态持久化 |
| 任务模板 A（论文自动分析） | ◐ | folder_import 已做 analyze | 模板化配置 |
| 模板 B（智能推荐） | ◐ | 搜索 + 下载原子能力已有；评分缺失 | 依赖 Phase 2 |
| 模板 C（定期监控） | ❌ | 搜索去重已有 | 依赖定时 |
| 模板 D（多论文比较） | ◐ | `POST /compare` + `app/assist/comparison.py` | 模板化配置 |
| 网页管理（列表/编辑/复制/启停/运行/日志/输出/重跑/删除） | ❌ | TaskCenter 组件可复用部分 | 新页面 `Automation.tsx` + API |
| 删除任务不删除论文/报告 | ✅（设计约束） | — | 删除只删定义，产出通过逻辑关联保留 |

**定时触发设计建议（最小方案，不引入分布式调度）：**
- 定义表存 `rrule` 或简化的 `interval + hour`；
- 进程内单例轮询线程每 60s 扫描 due 定义；
- `last_run_at` + `next_run_at` + 状态锁防重复；
- 服务未运行时**不补跑**（错过即跳过，记 `missed` 事件），除非用户显式配置 `catch_up=true`；
- 所有执行走现有 TaskManager，获得取消/心跳/恢复能力。

---

## 5. 功能四：Research Agent 执行能力升级

| 需求 | 状态 | 现有实现 | 建议动作 |
|---|---|---|---|
| 统一 Agent 入口（自然语言任务） | ❌ | A: `/agent/chat`；B: `/research/sessions` | 新增 `/agent/tasks` 调度入口，根据意图路由到两条链路之一，**不合并代码** |
| 理解意图/输入/目标/约束/工具/计划/输出 | ✅ | `detect_intent` + `build_strategy` + `generate_plan` | 复用 |
| 动态规划（中间结果影响后续） | ◐ | `_adapt_after_step`（最多 2 次，仅检索类工具） | 扩展可适配工具范围，仍设上限 |
| 不固化单一 Graph | ✅ | Research 是按步骤执行器，非固定 Graph | 保持 |
| 不允许无限制自由规划 | ✅ | `ALLOWED_TOOLS` 白名单 + `MAX_ADAPTATIONS=2` + `max_steps` | 保持 |
| Tool Registry（名称/描述/输入/输出 Schema/权限/超时/重试/副作用/状态） | ◐ | 有名称描述（`AgentService.list_tools`）、输入 Schema（`@tool` args_schema）、副作用集合 | 新增统一注册元数据对象，其余字段补齐 |
| 禁止模型自创工具执行 | ✅ | `ResearchExecutor` 双重白名单（`app/research/executor.py:135-139`） | 保持 |
| 执行闭环（理解→计划→执行→观察→判断→质检→完成） | ✅ | `ResearchService.run` 全闭环 | 保持 |
| 失败有限重试 + 记录 + 请求确认 | ✅ | `_classify_error` + `retryable` + `needs_confirmation` | 保持 |
| 禁止无限循环 | ✅ | `max_steps` + `MAX_ADAPTATIONS` | 保持 |
| 质量检查（Schema/字段/证据/引用/完整性/重复/长度） | ◐ | Schema、证据、事实分离已有；引用存在性、重复、长度、报告完整性无 | 新增 `ReportValidator`（确定性检查，不靠另一次 LLM 判断） |
| 执行轨迹真实 | ✅ | `research_events` 落库 + Agent `steps` 来自真实消息 | 保持；统一入口必须复用同一事件源 |

---

## 6. 逻辑分层与代码落点建议

| 逻辑层 | 现有落点 | Phase 1–4 新增落点（建议） |
|---|---|---|
| LLM Layer | `app/llm/` | 仅补 Prompt Registry 与任务 Budget 对象；**不新建 LLM 层** |
| Agent Layer | `app/graph/`, `app/research/`, `app/tools/` | 统一入口 + Tool Registry 元数据；复用 `ResearchExecutor` |
| Research Intelligence | `app/analysis/`, `app/assist/`, `app/discovery/` | 章节编排器、中文总结生成器、技术报告生成器、RelevanceAnalyzer |
| Automation Layer | 无 | `app/automation/`（新，最小模块）+ 独立 SQLite |
| Data Layer | `data/database/`, `app/*/store.py` | 独立 `report_versions` / `preferences` / `evaluations` 库或追加迁移 |

> 以上为逻辑分层，不要求按目录重建；优先在现有模块内增量扩展。

---

## 7. Token 与性能管理映射

| 需求 | 状态 | 现有 | 缺口 |
|---|---|---|---|
| 最大 LLM 调用次数 | ◐ | Agent 8 步 / Research 8 步 | 无 token 维度、无报告任务独立上限 |
| 最大输入 Token | ✅ | `PAPERFLOW_OLLAMA_NUM_CTX` + 字符估算守卫（`app/llm/client.py:200-209`） | — |
| 最大输出 Token | ✅ | `num_predict`（如 `AGENT_MAX_TOKENS=3072`、`DEFAULT_NUM_PREDICT=2560`） | — |
| 任务 Token 预算 | ❌ | UsageTracker 是事后记录 | 需事前 Budget 对象 + 超限失败状态 |
| 超时 / 有限重试 | ✅ | 300s / `retry_call` / `max_retries=1` | — |
| 任务取消 | ✅ | 协作式 Event + 节点边界 | Agent 超时后线程无法强制终止（已知限制） |
| 预算告警 | ❌ | — | 新增事件 `budget_warning` |
| 内容分块 / 章节级分析 | ◐ | 有分块拼接，无章节级独立分析 | Phase 1 补 |
| 中间结果结构化保存 | ◐ | 解析 JSON + 分析 JSON 落盘 | 章节级中间结果需新目录/表 |
| Prompt 缓存 / 分析结果缓存 | ◐ | 分析 sidecar 签名、搜索 TTL 缓存、QA 60s TTL | 统一复用 `content_signature` |
| 增量分析 / 已完成步骤复用 | ◐ | `analyze_pending` 跳过已分析 | 版本表需支持按 report_type 跳过 |
| 真实 vs 估算统计区分 | ✅ | 真实 `prompt_eval_count`/`eval_count`；估算只做守卫 | — |
| 本地模型不虚构费用 | ✅ | `estimated_cost=None` | — |
| 分类独立任务类型与调用记录 | ✅/◐ | `current_caller` ContextVar + `by_task_type` | 新增 report/relevance/automation caller 名 |

---

## 8. 前端升级映射

| 页面 | 需求 | 状态 | 可复用组件 | 新增工作 |
|---|---|---|---|---|
| 文献库 | 中文总结/技术报告 Tab、生成状态、重新生成、定制、历史版本、查看、下载 | ❌ | `PaperDetailDrawer` Tab 结构、`Markdown.tsx`、`TaskStatusTag` | 新报告 API 客户端 + 版本对比/恢复 UI |
| 搜索页 | 偏好配置、LLM 分析状态、适配度、优先级、推荐理由、分维度、批量分析/导入 | ❌ | Discovery 表格、批量选择（若有） | `api/preferences.ts`、`api/relevance.ts` + 配置抽屉 |
| Automation Workspace | 列表/自然语言创建/编辑/执行状态/日志/结果/暂停恢复 | ❌ | `TaskCenter`、`TaskDetailDrawer`、`useTaskEvents` | 新路由 `/automation` + 新页面 + API 类型 |
| Agent 执行页 | 目标/计划/当前步骤/工具/结果摘要/模型调用/Token/进度/错误/结果 | ◐ | `Research.tsx`（计划/步骤/证据/决策/综合齐全）；Assistant 的 Agent steps | 统一展示入口 + Token 消耗展示（数据来自 UsageTracker） |

**重要约束：** 执行轨迹必须来自真实执行事件。现有 `research_events`（DB 落库、SSE 游标）与 Agent `steps`（真实消息提取）符合要求，新增页面**不得**用模型生成描述性日志。

---

## 9. 数据库变更映射

| 建议新增表 | 必要性 | 建议库 | 关联方式 | 回滚方式 |
|---|---|---|---|---|
| `report_versions` | 必须 | 独立 `data/api/report_versions.sqlite` | `paper_id` 逻辑关联 | 删除库文件 |
| `research_preferences` | 必须 | 独立或新增库 | 全局单例或按用户 | 删除表/库 |
| `paper_relevance_evaluations` | 必须 | 独立库 | `paper_id`/候选 ID + 评分版本 | 删除库文件 |
| `automation_definitions` | 必须 | 独立库 | 拥有者 + 状态 + 版本 | 删除库文件 |
| `automation_runs` | 必须 | 同上或 `api_tasks.sqlite` 追加 | `task_id` 关联 TaskManager | 删除记录 |
| `agent_execution_events` | ◐ 可选 | 复用 `research.sqlite research_events` | `session_id` | 无需新建 |

**禁止事项：** 不重建 `paper_registry_v2.sqlite`、不清空 Chroma、不删除旧报告/用户数据、不修改已发布的 schema 版本号。

---

## 10. 测试映射（Phase 5 补充方向）

| 模块 | 已有测试（示例） | 需补充 |
|---|---|---|
| 报告生成 | `tests/test_analysis.py`（6 处相关）；解析/分析/证据核验已覆盖 | 正常论文、解析失败、空内容、重复导入、重生成、历史版本、LLM 失败、Schema 错误、引用不存在、中文总结/技术报告差异 |
| 适配度 | 无 | 偏好为空/完整、元数据缺失、内容不足、评分异常、重新评分、批量失败 |
| Automation | 无 | 创建/修改/手动/定时/暂停/恢复/重复触发/失败/取消 |
| Agent | `tests/test_research_agent.py`、`test_research_agent_advanced.py`、`test_workflow.py`、`test_task_resume.py` | 错误参数、工具失败、多步、无工具、迭代超限、预算超限、用户中断、状态恢复 |
| 真机模型 | `tools/verify_research_model.py` 等脚本 | **新增 `@pytest.mark.real_model` 独立标记**，与 Mock 测试分离，禁止把 Mock 通过称为真实模型通过 |

**测试隔离现状：** `tests/conftest.py:44-120` 已把生产 DB / Chroma / usage.jsonl / checkpoint 全部重定向到临时目录，扩展测试时必须沿用该 fixture。

---

## 11. 阶段交付门槛（建议，供用户确认后执行）

| 阶段 | 关键验收点（可机械核验） |
|---|---|
| Phase 1 | 两类报告 Schema 不同；`report_versions` 追加写；失败不覆盖成功；签名含 report_type/user_instruction；重复导入不重复生成 |
| Phase 2 | 七维评分均有 Score/Reason/Evidence/Missing；权重规则确定性可复算；偏好变更触发重评分；CCF/SCI 仍走目录 |
| Phase 3 | 自然语言→结构化配置可编辑可确认；定时不重复执行；删除定义不删产出；运行记录可追溯 |
| Phase 4 | 统一入口路由到真实链路；Tool Registry 元数据齐全；Token 预算可触发失败；轨迹来自真实事件；无无限循环 |
| Phase 5 | 全链路 E2E；既有 31 个后端测试 + 4 个前端测试全部通过；新增 real_model 标记测试单独运行；生产数据哈希不变 |

---

## 12. Phase 0 交付清单与确认请求

**已产出：**
1. `reports/RESEARCH_AGENT_UPGRADE_AUDIT.md` — 项目审计报告
2. `reports/FEATURE_IMPLEMENTATION_MAPPING.md` — 本文件（功能映射）

**未产出（按要求）：**
- 任何业务代码修改
- 数据库 Schema 变更
- 前端改动
- 真实模型推理 / API 运行验证

**请确认：**
1. 是否认可"Phase 4 多数能力已存在，只做统一入口/预算/质检增量"的判断？
2. 是否认可报告版本表采用**独立 SQLite**（回滚安全）而非扩展主库？
3. 是否认可定时采用**进程内轻量调度 + 错过不补跑**的最小语义？
4. 确认后进入 **Phase 1（文献库智能报告）**，并批准修复 `folder_import.py:406` 的字段名缺陷（单行改动）。
