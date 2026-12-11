# PaperFlow Bug 修复优先级建议

**审计日期**：2026-12-04
**制定依据**：`CODE_BUG_AUDIT.md`（41 Bug）、`BUG_REPRODUCTION.md`（复现状态）、`BASE_FEATURE_GAP_LIST.md`（39 项）、`MINIMAL_ROADMAP.md`（5 阶段）
**性质**：**仅制定修复优先级建议，不实施任何修复。** 需用户确认后才进入开发阶段。

---

## 一、排序方法

### 1.1 排序依据

采用**四因素加权**的相对排序，非绝对评分：

| 因素 | 权重 | 说明 |
|---|---|---|
| **数据正确性影响** | 最高 | 是否导致错误引用、错误数据、用户基于错误信息做判断 |
| **阻塞性** | 高 | 是否阻塞其他 Bug 的修复或验证 |
| **触发概率** | 中 | 在正常使用路径下是否容易触发（当前库 3 篇论文 vs 100 篇） |
| **修复成本** | 中 | 改动文件数/行数/技术风险（成本低者优先） |

### 1.2 分层逻辑

| 层级 | 判定标准 | 处理原则 |
|---|---|---|
| **T1 立即修** | 影响数据正确性 或 阻塞其他修复 | 优先投入，不惜成本 |
| **T2 高优先** | 核心功能不可用（Agent 层 High 级） | T1 完成后立即处理 |
| **T3 中优先** | 用户可见的可观测性/契约问题 | 影响信任度，可与 T2 并行 |
| **T4 常规** | 长期可靠性、数据一致性 | 按阶段推进 |
| **T5 低优先** | 局部体验、边界条件 | 批量处理 |
| **T6 待定** | 潜在/待验证，需先复现 | 先复现再排期 |

### 1.3 排序与路线图的对应

| 层级 | 对应 `MINIMAL_ROADMAP.md` 阶段 |
|---|---|
| T1 | 阶段 1（数据正确性）+ 阶段 5 的 BUG-24（测试隔离，建议提前） |
| T2 | 阶段 2（Agent 可用性） |
| T3 | 阶段 3（可观测性） |
| T4 | 阶段 4（模型边界）+ 阶段 5（工程卫生） |
| T5 | 阶段 5 批量处理 |
| T6 | 阶段 5 的 POT 项 + 单独评估 |

---

## 二、T1 立即修（5 项）

| 排序 | Bug ID | 严重程度 | 影响模块 | 修复必要性 | 依赖 | 建议 |
|---|---|---|---|---|---|---|
| **1** | **BUG-03** | High | Agent / 架构<br>`app/tools/paper_tools.py:571-583`<br>`app/api/dependencies.py`<br>`app/api/task_manager.py:343-348` | **最高。** ① 把运行中任务误标 `failed`（前端显示失败但后台仍在跑 → 用户重复提交 → 重复下载/重复入库）；② Agent 创建的任务无法取消；③ `task_workers=2` 并发上限失效（实际可达 4）；④ **阻塞 BUG-20 的修复**（`submit_import` 需单例统一） | 无 | `_api_service()` 改为 `from app.api.dependencies import get_state; return get_state()`；删除 `_API_SERVICE` 全局变量。若工具需在无 FastAPI 上下文运行（CLI），保留 fallback 但加显式参数。<br>**改动约 10 行，风险极低** |
| **2** | **BUG-02** | High | 分析 / 数据一致性<br>`app/analysis/analysis_service.py:263-282`<br>`app/analysis/store.py:206`<br>`app/assist/citation.py:389` | **最高（唯一影响科研可信度）。** `verified=True` + 错误页码的组合比"未核验"更危险——用户会基于错误页码做判断。错误页码传播到详情页、深度阅读、多论文比较。<br>**已复现**（三重确认）：生产库 3 篇论文 9-10 个字段几乎全部 `pages=[1]`，实际在 p3-p8 | **需先确认**：`Evidence.page` 在生产库中全为 `None`，需确认 `PaperAnalysis.model_dump()` 是否序列化该字段（**唯一技术风险点**） | `verify_evidence` 在 `locate()` 返回 `matched_page` 后**同步回写** `analysis_field.pages` 与 `evidence.page`；保留 `model_cited_pages` 作审计字段。<br>**建议先写 5 行脚本验证序列化路径**，再动手 |
| **3** | **BUG-24** | Medium | 测试 / 数据安全<br>`tests/test_models_api.py:30-31`<br>`tests/test_observability.py:140`<br>`tests/test_services.py:69`<br>`tests/test_llm_client.py:47,130,152` | **最高（阻塞性）。** ① 任何 CI 配置都会污染生产数据；② `test_models_api.py` 会把运行中任务标为 failed；③ **在测试隔离修好前，任何后续改动都无法安全验证**。<br>**已复现**：`events.jsonl` +1,906 字节、`usage.jsonl` +2,402 字节（纯追加，未损坏） | 无 | 新增 `tests/conftest.py`：session 级 `autouse` fixture + `monkeypatch`，把 `PAPERFLOW_API_TASK_DB`、`PAPERFLOW_MODEL_DB`、`data.database.paper_registry.DB_PATH`、日志路径、`usage.jsonl` 路径全部指向 `tmp_path_factory`；或提供 `PAPERFLOW_TEST_MODE=1` 让各模块切换路径。<br>**建议提前到阶段 1 之前单独完成** |
| **4** | **BUG-01** | High | Agent / 异常处理<br>`app/graph/agent_nodes.py:145-156`<br>`app/memory/manager.py:165`<br>`app/api/services/agent_service.py:91-97` | **高。** 记忆服务不可用时整轮对话返回失败，**已执行的工具轨迹全部丢失**——用户既看不到成功结果，也不知道哪些副作用已发生（可能已下载论文、已改元数据、已重建索引），可能重复提交 | 无（不依赖 BUG-03） | ① `memory_save_node` 包 `try/except Exception`，失败仅 `logger.warning`，返回 `{}`；② `agent_service.chat` 在 `try` 外初始化 `steps` 并在 `finally` 填充；③ `extract_and_update_memories` 内 `llm.invoke` 加异常捕获。<br>**改动约 25 行** |
| **5** | **BUG-05** | High | 稳定性 / 资源管理<br>`app/graph/agent_nodes.py:24`<br>`app/memory/manager.py:25`<br>`app/llm/client.py:46-65`<br>`app/llm/legacy.py:46-59` | **高。** Agent/Memory 用 `ChatOllama`（httpx 直连）绕过 `_LOCAL_SEMAPHORE`。6GB 显存下并发推理 → OOM 或 CPU offload（速度下降 10-100 倍）。项目注释已明确"**没有并发推理余量**" | 无 | 将 `_local_slot` 提取到 `app/llm/concurrency.py`，在 `legacy.build_legacy_chat_model` 返回的模型外包装：<br>方案 A：LangChain `BaseCallbackHandler` 的 `on_llm_start`/`on_llm_end` 获取/释放槽位；<br>方案 B：自定义 `ChatOllama` 子类重写 `_generate`/`_stream`。<br>**本项是阶段 2 技术风险最高的一项，建议单独实现 + 单独测试** |

---

## 三、T2 高优先（5 项）

| 排序 | Bug ID | 严重程度 | 影响模块 | 修复必要性 | 依赖 | 建议 |
|---|---|---|---|---|---|---|
| **6** | **BUG-06** | High | Agent / 模型路由<br>`app/graph/agent_nodes.py:42-62`<br>`app/llm/legacy.py:34-59` | **高。** ① 用户选云端模型 → Ollama 404 → 对话失败（英文堆栈）；② `_resolve_client` 的 `except` 用 `print` **静默回退** qwen3:4b → **UI 显示云端模型，实际用本地模型**（隐私预期相反） | 无 | **推荐方案 B（最小）**：`routers/agent.py` 校验 `model_config_id` 的 provider，非 ollama 返回 422 明确错误；`_resolve_client` 的 `except` 改 `logger.error` + 上抛。<br>**不推荐方案 A**（Agent 改用 `ModelRouter` + `bind_tools` 适配）——当前 `OllamaProvider.capabilities.tool_calling=False`，会引入未验证能力 |
| **7** | **BUG-07** | High | Agent / 并发<br>`app/graph/agent_nodes.py:29-39` | **高。** 注释明确写"用 ContextVar 而不是全局变量，避免并发会话互相串模型"，但实现用 `global`。并发下互相覆盖；`finally` 的还原操作会把全局变量改成错误值，**影响后续所有请求** | 无 | 改为 `contextvars.ContextVar`：<br>`REQUESTED_MODEL_CONFIG_ID = ContextVar("requested_model", default=None)`<br>`set_requested_model(cid)` 返回 token<br>`_resolve_client()` 用 `.get()`<br>`agent_service.chat` 的 finally 改为 `.reset(token)`。<br>**置信度 100%（注释与代码不符是客观事实），改动约 10 行** |
| **8** | **BUG-08** | High | Agent / 资源管理<br>`app/api/services/agent_service.py:83-90`<br>`app/api/routers/agent.py:36-40` | **高。** ① 最坏占用 LLM 槽位 40 分钟（8 轮 × 300s）；② 前端 600s 超时后后端继续运行；③ 同步 `def` 占用 FastAPI 40 线程池——并发 40 个慢请求会**耗尽线程池导致整个 API 无响应**（含 `/health`）；④ 用户无法中止 | 无 | 方案 B（最小）：`agent_service.chat` 用 `ThreadPoolExecutor.submit` + `future.result(timeout=settings.agent_timeout)`，超时返回 504；为 `ChatOllama` 显式设 `client_kwargs={"timeout": 120}`。<br>方案 A（推荐但成本高）：Agent 对话改为异步任务，复用 `TaskManager`。<br>**建议先做方案 B 止血** |
| **9** | **BUG-09** | High | 分析 / 数据展示<br>`app/analysis/analysis_service.py:699-717,392-396`<br>`app/api/services/api_service.py:795-799` | **中高。** 缓存命中路径（第二次及以后分析同一篇论文，**这是常见路径**）`evidence_passed` 恒为 0 → 前端与日志显示"证据 0/9 通过"，看起来像全部核验失败，实际可能 100% 通过 | 无 | `_outcome_from_analysis` 从 `analysis` 计算：`sum(1 for _, f in analysis.iter_fields() for e in f.evidence if f.verified is True)`；或缓存命中时从 `analysis_json` 读取已存统计。<br>**改动约 10 行，与 BUG-02 同批处理** |
| **10** | **BUG-04** | High | 任务管理 / SSE<br>`app/api/task_store.py:250-254`<br>`app/api/routers/tasks.py:88-97` | **中高。** progress 截断到 200 行 + SSE 用 `last_progress_len` 作游标 → 数组长度到 200 后不再增长，`progress[200:]` **恒为空**。<br>`limit=100` 的 pipeline 约 700 行 → 前端在最耗时阶段（分析/分类）看到进度静止，**误以为卡死并重新提交** | 无 | 方案 A（推荐）：`progress` 改 `[{seq, line}]`，SSE 用 `last_seq` 游标（**需同步改前端** `useTaskEvents.ts` 的 `parseFrame` 与 `TaskDetailDrawer`）；<br>方案 C（避免改前端）：提高 `progress_limit` 到 2000 + 让 `progress_max_lines` 生效（同时修 BUG-41）。<br>**建议先做方案 C 止血，再做方案 A 根治** |

---

## 四、T3 中优先（4 项）

| 排序 | Bug ID | 严重程度 | 影响模块 | 修复必要性 | 依赖 | 建议 |
|---|---|---|---|---|---|---|
| **11** | **BUG-18** | Medium | 前后端契约<br>`app/api/routers/agent.py:51-57`<br>`frontend/src/api/client.ts:129-132` | **中高。** Agent 失败时用户看到"后端返回了非成功响应"，**看不到真实原因**（模型不存在 / 工具失败 / recursion 超限）。结合 BUG-01，用户完全无法诊断问题。<br>置信度 100% | 无 | 方案 A（推荐）：后端失败时抛 `ApiError(ErrorCode.AGENT_FAILED, message)`，由全局 handler 转标准错误信封（HTTP 500）；<br>方案 B：前端 `client.ts` 识别 `payload.success === false && payload.error_code`。<br>**建议 A+B 都做**（后端规范 + 前端兜底） |
| **12** | **BUG-10** | Medium | API / 错误语义<br>`app/api/services/api_service.py:1146-1150`<br>`app/assist/qa.py:258-267`<br>`app/api/errors.py:119-135` | **中。** JSON 解析失败被报为 **503 "无法连接 Ollama：模型输出不是合法 JSON"** → 用户被误导去检查 Ollama 服务；同时丢失已检索到的 `evidence` | 无 | 区分错误类型：`answer.error` 若是模型层异常（`OllamaError`/`LLMError`）用 `map_llm_error`；若是解析失败用 `ApiError(MODEL_INFERENCE_FAILED, "模型输出格式异常")` 并附 `evidence`。<br>**改动约 15 行** |
| **13** | **BUG-19** | Medium | Agent / 可观测性<br>`app/api/services/agent_service.py:120-129` | **中。** 用中文前缀"错误"判断工具成功 → `get_paper_details`（"未找到该论文。"）、`check_ccf_rank`（"CCF 状态：UNKNOWN"）、`list_papers`（"文献库中没有符合条件的论文。"）**全部误判为成功**；`rag_paper_qa` 的正常拒答被标为失败。<br>前端"执行进度"面板把失败标为成功 | 完整修复需改造 17 个工具的返回格式 | **最小修复**：判定改为白名单（`ok` 默认 False，只对明确成功消息返回 True）。<br>**完整修复**：工具统一返回 `{"ok": bool, "data": ..., "error": str}`，`ToolMessage.content` 为 JSON 字符串，前端解析 `ok` 字段。<br>**建议先做最小修复** |
| **14** | **BUG-41** | Low | 配置 / 无效配置<br>`app/api/config.py:50,65`<br>`app/api/task_store.py:227`<br>`app/api/task_manager.py:51-56` | **中（低成本高收益）。** `PAPERFLOW_API_PROGRESS_MAX_LINES` 完全无效，用户以为生效。<br>**已复现**（grep 确认只出现在 `config.py`） | 无；与 BUG-04 方案 C 同批 | `TaskContext` 持有 `progress_limit`，`emit` 时传入 `update(append_progress=..., progress_limit=self._progress_limit)`。<br>**改动约 8 行** |

---

## 五、T4 常规（11 项）

| 排序 | Bug ID | 严重程度 | 影响模块 | 修复必要性 | 依赖 | 建议 |
|---|---|---|---|---|---|---|
| **15** | **BUG-16** | Medium | LLM 层 / 可靠性<br>`app/llm/client.py:117-120,207-229`<br>`app/analysis/paper_analyzer.py:66-84` | **中高。** 实测 `num_ctx≈8192`；输入超 ~28k 字符**静默截断**且模型幻觉（64k 字符时 `prompt_eval=8194` 低于 32k 时的 8743，输出偏离 schema）。**无任何警告**，用户看到"模型答错了"。<br>**已复现** | 调大 `num_ctx` 需**实测显存**（qwen3:4b@16k 约 5.4GB / 6GB） | ① 显式设 `num_ctx`（默认 8192，或经显存评估后设更大）；② `generate_detail` 入口按 `len(prompt)/3.4` 估算 token，超限抛 `LLMError(BAD_REQUEST)`；③ `default_context_chars()` 增加上限校验（≤ 28000）；④ **修正 `client.py:117-120` 的错误注释**。<br>**建议先做 ②③④（纯程序层），① 待显存实测后决定** |
| **16** | **BUG-13** | Medium | 数据一致性<br>`app/services/paper_ingestion_service.py:278-282`<br>`app/library/vector_index.py:293-298` | **中高。** 切换 embedding 模型后入库会把不同向量空间的块混入同一集合，检索结果错乱且**无任何报错**。主入库路径绕过 `guard_write`，`reindex` 路径有——两条路径行为不一致 | **依赖 BUG-14**（chunk ID 公式必须统一为 `paper_id+page+chunk_index+text`，否则现有向量被视为新块写入产生重复） | `_write_vectors` 改为委托 `ChromaVectorIndex.add_chunks(chunks)`（保留相同 chunk ID 公式），或至少在 `add_texts` 前调 `guard_write`。<br>**必须与 BUG-14 同批处理** |
| **17** | **BUG-23** | Medium | RAG / 引用真实性<br>`app/assist/citation.py:147-177,320-325,353-360` | **中高。** `_relocate` docstring 明确写"跨论文'找到'同一句话通常是套话，**不能当作证据**"，但代码仍返回 `verified=True` 的 `LABEL_FACT`。用户可能把论文 B 的内容误认为论文 A 的结论。<br>`api_service.qa` 只透传 `verified`/`exact`，**不透传 `note`** | 无 | 方案 A（推荐）：`allow_relocate` 限制为同论文（`candidate.paper_id in preferred_papers`）；<br>方案 B：跨论文匹配时 `Statement.label` 降级为 `LABEL_INFERENCE`；<br>方案 C：`api_service.qa` 透传 `citation.note`。<br>**建议 A + C** |
| **18** | **BUG-17** | Medium | RAG / 引用校验<br>`app/assist/citation.py:61-88` | **中。** 误杀：章节号/页码被当数值 → 合法事实被拒答（用户看到"证据不足"）；误放行：claim "50 层" vs quote "ResNet-50" → 数值校验的核心目的失效 | 无 | ① 排除章节/页码模式：`(?:第\s*\d+\s*[节页]\|p\.?\s*\d+\|section\s+\d+)`；② 数值校验要求数字前后 10 字符内有公共词；③ 误杀时降级为 `inference` 而非直接拒答。<br>**可安全复现**（纯计算），建议先补验证 |
| **19** | **BUG-15** | Medium | 模型可靠性<br>`app/workflow/intent.py:333-424` | **中。** 实测同一 query 两次调用：年份 `2024` vs `2023`（3 年 vs 4 年）；英文 query `focus_terms` 3 项 vs 1 项。两个结果都通过合法性校验 → **检索范围不可复现**。<br>**已复现**（`temperature=0.0` 下仍不一致） | 无 | 方案 A（推荐）：年份区间"规则优先"——`rule_intent` 能解析出年份时忽略模型值（规则是确定性的）；<br>方案 B：对同一 query 缓存 `Intent`（TTL 60s）；<br>方案 C：在 `notes` 记录模型原始值让用户可见。<br>**建议 A + C** |
| **20** | **BUG-12** | Medium | 数据库 / 副作用<br>`data/database/paper_registry.py:32-35,57-108` | **中。** 只读操作产生写事务（5 条 CREATE + `PRAGMA journal_mode=WAL`），与 `library_service.py:144-145` 的设计目标直接矛盾；高频构造加剧写锁竞争。<br>**已复现**（间接） | **需与 POT-02 同批**（`build_services` 每次 DDL） | `PaperRegistry.__init__` 不调用 `initialize()`；改为惰性（首次写操作时初始化）或提供 `auto_init=False` 参数，由 `build_services` 等显式调用。<br>**若只改 BUG-12 不改 POT-02，pipeline 任务仍会写库** |
| **21** | **BUG-11** | Medium | 资源管理<br>`app/memory/store.py:16-22`（5 处调用点） | **中。** Windows 下句柄堆积：一次 Agent 对话泄漏 3-10 个连接；长期运行可能 `unable to open database file`；`agent_memory.sqlite` 无法被外部工具删除/移动。<br>**项目其他 store 已修复，memory 属遗漏** | 无 | `get_connection` 改 `@contextmanager` + `finally: conn.close()`；**5 处调用点无需改动**（`with` 语义不变）。<br>**改动约 8 行，风险极低** |
| **22** | **BUG-14** | Medium | 数据一致性<br>`app/rag/vector_store.py:150-163`<br>`app/library/vector_index.py:73-85` | **中。** 两套 chunk ID 公式并存 → 同一 chunk 存在两份不同 ID 的向量，检索可能返回重复内容。`LibraryService.health()` 的 `duplicate_chunks` 能检测但未接入 API | **依赖 BUG-38**（死代码删除）；**阻塞 BUG-13** | 删除旧链路 `app/rag/ingest.py` 与 `app/rag/vector_store.py:make_chunk_id`；统一为 `paper_id` 公式。<br>**删除前先跑 `LibraryService.health()` 确认 `duplicate_chunks` 为空**（只读 Chroma） |
| **23** | **BUG-20** | Medium | Agent / 资源管理<br>`app/tools/paper_tools.py:419-445` | **中。** 批量导入在 HTTP 线程内同步执行：10 篇 ≈ 10-15 分钟阻塞；不受 `TaskManager` 管控（无进度、无取消、刷新即丢）；结合 BUG-08 可能永不返回 | **⚠️ 必须先完成 BUG-03**（否则 Agent 创建的任务依然无法取消且会被误杀） | 改为 `api.submit_import(folder, ...)` 返回 task_id（与 `download_selected_papers` 一致），Agent 用 `get_task_status` 回报进度。 |
| **24** | **BUG-21** | Medium | 性能 / 资源管理<br>`app/tools/paper_tools.py:206-208` | **中低。** 每次调用重建 `QAService` → 触发 `PaperRegistry` DDL（写锁）+ 丢失翻译缓存（+0.5-3s）+ 丢失证据缓存（60s TTL 失效） | 无 | `paper_tools` 模块级持有 `_QA_SERVICE` 单例，或通过 `_api_service().qa_service` 复用。<br>**改动约 5 行** |
| **25** | **BUG-22** | Medium | Agent / 数据契约<br>`app/tools/paper_tools.py:561` | **中低。** `api_tasks` 表无 `duration` 字段（是 `_task_view` 的视图字段），`paper_tools` 拿到原始行 → Agent 回报耗时**永远显示"—s"**；用户问耗时，Agent 可能编造。<br>置信度 100% | 无 | `paper_tools.get_task_status` 用 `started_at`/`completed_at` 自行计算耗时，或让 `TaskManager.get()` 返回 `_task_view` 处理后的数据。<br>**改动约 5 行** |

---

## 六、T5 低优先（15 项）

| 排序 | Bug ID | 严重程度 | 影响模块 | 修复必要性 | 依赖 | 建议 |
|---|---|---|---|---|---|---|
| **26** | **BUG-31** | Low | API / 鉴权<br>`app/api/main.py:164,184` | **安全项，配置 API Key 后才有风险。** ① 用量信息泄漏（模型/任务/token）；② `/llm/preflight` 可被外部触发推理消耗资源 | 需用户确认是否启用 API Key | 两个端点加 `dependencies=[Depends(require_api_key)]`。<br>**改动约 2 行** |
| **27** | **BUG-36** | Low | 安全 / SSRF<br>`app/download/downloader.py:151-176` | **安全项。** 可读取本机服务响应（`http://127.0.0.1:11434/api/tags`）或云元数据（`169.254.169.254`）。URL 来自检索源，正常情况不会触发，但上游数据源被污染或用户构造候选时可能 | 需用户确认（是否影响现有下载源） | `check_url_allowed` 增加内网地址黑名单（`ipaddress.ip_address().is_private/is_loopback/is_link_local`）。 |
| **28** | **BUG-37** | Low | 安全 / 路径<br>`app/api/routers/imports.py`<br>`app/library/folder_import.py:127-141` | **安全项，需 API 绑定非回环地址才有风险。** 可扫描/导入服务器任意可读目录的 PDF（信息泄漏 + 资源消耗） | 需用户确认 | 增加 `PAPERFLOW_IMPORT_ROOTS` 白名单（**默认空=不限制，保持兼容**）。 |
| **29** | **BUG-30** | Low | API / 健康检查<br>`app/llm/client.py:497-503` | **中低。** Ollama 在线但模型未拉取时 `/api/v1/health` 报 "ok" 但所有推理失败；`/llm/preflight` 能发现但需手动调用 | 无 | `is_available(model=None)` 增加模型存在性检查（`/api/tags` 返回的 models 列表包含目标模型）；health 报 `degraded` + `ollama_hint`。 |
| **30** | **BUG-32** | Low | LLM / 上下文<br>`app/rag/retriever.py:96` | **低。** 提示词出现"页码：None"，模型可能据此编造页码（老向量缺 `page` 字段时） | 无 | `page` 为 None 时输出"页码：未知"。**改动 1 行** |
| **31** | **BUG-25** | Medium | Agent / 上下文管理<br>`app/tools/paper_tools.py:30-63` | **低（当前库 3 篇，问题未显现）。** 100 篇 ≈ 5,300 token，单次工具结果占满 8192 上下文大部分；结合 BUG-16 会静默截断 | 与 BUG-26 同批 | `list_papers` 增加 `limit: int = 20`，工具描述注明"最多返回 20 篇"。 |
| **32** | **BUG-26** | Medium | Agent / 工具设计<br>`app/tools/paper_tools.py:30-63,79-100` | **低。** 两个工具调用完全相同的 `service.list_papers(...)`，仅输出格式不同。① 增加模型工具选择噪声；② 浪费 schema 上下文（17 个 ≈ 3,000+ token）；③ 模型可能随机选择。置信度 100% | 与 BUG-25 同批 | 删除 `search_papers_by_metadata`；`list_papers` 的输出格式由 `detail: bool = False` 控制。工具数 17 → 16。 |
| **33** | **BUG-28** | Low | 任务管理 / 内存<br>`app/api/task_manager.py:296-304` | **低。** 每个被取消的 pending 任务泄漏 1 个 `Future` + 1 个 `Event`；长期运行内存缓慢增长 | 无 | `cancel` 成功分支显式 `self._futures.pop(task_id, None)` + `self._cancel_events.pop(task_id, None)`。 |
| **34** | **BUG-29** | Low | 任务管理 / 并发<br>`app/api/task_store.py:250-254` | **低（当前 `emit` 在单任务线程内，风险低）。** 读-改-写非原子，并发 emit 可能丢进度行 | 与 BUG-04 同批（progress 结构可能调整） | 读-改-写放入同一连接同一事务。 |
| **35** | **BUG-33** | Low | Memory / 性能<br>`app/memory/manager.py:28-85,104-118` | **低（当前 1 条记忆）。** 100 条记忆 → 检索 2s（O(N) 每次 15-20ms HTTP）+ prompt 膨胀 5,000 token | 无 | 记忆表加 `embedding` 索引列（已存 JSON）+ 检索加 `LIMIT`；prompt 中记忆限制 top-5。 |
| **36** | **BUG-27** | Low | LLM / 用量统计<br>`app/llm/client.py:235-246` | **低。** repeat-retry 重试再次失败时 `_record_usage_error` 不执行 → 失败调用未计入 `usage.jsonl`，用量统计偏低 | 无 | 把重试逻辑移出 except 块，或在重试的 except 中也调 `_record_usage_error`。 |
| **37** | **BUG-34** | Low | 前端 / 展示<br>`app/library/library_service.py:543-545`<br>`frontend/src/components/PaperDetailDrawer.tsx:185-190` | **低（但影响可解释性）。** 10 个字段中 6 个无 UI；不展示 evidence/quote/页码——用户看不到"这条结论的原文依据是什么、是否通过核验" | 与 GAP-23 同批；需后端 `paper_detail` 透传 evidence（当前 `analysis_json` 被置 None） | 遍历 `analysis.iter_fields()` 全部字段；详情页增加证据折叠面板（quote + 页码 + verified）。 |
| **38** | **BUG-35** | Low | Memory / 可用性<br>无前端页面 | **低。** 记忆不可见、不可删；错误记忆会持续影响对话 | 无 | 新增 `/api/v1/memory` CRUD + 前端简单列表页。 |
| **39** | **BUG-39** | Low | 前端 / SSE<br>`frontend/src/hooks/useTaskEvents.ts:110-119` | **低。** `JSON.parse` 无 try/catch → 非 JSON 帧抛异常被外层 catch → 误判为网络问题 → 3 次重连后放弃 | 与 BUG-04 同批（SSE 改动） | `JSON.parse` 包 try/catch，非 JSON 帧跳过并记 warning。 |
| **40** | **BUG-38** | Low | 死代码<br>19 个文件 / 1,925 行（5.2%） | **低（但为 BUG-14 根因）。** 旧 Graph + 旧 RAG 链路形成自我引用闭环，**外部引用计数为 0**（已确认）。维护时误改风险；用户运行旧 CLI 会产生重复向量 | **删除前需确认**用户未用旧 CLI 入库（跑 `health()` 检查 `duplicate_chunks`） | 删除 19 个文件：`app/graph/{nodes,workflow,state,debug,run*}.py`、`app/rag/{registry,library_manager,init_registry,run_*,ingest,test_retrieval,qa_chain,splitter,pdf_loader}.py`、`app/memory/inspect_memoty.py`。 |
| **41** | **BUG-40** | Low | 命名<br>`app/memory/inspect_memoty.py` | **极低。** 文件名拼写错误（`memoty` → `memory`）。**已复现** | 随 BUG-38 一并处理（该文件属死代码） | 重命名或直接删除。 |

---

## 七、T6 待定（8 项，需先复现或授权）

| 排序 | Bug ID | 严重程度 | 影响模块 | 修复必要性 | 依赖 | 建议 |
|---|---|---|---|---|---|---|
| **42** | **POT-01** | High（潜在） | 任务管理<br>`app/api/services/api_service.py:173-180` | **若复现确认，优先级应升至 T1。** 搜索超时后 `future.cancel()` 无法终止已运行的线程（Python 线程无法强制终止），线程继续写 `data/candidates/*.json` → 用户重试导致重复检索 + 重复候选文件 | **需先复现**（会写生产 `data/candidates/`） | 先复现确认。修复方向：超时后标记任务为"孤儿"并在完成时清理；或改用可中断的检索（分源超时）。 |
| **43** | **POT-03** | Medium（潜在） | 入库 / 原子性<br>`app/services/paper_ingestion_service.py:322-420` | **若复现确认，优先级应升至 T4 前列。** 三步无事务，崩溃留下 `index_status='processing'` + 向量不完整；`health()` 能检测但未接入 API，无自动恢复 | **需先复现**（需制造崩溃，产生半完成数据） | 先复现确认。修复方向：启动时扫描 `index_status='processing'` 且 `updated_at` 超时的记录，标记 `failed` 并提示 reindex。 |
| **44** | **POT-02** | Medium（潜在） | 任务 / 数据库<br>`app/api/services/api_service.py:665-718`<br>`app/workflow/services.py:build_services` | **与 BUG-12 叠加。** 每次 pipeline 任务执行 4 组 DDL + mkdir → 任务启动即写生产库；2 个并发任务竞争写锁 | **需先复现**（会写生产库）；**修复需与 BUG-12 同批** | 先复现确认。修复方向：`build_services` 改为接收已初始化的 services（复用 `PaperFlowApi` 单例）；或把 DDL 移到进程启动。 |
| **45** | **POT-04** | Medium（潜在） | LLM / 用量<br>`app/llm/client.py:446-495`<br>`app/llm/usage.py` | **低（需高并发才触发）。** `_record_usage` 写 `usage.jsonl` 无锁，多线程并发写可能使 JSON 行交错损坏 | **需先复现**（需高并发压测） | `UsageTracker.record` 加 `threading.Lock`。<br>**成本极低（3 行），建议直接做，不必等复现** |
| **46** | **POT-05** | Medium（潜在） | RAG / 缓存<br>`app/assist/retrieval.py:136-143,252` | **低。** 缓存的 `list[Evidence]` 被 `merge_evidence` 就地修改 `evidence_id`，污染缓存。**本次分析认为因合并确定性，风险较低** | **可安全复现**（纯计算） | `merge_evidence` 创建 `Evidence` 副本而非就地修改；或缓存时深拷贝。<br>**建议先复现再决定** |
| **47** | **TBD-01** | 待验证 | 任务管理<br>`app/api/task_manager.py:323-341`<br>`app/workflow/graph.py` | **未知。** pipeline 断点恢复的 checkpoint 与 resume 状态一致性未验证 | **需构造中断的 pipeline 任务**（会写数据库） | 先复现验证。若存在问题，可能需要在 `MINIMAL_ROADMAP.md` 新增阶段。 |
| **48** | **TBD-03** | 待验证 | RAG / 深度阅读<br>`app/assist/{deep_reading,research}.py` | **未知。** 深度阅读/相关工作是否在 API 路径上未确认——本次**未找到 API 端点**。可能为死代码或仅 CLI 可用 | 需确认是否有未文档化的入口 | 先 grep 确认 API 引用与前端入口。若确为死代码，归入 BUG-38 一并删除。 |
| **49** | **TBD-02** | 待验证 | LLM / 云端<br>`app/llm/providers/{openai_compatible,anthropic,gemini}.py` | **未知。** 3 个云端适配器零运行验证。**不可视为可用能力** | **需云端 API Key（约束禁止）** | 需用户明确授权后单独验证。**在此之前，UI 不应把云端模型展示为"可用"**。 |

---

## 八、优先级汇总

### 8.1 按层级统计

| 层级 | 数量 | Bug 编号 |
|---|---|---|
| **T1 立即修** | **5** | BUG-03、02、24、01、05 |
| **T2 高优先** | **5** | BUG-06、07、08、09、04 |
| **T3 中优先** | **4** | BUG-18、10、19、41 |
| **T4 常规** | **11** | BUG-16、13、23、17、15、12、11、14、20、21、22 |
| **T5 低优先** | **15** | BUG-31、36、37、30、32、25、26、28、29、33、27、34、35、39、38、40 |
| **T6 待定** | **8** | POT-01~05、TBD-01~03 |
| **合计** | **49** | |

### 8.2 修复成本与收益矩阵

| 类别 | Bug | 成本 | 收益 |
|---|---|---|---|
| **低成本高收益（优先）** | BUG-03（10 行）、BUG-07（10 行）、BUG-09（10 行）、BUG-11（8 行）、BUG-21（5 行）、BUG-22（5 行）、BUG-32（1 行）、BUG-41（8 行）、BUG-31（2 行）、POT-04（3 行） | 极低 | 高 |
| **中成本高收益** | BUG-01（25 行）、BUG-02（40 行）、BUG-12、BUG-18、BUG-10（15 行）、BUG-19（最小修复） | 低-中 | 高 |
| **高成本高收益** | BUG-05（技术风险最高）、BUG-08（方案 B 止血 / 方案 A 根治）、BUG-04（方案 A 需改前端） | 中-高 | 高 |
| **低成本低收益** | BUG-27、28、29、33、35、39、40 | 低 | 低 |
| **需实测标定** | BUG-16（显存）、GAP-12（`min_score` 阈值） | 需实测 | 中 |

### 8.3 建议的前三项修复任务

| 排序 | 任务 | 包含 Bug | 理由 |
|---|---|---|---|
| **1** | **Agent 单例统一 + 任务状态正确性** | BUG-03 | ① 修复成本极低（10 行）；② 消除"任务被误标 failed → 用户重复提交 → 重复下载/入库"的数据污染链；③ **阻塞 BUG-20 的修复**；④ 是后续所有 Agent 层修复的基础 |
| **2** | **引用页码持久化 + 证据统计修正** | BUG-02、BUG-09 | ① **唯一影响科研可信度的缺陷**——`verified=True` + 错误页码比"未核验"更危险；② 已复现（三重确认），修复目标明确；③ 成本低（~50 行）；④ BUG-09 同批处理，消除"证据 0/9 通过"的误导显示 |
| **3** | **测试隔离** | BUG-24 | ① **在测试隔离修好前，任何后续改动都无法安全验证**；② 当前任何 CI 配置都会污染生产数据；③ `test_models_api.py` 会把运行中任务标为 failed；④ 修复后 13 个被排除的测试用例可恢复执行 |

**这三项的共同特征**：成本低、收益高、无技术不确定性、互不依赖（可并行）。**建议作为开发阶段的第一个迭代。**

### 8.4 明确不建议立即修复的项

| Bug | 不立即修复的理由 |
|---|---|
| BUG-06 方案 A（Agent 接通云端） | 需为 `BaseProvider` 补 `bind_tools` 适配层，且当前 `OllamaProvider.capabilities.tool_calling=False`——会引入**未验证能力**。建议先用方案 B（422 明确报错）止血 |
| BUG-08 方案 A（Agent 异步任务化） | 需复用 `TaskManager` 改造 Agent 链路，成本高。建议先用方案 B（`future.result(timeout)`）止血 |
| BUG-04 方案 A（seq 序号） | 需同步改前端 `parseFrame` 与 `TaskDetailDrawer`。建议先用方案 C（提高 `progress_limit` + 修 BUG-41）止血 |
| BUG-38（删除死代码） | 需先确认用户未用旧 CLI 入库（跑 `health()` 检查 `duplicate_chunks`）。**建议在阶段 5 处理** |
| BUG-36、BUG-37（安全加固） | 会改变现有使用方式（内网黑名单、路径白名单）。`PAPERFLOW_IMPORT_ROOTS` 默认空可保持兼容，但**需用户确认** |
| TBD-02（云端适配器验证） | 需云端 API Key，**约束禁止**。需用户明确授权后单独进行 |

---

## 九、优先级建议的局限

1. **未做工时估算**。排序基于"影响 × 阻塞性 × 触发概率 ÷ 成本"的相对判断，不含人天预估——缺乏团队规模、测试覆盖率要求与发布节奏信息。
2. **触发概率基于当前状态评估**（3 篇论文、1 条记忆）。库增长到 100 篇 / 100 条记忆后，BUG-25、BUG-33 的优先级应上调。
3. **POT-01~05 与 TBD-01~03 未复现**，其优先级为初步判断。**POT-01 若复现确认，应从 T6 升至 T1**。
4. **BUG-02 的修复方案未验证**（`Evidence.page` 在生产库中全为 `None`），实际成本可能上浮。
5. **未评估前端改动的 UI 回归成本**（BUG-04 方案 A、BUG-18 方案 B、BUG-34、BUG-39）。
6. **未考虑用户对"功能取舍"的偏好**——例如是否愿意为 BUG-08 方案 A（Agent 异步任务化）投入较高成本换取更好的体验。
