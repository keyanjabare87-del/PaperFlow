# PaperFlow 最小化基础功能完善路线图

**审计日期**：2026-12-04
**制定依据**：`BASE_CAPABILITY_AUDIT.md`、`BASE_FEATURE_GAP_LIST.md`（39 项）、`CODE_BUG_AUDIT.md`（41 Bug + 5 潜在 + 3 待验证）
**性质**：**仅制定计划，不实施开发。** 需用户确认后才进入开发阶段。

---

## 路线图设计原则

1. **只补基础能力，不加高级功能。** 全部 5 个阶段均不含 P3 项（GAP-33~39：多 Agent、自动机会发现、知识图谱等）。
2. **先数据正确性，后可用性，再体验。** 引用真实性缺陷（页码、跨论文引用）优先于 UI 完整性。
3. **每阶段可独立验收、独立发布。** 阶段间只有"必须先修"的依赖，无循环依赖。
4. **确定性代码优先。** 凡是能用规则/程序解决的，不交给 Qwen3:4B。
5. **改动最小化。** 不重构架构、不替换框架、不升级依赖。

### 阶段总览

| 阶段 | 目标 | 涉及 Bug | 涉及 GAP | 复杂度 | 是否需 Qwen3:4B |
|---|---|---|---|---|---|
| **阶段 1** | 引用与任务状态的**数据正确性** | BUG-02、03、09 | GAP-05、06 | **低** | ❌ 否（纯程序层） |
| **阶段 2** | Agent 层从"不可靠"到"可用" | BUG-01、05、06、07、08、19、20 | GAP-01、02、03、04、20、21 | **中** | ❌ 否（纯程序层） |
| **阶段 3** | 用户可见的**可观测性与错误契约** | BUG-04、10、18、41 | GAP-08、19、26、27 | **低** | ❌ 否（纯程序层） |
| **阶段 4** | 检索与模型输入的**可靠性边界** | BUG-13、14、15、16、17、23 | GAP-07、09、12、13、14、15 | **中** | ⚠️ 部分（阈值标定） |
| **阶段 5** | 工程卫生与**技术债清理** | BUG-11、12、24、25、26、28~40 | GAP-16、18、29、30、31 | **中** | ❌ 否（纯程序层） |

**关键结论**：**5 个阶段中 4 个完全不需要 Qwen3:4B 参与**，全部由确定性代码完成。这与能力矩阵结论一致——当前瓶颈在工程层，不在模型层。

---

## 阶段 1：引用与任务状态的数据正确性

### 1.1 修复目标

消除"引文文本真实但页码错误"与"后台任务被误标失败"两类**数据正确性**缺陷。

### 1.2 必要性

这是**唯一影响科研可信度**的缺陷类。`verified=True` + 错误页码的组合，会让用户基于错误信息做判断——比"未核验"更危险。任务状态误杀则导致用户重复提交，产生重复下载与重复入库。

### 1.3 具体涉及模块

| 文件 | 改动内容 | 改动量 |
|---|---|---|
| `app/analysis/analysis_service.py` | `verify_evidence` 在 `locate()` 拿到 `matched_page` 后回写 `analysis_field.pages` 与 `evidence.page`；保留 `model_cited_pages` 审计字段 | ~40 行 |
| `app/analysis/store.py` | `save_analysis` 前确保页码已回写；`analysis_json` 增存 `evidence_passed` 统计 | ~15 行 |
| `app/analysis/analysis_service.py` | `_outcome_from_analysis` 补 `evidence_passed` 计算（BUG-09） | ~10 行 |
| `app/tools/paper_tools.py` | `_api_service()` 改用 `app.api.dependencies.get_state()`，删除 `_API_SERVICE` 全局（BUG-03） | ~10 行 |

### 1.4 依赖关系

- **无前置依赖**，可立即开始。
- **需先确认**：`Evidence.page` 在生产库中全为 `None`（`ev_pages=[None]`），回写路径需先确认 `Evidence` 模型的 `page` 字段是否被 `PaperAnalysis.model_dump()` 序列化。这是阶段 1 的**唯一技术风险点**，建议先写一个 5 行脚本验证。
- 阶段 2 的 BUG-01 修复不依赖本阶段。

### 1.5 验收标准

| # | 验收项 | 判定方式 |
|---|---|---|
| 1 | `analysis_json.pages` 与 `EvidenceCheck.matched_page` 完全一致 | 对比内存对象与落库 JSON |
| 2 | `evidence.page` 非 `None` 且等于命中页；`model_cited_pages` 保留模型原始标注 | 查生产库 `analysis_json` |
| 3 | `reverify` 幂等：二次核验不覆盖 `model_cited_pages` | 连续两次 `reverify` |
| 4 | 深度阅读输出的引用页码与 PDF 实际页码一致 | 人工抽查 3 篇 × 5 条引用 |
| 5 | 缓存命中（`force=False`）时 `evidence_passed` ≠ 0 | 对已分析论文再次调用 `POST /papers/{id}/analyze` |
| 6 | FastAPI 启动后 Agent 触发 `search_papers_online`：进程内仅 1 个 `PaperFlowApi` 实例 | 打印实例 id / `id()` 检查 |
| 7 | 后台 pipeline 任务在 Agent 对话期间状态不变 | 启动 pipeline → Agent 对话 → 查 `api_tasks.status` |
| 8 | Agent 创建的任务可通过 `/tasks/{id}/cancel` 取消 | 端到端测试 |

> **⚠️ 验收标准修正（2026-12-04）**：本阶段原验收标准第 1 条为"Attention 论文重新分析后 `methodology.pages` ∈ [3,5]、`experimental_results.pages` ∈ [7,9]"。
> **该预期是错误的**——实测这两个字段的引文确实位于第 1 页（摘要/引言），模型标注是对的。
> 已替换为上表的 1-3 条（以"与 `matched_page` 一致"为准，而非预设具体页码）。
> **教训**：验收标准不应预设具体数值，应以"与核验结果一致"为准。

### 1.6 预估复杂度

**低**。改动集中在 4 个文件、约 75 行，不改变数据结构、不引入新依赖。风险点是 `Evidence.page` 的序列化路径（见 1.4），若发现 `model_dump()` 不含该字段，需要调整 `store.save_analysis` 的序列化逻辑（+10 行）。

### 1.7 是否需要 Qwen3:4B 参与

**❌ 不需要。** 全部为确定性数据回写与单例统一。页码的真实值由 `verify_evidence` 的 `locate()` 用字符串匹配算出（NFKC 归一化 + 跨页拼接），**不依赖模型重新标注**——这是本阶段成本低的关键原因。

### 1.8 哪些工作应由确定性代码完成

**全部**。具体：
- 页码纠正 → `locate()` 的字符串匹配（已有实现，仅需回写）
- `evidence_passed` 统计 → 对 `analysis.iter_fields()` 的 `verified` 计数
- 单例统一 → 模块导入路径调整

---

## 阶段 2：Agent 层从"不可靠"到"可用"

### 2.1 修复目标

把 Agent 从"6 个 High 级缺陷的最不稳定模块"提升到"失败可诊断、并发可控、模型选择可预期"。

### 2.2 必要性

Agent 层占 High 级 Bug 的 **67%（6/9）**，P0 级功能缺失的 **100%（5/5）**。当前 Agent 对话失败时用户看到"后端返回了非成功响应"，且已执行的副作用（下载、改元数据）完全不可见——这不具备"基础可用"条件。

### 2.3 具体涉及模块

| 文件 | 改动内容 | 对应 |
|---|---|---|
| `app/graph/agent_nodes.py` | `memory_save_node` 包 `try/except`，失败仅 `logger.warning` | BUG-01 |
| `app/api/services/agent_service.py` | `try` 外初始化 `steps`，异常时保留已收集轨迹 | BUG-01 |
| `app/memory/manager.py` | `llm.invoke` 加异常捕获 | BUG-01 |
| `app/llm/concurrency.py`（**新建**） | 从 `client.py` 提取 `_local_slot` / `_LOCAL_SEMAPHORE` | BUG-05 |
| `app/llm/legacy.py` | 为 `ChatOllama` 加 callback 包装，在 `on_llm_start`/`on_llm_end` 获取/释放槽位 | BUG-05 |
| `app/graph/agent_nodes.py` | `REQUESTED_MODEL_CONFIG_ID` 改为 `contextvars.ContextVar` | BUG-07 |
| `app/api/routers/agent.py` | 校验 `model_config_id` 的 provider，非 ollama 返回 422 | BUG-06 |
| `app/graph/agent_nodes.py` | `_resolve_client` 的 `except` 改 `logger.error` + 上抛（消除静默回退） | BUG-06 |
| `app/api/services/agent_service.py` | `graph.invoke` 外加 `ThreadPoolExecutor` + `future.result(timeout=)` | BUG-08 |
| `app/llm/legacy.py` | `ChatOllama` 显式 `client_kwargs={"timeout": 120}` | BUG-08 |
| `app/api/services/agent_service.py` | 工具 ok 判定改为白名单（默认 False） | BUG-19 |
| `app/tools/paper_tools.py` | `import_local_folder_confirmed` 改为 `api.submit_import` 返回 task_id | BUG-20 |

### 2.4 依赖关系

| 依赖项 | 说明 |
|---|---|
| **阶段 1 的 BUG-03 修复** | ⚠️ **必须先完成**。BUG-20 改为 `api.submit_import` 时，若 `_api_service()` 仍是第二个实例，Agent 创建的任务依然无法取消、且会被误杀 |
| BUG-06 的方案选择 | 方案 A（Agent 改用 `ModelRouter` + `bind_tools` 适配）**依赖**为 `BaseProvider` 补 LangChain 适配层——当前 `OllamaProvider.capabilities.tool_calling=False`。**本路线图采用方案 B（422 明确报错）**，避免引入未验证的 tool calling 能力 |
| BUG-05 的 callback 包装 | 需确认 `langchain_ollama` 版本的 callback 钩子行为；若 callback 不生效，退回自定义 `ChatOllama` 子类重写 `_generate`/`_stream` |

### 2.5 验收标准

| # | 验收项 | 判定方式 |
|---|---|---|
| 1 | 断开 Ollama 后发起 Agent 对话：工具调用正常返回，`steps` 完整，`success=True`，日志有 memory 失败告警 | 停止 Ollama → 对话 → 检查响应与日志 |
| 2 | 同时发起 Agent 对话 + pipeline 分析任务：`ollama ps` 只有 1 个推理在跑，无 OOM | 观察显存与 `ollama ps` |
| 3 | 选择云端模型发起 Agent 对话：返回 422 "Agent 暂不支持云端模型"，**不出现静默回退** | 端到端 |
| 4 | 并发 2 个 Agent 请求（不同 `model_config_id`）：各自响应模型与请求一致 | 压测脚本 |
| 5 | Agent 对话超 300s 自动返回 504 并释放 LLM 槽位 | 构造长生成 |
| 6 | 10 个并发 Agent 请求不阻塞 `/api/v1/health` | 压测 |
| 7 | 17 个工具的成功/失败判定准确率 100%；`rag_paper_qa` 的正常拒答标为 `ok=true` | 逐工具用例 |
| 8 | Agent 导入 10 篇论文：`agent_chat` 在 30s 内返回 task_id，任务在 TaskCenter 可见、可取消、有 SSE 进度 | 端到端 |

### 2.6 预估复杂度

**中**。涉及 6 个文件 + 1 个新文件，约 200 行。其中 BUG-05（并发闸门）是**技术风险最高**的一项——LangChain callback 的获取/释放时机必须与 `OllamaClient._local_slot` 严格互斥，否则会出现"死锁"或"槽位泄漏"。建议单独实现 + 单独测试后再合并。

### 2.7 是否需要 Qwen3:4B 参与

**❌ 不需要。** 全部为异常处理、并发控制、超时、单例与契约修复。**唯一涉及模型的是 BUG-06 的方案选择**——但路线图选择"明确报错"而非"接通云端"，因此也不需要运行模型。

### 2.8 哪些工作应由确定性代码完成

**全部**。特别强调：
- 异常隔离 → `try/except` + `logger`
- 并发保护 → 信号量（**不得**依赖 Prompt 让模型"一次只做一件事"）
- 超时 → `future.result(timeout)`
- 工具状态 → 结构化返回（**不得**依赖模型判断工具是否成功）
- 模型选择 → 路由层显式校验（**不得**静默回退）

---

## 阶段 3：可观测性与错误契约

### 3.1 修复目标

让用户"看得见发生了什么、失败时知道为什么"。

### 3.2 必要性

当前存在 3 类"用户被误导"的问题：① 长任务进度在 200 行后静止，用户误以为卡死；② Agent 失败显示"后端返回了非成功响应"，丢失真实原因；③ QA 解析失败被报为"无法连接 Ollama"，用户去查错方向。这三项不改变功能正确性，但直接决定用户是否信任并持续使用。

### 3.3 具体涉及模块

| 文件 | 改动内容 | 对应 |
|---|---|---|
| `app/api/task_store.py` | `progress` 改为 `[{seq, line}]` 单调递增序号结构；截断保留最新 200 条 | BUG-04 |
| `app/api/routers/tasks.py` | SSE 游标从 `last_progress_len` 改为 `last_seq` | BUG-04 |
| `app/api/config.py` + `task_manager.py` | `TaskContext` 持有 `progress_limit`，`emit` 时传入（让 `progress_max_lines` 生效） | BUG-41 |
| `app/api/routers/agent.py` | 失败时抛 `ApiError(AGENT_FAILED, message)`，走全局 handler → HTTP 500 | BUG-18 |
| `frontend/src/api/client.ts` | 识别 `payload.success === false && payload.error_code`，构造带 code/message 的 `ApiError` | BUG-18 |
| `app/api/services/api_service.py` | 区分模型层异常与 JSON 解析失败；后者用 `MODEL_INFERENCE_FAILED` + 附 `evidence` | BUG-10 |
| `frontend/src/components/TaskDetailDrawer.tsx` | 展示 `errors[]`（code + message） | GAP-27 |

### 3.4 依赖关系

- **无强前置依赖**，可与阶段 1/2 并行。
- BUG-04 的"方案 A（seq 序号）"会改变 `progress` 的数据结构，需同步修改前端 `useTaskEvents.ts` 的 `parseFrame` 与 `TaskDetailDrawer` 的渲染逻辑——**这是本阶段唯一的跨端改动**。若想避免改前端，可选方案 C（提高 `progress_limit` 到 2000 + 让配置生效），但这只是缓解不是根治。
- BUG-18 的前端改动依赖后端先返回标准错误信封。

### 3.5 验收标准

| # | 验收项 | 判定方式 |
|---|---|---|
| 1 | 运行 `limit=100` 的 pipeline 任务，前端 SSE 收到全部 ~700 条进度行，无丢失 | 端到端计数 |
| 2 | `/tasks/{id}` 的 `progress` 与 SSE 推送内容一致 | 对比 |
| 3 | 设置 `PAPERFLOW_API_PROGRESS_MAX_LINES=50` 后 `progress` 数组长度按配置变化 | 环境变量测试 |
| 4 | Agent 对话失败时，前端显示后端返回的真实 message 与 error_code | 制造失败 |
| 5 | 制造模型输出非 JSON：返回 502 `MODEL_INFERENCE_FAILED`，message 含"输出格式"，**不含"无法连接 Ollama"** | mock 客户端 |
| 6 | 失败任务的 `errors[]`（code + message）在任务详情页可见 | 端到端 |

### 3.6 预估复杂度

**低**。约 120 行。BUG-04 的 seq 方案涉及前后端各一处改动，是本阶段主要工作量；其余为局部修改。

### 3.7 是否需要 Qwen3:4B 参与

**❌ 不需要。** BUG-10 的验收需要"制造模型输出非 JSON"，可用 mock 客户端注入非法 JSON 完成，不需要真实模型运行。

### 3.8 哪些工作应由确定性代码完成

**全部**。进度序号、错误码映射、错误信封结构均为确定性逻辑。**特别强调**：错误语义的准确性必须由错误码体系保证（`ApiError` 30 个错误码），**不得**依赖解析错误文本或让模型生成错误说明。

---

## 阶段 4：检索与模型输入的可靠性边界

### 4.1 修复目标

为模型层建立**确定性的边界约束**：输入不超长、向量空间不混用、检索不返回弱相关证据、引用不跨论文错配。

### 4.2 必要性

当前模型层缺少"护栏"：输入超 8192 token 静默截断（实测 64k 字符时 `prompt_eval=8194`，输出偏离 schema）、切换 embedding 模型无守卫、检索 `min_score=0.0` 导致任何查询都返回 k 条证据。这些问题的共同特征是**静默失效**——用户看到"模型答错了"，实际是输入被截断或证据不相关。

### 4.3 具体涉及模块

| 文件 | 改动内容 | 对应 |
|---|---|---|
| `app/llm/client.py` | 显式设置 `num_ctx`（默认 8192）；`build_payload` 增加 `options.num_ctx` | BUG-16 |
| `app/llm/client.py` | `generate_detail` 入口按 `len(prompt)/3.4` 估算 token，超限抛 `LLMError(BAD_REQUEST)` | BUG-16 |
| `app/analysis/paper_analyzer.py` | `default_context_chars()` 增加上限校验（≤ 28000） | BUG-16 |
| `app/llm/client.py:117-120` | 修正错误注释（"上下文足够" → 实测 8192） | BUG-16 |
| `app/services/paper_ingestion_service.py` | `_write_vectors` 改为委托 `ChromaVectorIndex.add_chunks`（带 `guard_write`） | BUG-13 |
| `app/assist/qa.py` | `min_score` 默认 0.0 → 0.3（**需标定**） | GAP-12 |
| `app/assist/citation.py` | `_NUMBER` 排除章节号/页码模式；数值校验加上下文一致性 | BUG-17 |
| `app/assist/citation.py` | `_relocate` 限制为同论文；跨论文降级为 `LABEL_INFERENCE` | BUG-23 |
| `app/workflow/intent.py` | 年份区间"规则优先"合并（规则能解析时忽略模型值） | BUG-15 |
| `app/rag/vector_store.py` | 删除旧 `make_chunk_id`（与阶段 5 的死代码清理合并） | BUG-14 |

### 4.4 依赖关系

| 依赖项 | 说明 |
|---|---|
| **BUG-14 依赖阶段 5** | 删除旧 chunk ID 公式属于死代码清理。若阶段 5 未做，阶段 4 只能"标记"不能"删除"，否则可能影响用户曾用旧 CLI 入库的向量 |
| **GAP-12 阈值标定需要 Qwen3:4B** | `min_score=0.3` 需用真实问题集标定。**若不标定直接改默认值，可能导致正常问题被过度拒答**（实测当前拒答机制正确，但阈值上调会改变行为） |
| **BUG-13 依赖 chunk ID 统一** | `_write_vectors` 改用 `add_chunks` 时必须使用新公式（`paper_id+page+chunk_index+text`），否则现有向量会被视为新块写入，产生重复 |
| BUG-16 的 `num_ctx` 调大需评估显存 | 实测 qwen3:4b@16k 占用约 5.4GB（6GB 显存）。**若把 `num_ctx` 提到 16384，须先实测显存占用**，否则可能 OOM |

### 4.5 验收标准

| # | 验收项 | 判定方式 |
|---|---|---|
| 1 | 64k 字符输入：返回明确错误"输入超上下文上限（估算 X token > 8192）"，**不静默截断** | 端到端 |
| 2 | `client.py` 注释与实际行为一致 | 代码审阅 |
| 3 | 修改 `PAPERFLOW_EMBED_MODEL` 后导入论文：返回 `EMBEDDING_MISMATCH`（409），不写入任何向量 | 端到端 |
| 4 | claim "第 3 节提出了…" 不因缺 "3" 被拒；claim "50 层" vs quote "ResNet-50" 被判为不匹配 | 单元测试 |
| 5 | 构造跨论文套话场景：输出为 `inference` 或被拒，**不出现 `verified=true` 的跨论文 fact** | 单元测试 |
| 6 | 同一 query 连续 5 次 `parse_intent`：`year_from`/`year_to`/`focus_terms` 完全一致 | 重复调用 |
| 7 | 弱相关查询（与库中论文无关）返回"证据不足"而非强行作答 | 5 个无关问题 |

### 4.6 预估复杂度

**中**。约 150 行。**风险集中在两处**：① `num_ctx` 提高后的显存评估（可能需要实测而非静态推算）；② `min_score` 阈值标定需要构造问题集并运行模型。

### 4.7 是否需要 Qwen3:4B 参与

**⚠️ 部分需要**，且是 5 个阶段中唯一需要的：

| 工作 | 是否需模型 | 说明 |
|---|---|---|
| `num_ctx` 设置与输入长度检查 | ❌ | 纯程序层（token 估算用 `len/3.4`） |
| `guard_write` 接入 | ❌ | 纯程序层 |
| 数值校验规则修正 | ❌ | 纯正则逻辑 |
| 跨论文重定位限制 | ❌ | 纯程序层 |
| 意图解析规则优先 | ❌ | 纯规则逻辑 |
| **`min_score` 阈值标定** | ✅ **需要** | 需用真实问题集 + 真实检索结果标定。**建议用 10-15 个问题（5 个强相关 + 5 个弱相关 + 5 个无关）跑一遍，记录分数分布后定阈值** |
| **`num_ctx` 显存评估** | ✅ **需要** | 需实际加载模型测显存 |

**其余 4 个阶段完全不需要模型参与**。

### 4.8 哪些工作应由确定性代码完成

除上述 2 项标定外，**全部**。特别强调：
- 输入长度控制 → **程序层估算 + 报错**，不得依赖模型"自己注意到内容被截断"
- embedding 一致性 → `guard_write`，不得依赖 Prompt 提示
- 引用跨论文错配 → `label` 降级，不得依赖 Prompt 让模型"不要跨论文引用"（实测 Qwen3:4B 在这类约束上不可靠）
- 意图年份 → 规则优先，不得依赖 `temperature=0` 保证可复现（实测无效）

---

## 阶段 5：工程卫生与技术债清理

### 5.1 修复目标

消除长期运行风险与维护成本：测试不污染生产数据、连接不泄漏、只读操作不写库、删除 1,925 行死代码。

### 5.2 必要性

- **BUG-24（测试污染）**：本次审计实测 `events.jsonl` +1,906 字节、`usage.jsonl` +2,402 字节；`test_models_api.py` 会 DDL 写生产库 + `recover_interrupted` 把运行中任务标为 failed。**这意味着任何 CI 配置都会污染生产数据**，是当前最严重的工程风险。
- **BUG-11（连接泄漏）**：Windows 下长期运行可能耗尽句柄。项目其他 store 已修复，memory 未同步——属于遗漏。
- **BUG-12（构造即 DDL）**：只读操作产生写事务，加剧锁竞争。
- **BUG-38（死代码）**：1,925 行（5.2%），含两套 chunk ID 公式（BUG-14 根因）。

### 5.3 具体涉及模块

| 文件 | 改动内容 | 对应 |
|---|---|---|
| `tests/conftest.py`（**新建**） | session 级 `autouse` fixture + `monkeypatch`，把 `PAPERFLOW_API_TASK_DB`、`PAPERFLOW_MODEL_DB`、`DB_PATH`、日志路径、`usage.jsonl` 路径指向 `tmp_path_factory` | BUG-24 |
| `app/memory/store.py` | `get_connection` 改 `@contextmanager` + `finally: conn.close()`（5 处调用点无需改） | BUG-11 |
| `data/database/paper_registry.py` | `__init__` 不调用 `initialize()`；改为惰性或 `auto_init=False` 参数 | BUG-12 |
| `app/workflow/services.py` | `build_services` 接收已初始化的 services（复用单例） | POT-02 |
| `app/rag/*`（9 个文件）、`app/graph/*`（旧 5 个）、`app/memory/inspect_memoty.py` | **删除 19 个死代码文件** | BUG-38、14、40 |
| `app/tools/paper_tools.py` | `list_papers` 增 `limit=20`；删除 `search_papers_by_metadata` | BUG-25、26 |
| `app/api/main.py` | `/usage/summary`、`/llm/preflight` 加 `Depends(require_api_key)` | BUG-31 |
| `app/download/downloader.py` | `check_url_allowed` 增加内网地址黑名单 | BUG-36 |
| `app/library/folder_import.py` | 增加 `PAPERFLOW_IMPORT_ROOTS` 白名单（默认空=不限制） | BUG-37 |
| `frontend/src/hooks/useTaskEvents.ts` | `JSON.parse` 包 try/catch | BUG-39 |
| `app/rag/retriever.py` | `page` 为 None 时输出"页码：未知" | BUG-32 |
| `app/api/task_manager.py` | `cancel` pending 成功分支显式清理 `_futures` / `_cancel_events` | BUG-28 |
| `app/api/task_store.py` | `append_progress` 读-改-写放入同一事务 | BUG-29 |
| `app/llm/client.py` | `is_available(model)` 增加模型存在性检查 | BUG-30 |
| `app/llm/client.py` | repeat-retry 的 except 中也调 `_record_usage_error` | BUG-27 |
| `app/llm/usage.py` | `record` 加 `threading.Lock` | POT-04 |
| `app/assist/retrieval.py` | `merge_evidence` 创建 `Evidence` 副本而非就地修改 | POT-05 |
| `app/memory/manager.py` | 检索加 `LIMIT`；prompt 中记忆限制 top-5 | BUG-33 |
| — | 引入 `schema_meta` 表做迁移版本管理 | GAP-31 |

### 5.4 依赖关系

| 依赖项 | 说明 |
|---|---|
| **BUG-12 与 POT-02 需同批处理** | 两者都涉及"何时执行 DDL"。若只改 BUG-12（惰性初始化）而不改 POT-02（`build_services` 每次 DDL），pipeline 任务仍会写库 |
| **死代码删除依赖阶段 4 的 BUG-14** | 删除旧 `make_chunk_id` 前需确认用户未用旧 CLI 入库。**建议删除前先跑 `LibraryService.health()` 确认 `duplicate_chunks` 为空**（该操作只读 Chroma，不写数据） |
| **BUG-24 应优先于其他项** | 在测试隔离修好前，任何后续改动都无法安全地用测试验证 |
| 安全项（BUG-31/36/37）需用户确认 | 是否引入内网黑名单与路径白名单会影响现有使用方式（`PAPERFLOW_IMPORT_ROOTS` 默认空可保持兼容） |

### 5.5 验收标准

| # | 验收项 | 判定方式 |
|---|---|---|
| 1 | 执行完整 `pytest tests/`（含 `test_models_api.py`）后，**8 个生产数据文件哈希全部不变** | 前后哈希比对 |
| 2 | 循环调用 `retrieve_memories` 1000 次后，`agent_memory.sqlite` 可被 `unlink()`（Windows 不抛 `PermissionError`） | 脚本测试 |
| 3 | 只读操作（`list_papers`/`get_paper`/`stats`）不改变 `paper_registry_v2.sqlite` 的 mtime | mtime 检查 |
| 4 | `test_services.py::test_defaults_unchanged` 可安全执行（不再被排除） | 执行测试 |
| 5 | `app/` 行数减少 1,925；`pytest` 全绿 | 行数统计 + 测试 |
| 6 | `LibraryService.health()` 的 `duplicate_chunks` 为空 | 只读体检 |
| 7 | 配置 API Key 后无 Key 访问 `/usage/summary` 返回 401 | 端到端 |
| 8 | 下载内网 URL（`http://127.0.0.1:11434/api/tags`）返回明确错误 | 端到端 |
| 9 | 工具数从 17 降到 16；100 篇论文时 `list_papers` 返回 20 篇 + 总数提示 | 端到端 |
| 10 | 100 条记忆时 `retrieve_memories` < 200ms | 性能测试 |

### 5.6 预估复杂度

**中**。**改动行数最多（约 300 行 + 删除 1,925 行）**，但每项独立、风险低。主要工作量在 `tests/conftest.py` 的路径隔离（需梳理 8 个数据文件的配置入口）与死代码删除前的引用确认。

### 5.7 是否需要 Qwen3:4B 参与

**❌ 不需要。** 全部为工程层改动。`health()` 体检会读 Chroma（只读），不触发推理。

### 5.8 哪些工作应由确定性代码完成

**全部**。

---

## 阶段间依赖图

```
阶段 1（数据正确性）
   │  BUG-03 是 BUG-20 的前置
   ▼
阶段 2（Agent 可用性）◄──── 依赖阶段 1 的单例统一
   │
   │  无强依赖
   ▼
阶段 3（可观测性）  ← 可与阶段 1/2 并行
   │
   ▼
阶段 4（模型边界）──── BUG-14 依赖阶段 5 的死代码清理
   │                      │
   ▼                      ▼
阶段 5（工程卫生）◄────────┘
   （BUG-24 建议最先做，否则后续改动无法安全验证）
```

**建议执行顺序**：阶段 1 → 阶段 2 → 阶段 3 → 阶段 4 → 阶段 5。
**可并行**：阶段 3 与阶段 1/2 并行；阶段 5 的 BUG-24（测试隔离）建议**提前到阶段 1 之前**单独完成。

---

## 明确排除的功能（本路线图不涉及）

| 排除项 | 排除理由 |
|---|---|
| 多 Agent 协同 | GAP-33：单 Agent 的 6 个 High 级缺陷未修复前，多 Agent 会放大并发与状态一致性问题 |
| 自动研究机会发现 | GAP-34：实测 Qwen3:4B 在多论文比较与跨论文推理上不可靠 |
| 高复杂度自主规划 | GAP-35：无请求级超时（BUG-08）前，自主规划显著增加失控风险 |
| 自动复现科研实验 | GAP-36：需代码执行沙箱，超出"基础科研论文 Agent"范围且有安全风险 |
| 复杂知识图谱 | GAP-37：收益未验证，需等基础数据质量（页码、字段一致性）提升 |
| 云端模型全链路验证 | GAP-38：3 个适配器零运行验证，需用户明确授权后单独进行 |
| 评测框架运行 | GAP-39：需先修复测试隔离（BUG-24） |
| Agent 接入云端模型 | BUG-06 方案 A 需为 `BaseProvider` 补 `bind_tools` 适配，且当前 `tool_calling=False`。**本路线图采用方案 B（422 明确报错）**，云端接通留待单独评估 |

---

## 路线图局限

1. **未做工作量工时估算**。复杂度按"改动文件数/行数/技术风险"评定，不含人天预估——因为缺乏团队规模、测试覆盖率要求与发布节奏信息。
2. **阶段 4 的 `min_score` 阈值与 `num_ctx` 显存需实测标定**，标定结果可能改变阶段 4 的复杂度评估。
3. **BUG-02 的修复方案未验证**（`Evidence.page` 在生产库中全为 `None`），阶段 1 的实际复杂度可能上浮。
4. **未评估前端改动（阶段 3/5）的 UI 回归成本**。
5. **POT-01~05 未复现**，若复现后确认存在，阶段 5 需增加对应项。
6. **TBD-01~03 未验证**，其中 TBD-01（pipeline resume 一致性）若存在问题，可能需要新增阶段。
