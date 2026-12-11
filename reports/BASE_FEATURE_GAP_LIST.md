# PaperFlow 基础功能缺失清单

**审计日期**：2026-12-04
**分类标准**：
- **P0**：基本功能不可用（核心调用链断裂、无法完成基本任务）
- **P1**：功能存在但可靠性不足
- **P2**：基础体验缺失
- **P3**：暂时不需要（仅说明暂缓原因，不提出开发任务）

**说明**：本清单只列**功能缺失/未接通/不可靠**，代码 Bug 详见 `CODE_BUG_AUDIT.md`。

---

## P0：基本功能不可用

| 编号 | 缺失功能 | 当前状态 | 优先级 | 影响 | 最小修复建议 | 依赖 |
|---|---|---|---|---|---|---|
| **GAP-01** | Agent 记忆保存失败的隔离 | `memory_save_node`（`agent_nodes.py:145`）无异常保护；`extract_and_update_memories` 中 `llm.invoke` 异常直接向上传播 | **P0** | **记忆服务不可用时，整轮 Agent 对话返回失败，已执行的工具调用轨迹全部丢失**（用户看不到任何已完成的操作，包括已下载的论文） | `memory_save_node` 包裹 `try/except Exception`，失败仅记日志、不影响对话结果；`agent_service.chat` 保留异常前的 `steps` | 无 |
| **GAP-02** | Agent 请求级超时与取消 | `agent_service.chat`（`agent_service.py:83`）只设 `recursion_limit`，无超时；无取消机制 | **P0** | 单次对话最坏占用 LLM 槽位与 FastAPI 线程池约 40 分钟（8 轮 × 300s）；前端 600s 超时后后端继续运行，用户无法中止 | `graph.invoke` 外层加 `concurrent.futures` 超时或 `signal.alarm`（Windows 不支持）；建议改为异步任务 + 轮询，或用 `ThreadPoolExecutor` + `future.result(timeout)` | 需 `app/api/task_manager` 复用或新建 Agent 专用任务类型 |
| **GAP-03** | Agent 模型选择的实际生效 | `_resolve_client`（`agent_nodes.py:42`）把云端模型名传给 `build_legacy_chat_model`，后者只构造 `ChatOllama` | **P0** | 用户在前端选择云端模型 → Ollama 报模型不存在 → `except Exception` 静默回退本地 qwen3:4b。**UI 显示的模型与实际使用的不一致** | Agent 链路改用 `ModelRouter.client_for("research")` + LangChain 适配层；或明确禁用 Agent 的云端模型选项并在 UI 提示 | 需为 `BaseProvider` 增加 `bind_tools` 适配（当前 `tool_calling=False` 声明） |
| **GAP-04** | Agent 与后台任务的并发保护 | Agent/Memory 用 `ChatOllama`（httpx 直连），绕过 `OllamaClient._LOCAL_SEMAPHORE` | **P0** | 6GB 显存下，Agent 对话与后台 pipeline/分析任务并发推理 → OOM 或 CPU offload（项目注释已明确"没有并发推理余量"） | 将 `_local_slot()` 提取为独立模块，在 `legacy.build_legacy_chat_model` 返回的模型外包一层（可用 LangChain callback 或自定义 wrapper） | 无 |
| **GAP-05** | Agent 任务状态与 API 单例统一 | `paper_tools._api_service()`（`paper_tools.py:574`）创建**第二个** `PaperFlowApi` 实例 | **P0** | 第二个实例 `initialize()` 调用 `recover_interrupted()`，会**把第一个实例正在运行的任务标记为 failed**；Agent 创建的任务无法取消（`_cancel_events` 不共享） | `paper_tools._api_service()` 改为 `from app.api.dependencies import get_state; return get_state()`；工具层不再自建单例 | 无 |

---

## P1：功能存在但可靠性不足

| 编号 | 缺失功能 | 当前状态 | 优先级 | 影响 | 最小修复建议 | 依赖 |
|---|---|---|---|---|---|---|
| **GAP-06** | 分析结果页码的可靠性 | `verify_evidence` 已定位真实页码（`EvidenceCheck.matched_page`），但 `save_analysis` 保存的 `pages` 仍是模型标注值 | **P1** | 生产库 3 篇论文所有带证据的字段均为 `pages=[1]` + `verified=True`，且 `evidence.page` **全部为 `None`**；错误页码传播到详情页、深度阅读、多论文比较。<br>**影响范围已于 2026-12-04 修复后修正**：实测 22 条核验中**只有 2 个字段需要纠正**（`P-d87d482d5ae7.research_motivation` p1→p2、`P-de24ede0f541.contributions` p1→p2），真实错误率 9%。审计原判"实际 p3-p8"是先验推断，未逐条核验，**该判断错误** | `verify_evidence` 结束后把 `matched_page` 回写 `AnalysisField.pages` 与 `Evidence.page`；`save_analysis` 前执行 | 需先确认 `Evidence.page` 字段的写入路径（**已确认**：`model_dump()` 会序列化，修复已完成） |
| **GAP-07** | 输入长度检查与 num_ctx 管理 | `client.py:117-120` 不设 `num_ctx`，无输入长度检查 | **P1** | 实测 num_ctx≈8192；输入超 ~28k 字符时**静默截断**且模型幻觉（64k 字符时 prompt_eval=8194，输出偏离 schema），无任何警告 | 显式设置 `num_ctx`；在 `generate_detail` 入口按 `len(prompt)/3.4` 估算并超限时报错；修正错误注释 | 需评估更大 num_ctx 的显存开销 |
| **GAP-08** | SSE 进度的完整性 | `task_store.py:254` 截断到 200 行，`tasks.py:96` 用 `last_progress_len` 游标 | **P1** | 任务 emit 超 200 行后（pipeline limit=100 约 700 行；批量导入），**前端永久看不到后续进度** | 改用单调递增的进度序号（`seq`）而非数组长度作游标；或提高 `progress_limit` 并让 SSE 从 `seq` 增量读取 | 无 |
| **GAP-09** | 入库链路的 embedding 一致性守卫 | `PaperIngestionService._write_vectors`（`paper_ingestion_service.py:278`）直接 `add_texts`，绕过 `ChromaVectorIndex.add_chunks` 的 `guard_write` | **P1** | 切换 embedding 模型后入库会把不同向量空间的块混入同一集合，检索结果错乱且无报错 | `_write_vectors` 改为调用 `ChromaVectorIndex.add_chunks`（保留稳定 ID 语义） | 需统一两处的 chunk ID 公式 |
| **GAP-10** | 入库三步的原子性 | 登记 → 写向量 → 更新状态无事务；崩溃留下 `index_status='processing'` | **P1** | 半完成记录无自动恢复机制；`LibraryService.health()` 能检测但**未接入 API** | 启动时扫描 `index_status='processing'` 且超时的记录，标记为 `failed` 并提示 reindex；或接入 `health()` 到 `/api/v1/dashboard` | 无 |
| **GAP-11** | 任务取消的覆盖范围 | 仅 `download`/`pipeline` 支持运行中取消；`analyze`/`import`/`compare`/`reindex`/`reclassify` 返回 409 | **P1** | 用户无法中止耗时的分析/导入任务（单篇分析 54-89s，批量导入数十分钟） | 在 `AnalysisService.analyze` 与 `import_files` 的循环边界加 `should_cancel` 检查（已有 `WorkflowCancelled` 机制可复用） | 需 `TaskContext` 传递取消回调 |
| **GAP-12** | RAG 检索的相似度下限 | `min_score=0.0`（`qa.py:186`） | **P1** | 任何查询都会返回 k 条证据，不相关证据也进入上下文；模型可能基于弱相关证据生成"事实"（引文真实但答非所问） | `min_score` 默认提到 0.3（需实测确定）；或对 `answerable` 增加"证据平均分"门槛 | 需用真实问题集标定阈值 |
| **GAP-13** | 引用数值校验的准确性 | `_unsupported_numbers`（`citation.py:74`）只校验数值存在性 | **P1** | 误杀：claim 中的章节号/页码（"第 3 节"）被当数值，quote 中无 "3" 则整条事实被拒；误放行：claim "50 层" 而 quote 是 "ResNet-50" | 排除章节号/页码模式（如 `第\s*\d+\s*[节页]`）；对模型数字加语义一致性提示 | 无 |
| **GAP-14** | 跨论文引文重定位的处理 | `_relocate`（`citation.py:147`）允许跨论文匹配，注释说"不能当作证据"但代码仍返回 `verified=True` 的 fact | **P1** | 模型引用论文 A 的 evidence_id，quote 实际来自论文 B → 输出为事实且标记已校验 | 跨论文匹配时降级为 `LABEL_INFERENCE`；或禁止跨论文重定位 | 无 |
| **GAP-15** | 意图解析结果的可复现性 | `merge_intent`（`intent.py:333`）只校验合法性，不校验一致性 | **P1** | 实测同一 query 两次调用：年份 2024-2026 vs 2023-2026；focus_terms 3 项 vs 1 项 → 检索范围不可复现 | 对年份区间做"规则优先"合并（规则能解析时忽略模型值）；或对同一 query 缓存解析结果 | 无 |
| **GAP-16** | Memory 服务的资源管理 | `memory/store.py:16` `get_connection()` 返回裸连接，`with` 只提交不关闭 | **P1** | Windows 下句柄泄漏（项目其他 store 已修复此问题，memory 未修）；`retrieve_memories` O(N) 全量扫描 + 每次对话全量记忆入 prompt | `get_connection` 改为 `@contextmanager` 并 `finally: conn.close()`；记忆检索加 `LIMIT`；prompt 中记忆限制为 top-5 | 无 |
| **GAP-17** | Agent 会话历史的容量管理 | LangGraph checkpoint 累积全部 messages，无截断/摘要 | **P1** | 长会话上下文溢出（超 8192 token 后静默截断，行为退化） | 每 N 轮对历史做摘要压缩；或保留最近 K 条 + 长期记忆 | 需实现摘要逻辑 |
| **GAP-18** | 测试与生产数据的隔离 | 4 个测试写生产数据库/日志（`test_models_api.py`、`test_observability.py::TestLogEvent`、`test_services.py::test_defaults_unchanged`、`test_llm_client.py`） | **P1** | 本地/CI 跑测试会修改生产 `api_tasks.sqlite`（`recover_interrupted` UPDATE）、`paper_registry_v2.sqlite`（DDL）、`events.jsonl`/`usage.jsonl`（追加） | 新增 `tests/conftest.py`，用 `monkeypatch` 覆盖 `PAPERFLOW_API_TASK_DB`/`PAPERFLOW_MODEL_DB`/`DB_PATH`/日志路径到 `tmp_path` | 无 |
| **GAP-19** | 进度上限配置项的生效 | `ApiSettings.progress_max_lines`（`config.py:50`）被读取但从未传给 `TaskStore`（硬编码 200） | **P1** | 用户设置 `PAPERFLOW_API_PROGRESS_MAX_LINES` 无任何效果 | `TaskContext.emit` 传入 `progress_limit=self._progress_limit` | 无 |
| **GAP-20** | Agent 工具执行反馈的准确性 | `agent_service.py:127` 用 `content.startswith("错误")` 判断工具成功 | **P1** | 工具返回其他失败措辞（如"未找到"、"失败"）时误判为成功；中文前缀硬编码 | 工具统一返回结构化状态（如 `{"ok": false, "error": "..."}`），`ToolMessage` 解析 JSON 判断 | 需改造 17 个工具的返回格式 |
| **GAP-21** | Agent 批量导入的异步化 | `import_local_folder_confirmed`（`paper_tools.py:419`）在 HTTP 线程内同步执行 | **P1** | 批量导入（含 LLM 分析+分类+索引）阻塞 `agent_chat` 请求数十分钟；不受 TaskManager 管控，无进度、无法取消 | 改为 `api.submit_import(...)` 返回 task_id，Agent 用 `get_task_status` 回报进度（与 `download_selected_papers` 一致） | 无 |
| **GAP-22** | 模型健康检查的完整性 | `is_available()`（`client.py:497`）只检查 `/api/tags` 返回 200 | **P1** | `/api/v1/health` 报 "ok" 但 `qwen3:4b` 未拉取时所有推理失败；`/llm/preflight` 能发现但需手动调用 | `is_available(model)` 增加模型存在性检查（`/api/tags` 返回的 models 列表包含目标模型） | 无 |

---

## P2：基础体验缺失

| 编号 | 缺失功能 | 当前状态 | 优先级 | 影响 | 最小修复建议 | 依赖 |
|---|---|---|---|---|---|---|
| **GAP-23** | 证据引文的前端展示 | `PaperDetailDrawer` 不展示 `evidence`/`quote`/`verified` 详情 | **P2** | 用户看不到"这条结论的原文依据是什么、是否通过核验"，只能看到 `verified` 布尔值 | 详情页增加"证据"折叠面板，展示 quote + 页码 + verified 标记 | 需后端 `paper_detail` 透传 evidence（当前 `analysis_json` 被置 None） |
| **GAP-24** | 结构化字段的完整展示 | `_structured_highlights`（`library_service.py:543`）硬编码 4 个字段 | **P2** | 10 个字段中 6 个无 UI（dataset/evaluation_metrics/experimental_results/research_field/research_motivation/model_architecture） | 改为遍历 `analysis.iter_fields()` 全部字段 | 无 |
| **GAP-25** | 长期记忆的管理界面 | 无 Memory 页面 | **P2** | 记忆不可见、不可删；用户无法纠正错误记忆 | 新增 `/api/v1/memory` CRUD + 前端简单列表页 | 无 |
| **GAP-26** | Agent 工具调用失败的错误说明 | `agent_chat` 失败返回 HTTP 200 + `success=false`，前端判为 `INVALID_ENVELOPE`（BUG-18） | **P2** | 用户看到"后端返回了非成功响应"而非真实原因 | 后端失败时返回 HTTP 500 + 标准错误信封；或前端 `client.ts` 识别 `error_code` 字段 | 无 |
| **GAP-27** | 任务执行过程的可解释性 | SSE 有进度行，但失败任务的 `errors` 详情未在 UI 展示 | **P2** | 用户只看到"失败"，看不到具体错误码与阶段 | `TaskDetailDrawer` 展示 `errors[]`（code + message） | 无 |
| **GAP-28** | 分析耗时的预期提示 | 前端无"单篇约 60-90s"的预期说明 | **P2** | 用户在 60s 内看不到任何反馈可能认为卡死 | 任务提交后立即显示预估耗时；SSE 首条事件快速返回 | 无 |
| **GAP-29** | 死代码清理 | 1,925 行死代码（5.2%），含两套 chunk ID 公式 | **P2** | 维护成本；旧链路若被误运行会产生重复向量 | 删除 `app/graph/{nodes,workflow,state,debug,run*}.py`、`app/rag/{registry,library_manager,init_registry,run_*,ingest,test_retrieval,qa_chain,splitter,pdf_loader}.py`、`app/memory/inspect_memoty.py` | 需先确认无外部脚本依赖（本次审计已确认 0 引用） |
| **GAP-30** | 工具列表的精简 | `list_papers` 与 `search_papers_by_metadata` 功能重复；`list_papers` 无 limit 参数 | **P2** | 浪费模型工具选择；库中论文多时全部塞入上下文 | 删除 `search_papers_by_metadata`；`list_papers` 增加 `limit`（默认 20） | 无 |
| **GAP-31** | 数据库迁移版本管理 | 业务库无迁移机制；仅 `TaskStore._migrate` 有增量 ALTER | **P2** | 未来 schema 变更无版本追踪，回滚困难 | 引入 `schema_meta` 表（`model_configs.sqlite` 已有此表可参考） | 无 |
| **GAP-32** | 断点续跑的可见性 | pipeline 任务失败后 `resumable=True`，但 UI 未明确提示"可恢复" | **P2** | 用户不知道失败任务可以 resume | `TaskDetailDrawer` 在 `resumable=true` 时显示"从断点恢复"按钮（当前有 resume 按钮但无说明） | 无 |

---

## P3：暂时不需要（仅说明暂缓原因）

| 编号 | 功能 | 暂缓原因 |
|---|---|---|
| **GAP-33** | 多 Agent 协同 | 当前单 Agent 的 6 个 High 级缺陷未修复，多 Agent 会放大并发、状态一致性与成本问题。**基础 Agent 稳定前不引入** |
| **GAP-34** | 自动研究机会发现 | 依赖高质量的多论文比较与跨论文推理，实测 Qwen3:4B 在这两项上不可靠（`limitations` 5/5 为空、页码准确率低）。**模型能力不足** |
| **GAP-35** | 高复杂度自主规划 | 8 轮工具调用上限已是最坏 3-5 分钟；无请求级超时（BUG-08）。**自主规划会显著增加失控风险与延迟** |
| **GAP-36** | 自动复现完整科研实验 | 需要代码执行沙箱、依赖管理、算力调度，远超"基础科研论文 Agent"范围；且涉及安全风险（任意代码执行）。**超出产品范围** |
| **GAP-37** | 复杂知识图谱 | 论文元数据 + 10 字段结构化 + 向量检索已覆盖当前需求；知识图谱的构建与维护成本高，收益未验证。**等基础数据质量（页码、字段一致性）提升后再评估** |
| **GAP-38** | 云端模型全链路验证 | 3 个云端适配器（OpenAI 兼容/Anthropic/Gemini）零运行验证。本次约束禁止调用云端 API。**需用户明确授权后单独验证** |
| **GAP-39** | 评测框架（`app/eval`）运行 | 存在但未运行；可能写文件。**需先修复测试隔离（GAP-18）** |

---

## 缺失统计

| 优先级 | 数量 | 占比 |
|---|---|---|
| **P0** | 5 | 13% |
| **P1** | 17 | 44% |
| **P2** | 10 | 26% |
| **P3** | 7 | 18% |
| **合计** | 39 | 100% |

**分布特征**：
- P0 全部集中在 **Agent 层**（5/5）——Agent 是当前最不可靠的模块
- P1 的 17 项中，**6 项与 Qwen3:4B 模型能力直接相关**（GAP-06/07/12/13/14/15），其余为工程可靠性
- P2 主要是**可观测性与 UI 完整性**，不影响核心功能

---

## 与代码 Bug 的关系

本清单中以下项同时属于代码 Bug（详见 `CODE_BUG_AUDIT.md`）：

| 缺失项 | 对应 Bug | 说明 |
|---|---|---|
| GAP-01 | **BUG-01** | 记忆保存无异常保护 + `steps` 丢弃 |
| GAP-02 | **BUG-08** | Agent 无请求级超时与取消 |
| GAP-03 | **BUG-06** | 模型选择静默失效 |
| GAP-04 | **BUG-05** | 绕过本地并发闸门 |
| GAP-05 | **BUG-03** | 第二个 `PaperFlowApi` 单例 |
| GAP-06 | **BUG-02** | 页码纠正未持久化（**已复现**） |
| GAP-07 | **BUG-16** | 长上下文静默截断（**已复现**） |
| GAP-08 | **BUG-04** | SSE 进度游标失效 |
| GAP-09 | **BUG-13** | `_write_vectors` 绕过 `guard_write` |
| GAP-10 | **POT-03** | 入库三步无事务（未复现） |
| GAP-11 | — | 设计限制（取消仅覆盖 2 类任务），非代码错误 |
| GAP-12 | — | 检索阈值默认值偏低，属参数标定问题，非代码错误 |
| GAP-13 | **BUG-17** | `_unsupported_numbers` 误杀/误放行 |
| GAP-14 | **BUG-23** | 跨论文重定位仍标为 `fact` |
| GAP-15 | **BUG-15** | 意图解析 run-to-run 不一致（**已复现**） |
| GAP-16 | **BUG-11** / **BUG-33** | 连接不关闭 / 检索 O(N) |
| GAP-17 | — | 会话历史无截断策略，功能未实现 |
| GAP-18 | **BUG-24** | 测试污染生产数据（**已复现**） |
| GAP-19 | **BUG-41** | `progress_max_lines` 配置未生效（**已复现**） |
| GAP-20 | **BUG-19** | 工具 ok 判定依赖中文前缀硬编码 |
| GAP-21 | **BUG-20** | 批量导入在 HTTP 线程内同步执行 |
| GAP-22 | **BUG-30** | `is_available()` 不检查模型存在性 |
| GAP-23 | **BUG-34** | 详情页不展示 evidence/quote |
| GAP-24 | **BUG-34** | `_structured_highlights` 硬编码 4 字段 |
| GAP-25 | **BUG-35** | 无 Memory 管理界面 |
| GAP-26 | **BUG-18** | 失败响应契约不一致 |
| GAP-27 | — | 任务 `errors[]` 未在 UI 展示，功能未实现 |
| GAP-28 | — | 无耗时预期提示，功能未实现 |
| GAP-29 | **BUG-38** / **BUG-14** / **BUG-40** | 死代码 / 两套 chunk ID / 文件名拼写 |
| GAP-30 | **BUG-25** / **BUG-26** | 无 `limit` / 工具重复 |
| GAP-31 | — | 无迁移版本管理，功能未实现 |
| GAP-32 | — | `resumable` 无 UI 说明，功能未实现 |

**统计**：39 项缺失中，**23 项**同时存在代码 Bug，**16 项**为纯粹的功能未实现。

### 四类问题归类（任务书第十一章要求）

| 类别 | 定义 | 数量 | 编号 |
|---|---|---|---|
| **① 功能缺失** | 产品能力尚未实现 | **11** | GAP-17、23、24、25、27、28、31、32、33~39（P3 部分） |
| **② 功能未接通** | 代码/接口存在，但调用链不完整 | **6** | GAP-05（单例未统一）、GAP-10（`health()` 未接入 API）、GAP-19（配置未传给 TaskStore）、GAP-20（工具未返回结构化状态）、GAP-21（未接入 TaskManager）、GAP-22（健康检查未覆盖模型存在性） |
| **③ 功能不可靠** | 已实现，但质量/稳定性/模型可靠性不足 | **12** | GAP-06、07、12、13、14、15、16、18、11、26、29、30 |
| **④ 代码 Bug** | 现有代码逻辑错误、异常处理错误或实际运行故障 | **41** | 见 `CODE_BUG_AUDIT.md`（BUG-01~41 + POT-01~05） |

> 说明：①与③存在交叉（如 GAP-23 既是"功能缺失"也是 BUG-34 的表现），上表按**主要成因**归类。**41 个代码 Bug 与 39 项功能缺失并非同一维度**，二者叠加后共涉及约 52 个独立问题点。
