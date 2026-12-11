# PaperFlow Bug 修复记录

**开始日期**：2026-12-04
**依据**：`BUG_FIX_PRIORITY.md`（T1 层前 3 项）、`MINIMAL_ROADMAP.md`（阶段 1）
**性质**：开发阶段。每个迭代记录改动、验证方式与验收结果。

---

## 迭代 1：数据正确性与任务状态（2026-12-04）

### 1. 修复范围

| Bug | 严重程度 | 状态 |
|---|---|---|
| **BUG-03** Agent 工具创建第二个 `PaperFlowApi` 单例 | High | ✅ 已修复并验证 |
| **BUG-02** 页码纠正在核验中完成但未持久化 | High | ✅ 已修复并验证 |
| **BUG-09** 分析缓存命中路径 `evidence_passed` 恒为 0 | High | ✅ 已修复并验证 |
| **BUG-24** 测试套件污染生产数据 | Medium | ✅ 已修复并验证 |
| — `from_llm_payload` 采信模型伪造的 `verified` | 审计未记录 | ✅ 已修复并验证 |

### 2. 改动清单

| 文件 | 改动 | 对应 |
|---|---|---|
| `app/tools/paper_tools.py` | `_api_service()` 优先复用 `app.api.dependencies.get_state()`；仅在 lifespan 未执行（CLI/单元测试）时自建兜底实例 | BUG-03 |
| `app/analysis/schemas.py` | 新增 `Evidence.verified: bool \| None`、`AnalysisField.model_cited_pages: list[int] \| None`；新增模块级 `_strip_verification_fields()` 并在 `from_llm_payload` 中调用 | BUG-02/09 |
| `app/analysis/analysis_service.py` | `verify_evidence` 回写 `evidence.page` / `evidence.verified` / `field.pages`；首次核验固化 `model_cited_pages`；新增 `_count_evidence_passed()` 接入 `_outcome_from_analysis` | BUG-02、BUG-09 |
| `tests/conftest.py`（**新建**） | session 级 autouse fixture，把 8 个生产数据路径 + `data/parsed` 重定向到临时目录 | BUG-24 |

**备份**：`.workbuddy/backup-2026-12-04/`（3 个被修改文件）+ `.workbuddy/backup-2026-12-04/data-before-reverify/`（生产库一致性备份 + 8 个 parsed JSON）

### 3. 审计未记录的新发现

**`PaperAnalysis.from_llm_payload` 采信模型伪造的核验结论**

- **位置**：`app/analysis/schemas.py` 的 `from_llm_payload`
- **原因**：该方法直接 `model_validate` 模型输出的字段字典，而 `AnalysisField.verified` 是**声明字段**（不是 `extra`）。模型若输出 `verified: true`，在「字段没有任何证据」的情况下（`verify_evidence` 的 `results` 为空 → 不覆盖）会**直接落库**。
- **影响**：用户看到一个从未核验过的字段标着"已核验"。
- **修复**：`_strip_verification_fields()` 剥离字段级 `verified` / `model_cited_pages` 与证据级 `verified`。
- **验证**：模型输出 `verified: True` + `model_cited_pages: [9]` + 证据级 `verified: True`，三者均被剥离为 `None`。

### 4. 验证结果

| 项目 | 结果 |
|---|---|
| 全量测试 | ✅ **493 passed**（480 + 此前因安全约束排除的 13 例），62.71s |
| 生产数据（测试阶段） | ✅ **8 个文件 + `data/parsed/` 哈希与基线完全一致** |
| BUG-02/09 功能验证 | ✅ **24/24 PASS** |
| BUG-03 验证 | ✅ **PASS**（已初始化时复用单例且不创建第二实例；未初始化时兜底且只构造一次） |
| AST 语法检查 | ✅ 4 个文件 0 错误 |

#### BUG-02/09 验证明细（24 项）

| 类别 | 检查项 | 结果 |
|---|---|---|
| 防污染 | 字段级 `verified` / `model_cited_pages` / 证据级 `verified` 被剥离 | ✅ 3/3 |
| 页码回写 | `evidence.page` 回写真实页 | ✅ |
| 页码回写 | `field.pages` 回写真实页 | ✅ 3 字段 |
| 审计字段 | `model_cited_pages` 保留模型原始标注 | ✅ 3 字段 |
| 逐条标记 | `evidence.verified` 正确（定位成功 / 引文过短） | ✅ 2/2 |
| 边界 | 引文过短时 `pages` 保留模型标注（无确认页码） | ✅ |
| 幂等 | 二次核验不覆盖 `model_cited_pages`、`pages` 仍为真实页 | ✅ 2/2 |
| BUG-09 | `evidence_passed` 精确统计（3/4） | ✅ |
| BUG-09 | 旧记录（无逐条标记）退回字段级推断 | ✅ |
| 序列化 | `model_dump()` 含回写后的 `page` / `pages` / `model_cited_pages` / `verified` | ✅ 4/4 |

### 5. 存量数据修复（reverify）

**执行前状态**：3 篇论文所有带证据的字段均为 `pages=[1]` + `verified=True`，`evidence.page` **全部为 `None`**。

**执行方式**：`python -m app.analysis.run_analysis --paper-id <id> --reverify`（不调用模型，纯字符串匹配）

**执行结果**：22 条核验全部通过，用时 0.1-0.2s/篇。

| 论文 | 核验条数 | 页码纠正 |
|---|---|---|
| `P-d87d482d5ae7`（Attention Is All You Need） | 9/9 | `research_motivation` p1→p2 |
| `P-de24ede0f541`（GNN 综述） | 5/5 | `contributions` p1→p2 |
| `P-a629895e6647`（LVLM 综述） | 8/8 | 无（模型标注全部正确） |

**修复后状态**：`evidence.page` 全部为真实页码；`evidence.verified` 全部为 `True`；`model_cited_pages` 保留模型原始标注。

**副作用**：`data/api/model_configs.sqlite` 的 SQLite 文件变更计数器 53→54、哈希改变，**逻辑内容完全未变**（`model_configs` 2 行、`schema_meta` 1 行、`task_bindings` 0 行）。原因是 `AnalysisService()` → `PaperAnalyzer()` → 模型路由 → `ModelConfigStore()` → `initialize()` 执行幂等 DDL。**这暴露了 BUG-12 的范围遗漏**（见下）。

### 6. 审计报告修正

本次开发阶段发现审计报告有 2 处错误，已修正：

#### 6.1 BUG-02 影响范围被高估（`CODE_BUG_AUDIT.md` / `BASE_FEATURE_GAP_LIST.md` GAP-06 / `MINIMAL_ROADMAP.md` 阶段 1）

- **原判**：「Attention 论文 `methodology`/`experimental_results`/`dataset`/`contributions` 全部标 `pages=[1]`，**实际在 p3-p8**」
- **实际**：22 条核验中**只有 2 个字段需要纠正**（真实错误率 9%），其余 20 条引文确实位于第 1 页（摘要/引言），模型标注是对的。
- **错误原因**：该判断基于「Qwen3:4B 常把页码标成 p1」的先验推断，**未逐条核验**。
- **已修正**：三份报告均已更新，并标注原判错误。
- **教训**：**验收标准不应预设具体数值，应以「与核验结果一致」为准**。原验收标准「`methodology.pages` ∈ [3,5]」本身就是错的。

#### 6.2 BUG-12 范围遗漏（`CODE_BUG_AUDIT.md`）

- **原判**：BUG-12「构造即执行 DDL」只覆盖 `PaperRegistry`
- **实际**：`ModelConfigStore.__init__`（`app/models/store.py:100-108`）同样无条件调用 `initialize()`
- **实证**：reverify（不调用模型、不涉及模型配置）后 `model_configs.sqlite` 发生空写事务
- **已修正**：BUG-12 条目下新增范围修正说明。`ModelConfigStore` 的 DDL **无法用环境变量规避**（`PAPERFLOW_MODEL_DB` 只改路径，不改行为）。

### 7. 实现细节（后续迭代需知）

| 坑 | 说明 |
|---|---|
| `PaperRegistry.__init__(db_path=DB_PATH)` | 默认值在**函数定义时**绑定 → conftest 必须同时 patch 模块属性 `DB_PATH` **和** `__init__.__defaults__` |
| `AnalysisStore` / `ClassificationStore` | `_default_db_path()` 在**调用时** `from data.database.paper_registry import DB_PATH` → patch 模块属性即可 |
| `app.llm.usage.tracker` | **导入时**构造的实例 → 必须 patch `tracker._path`，只 patch `_USAGE_FILE` 无效 |
| `PAPERFLOW_MODEL_DB` | 必须用 `setdefault`：`test_models_api.py` 在模块导入时已自行设置，而 session fixture 晚于 pytest 收集阶段 |
| `model_cited_pages` 哨兵 | 用 `None` 而非空列表：否则原始标注为空时，reverify 会把纠正后的页码当成"模型标注" |
| `WorkflowConfig.checkpoint_db` | dataclass 字段默认值在类创建时绑定；测试只用 `from_env()`（调用时读模块属性），patch 模块属性足够。若将来有测试直接构造，需额外处理字段默认值 |

### 8. 剩余待办（迭代 1 结束时）

| 层级 | Bug | 说明 |
|---|---|---|
| **T1** | BUG-01 | Agent 记忆保存失败摧毁整轮对话（~25 行） |
| **T1** | BUG-05 | Agent/Memory 绕过本地并发闸门（阶段 2 技术风险最高） |
| **T1（新增）** | BUG-12 扩展 | `ModelConfigStore` 构造即 DDL |
| **T2** | BUG-06 / 07 / 08 / 04 | Agent 模型选择、ContextVar、超时、SSE 进度 |
| **T3** | BUG-18 / 10 / 19 / 41 | 错误契约、错误语义、工具反馈、无效配置 |
| **T4-T6** | 其余 26 项 | 见 `BUG_FIX_PRIORITY.md` |

---

## 迭代 2：T1 层剩余项（2026-12-04）

### 1. 修复范围

| Bug | 严重程度 | 状态 |
|---|---|---|
| **BUG-01** Agent 记忆保存失败摧毁整轮对话 | High | ✅ 已修复并验证 |
| **BUG-05** Agent/Memory 绕过本地并发闸门 | High | ✅ 已修复并验证 |
| **BUG-12** `PaperRegistry` 构造即执行 DDL | Medium | ✅ 已修复并验证 |
| **BUG-12b** `ModelConfigStore` 无条件写版本号（审计遗漏） | Medium | ✅ 已修复并验证 |

### 2. 改动清单

| 文件 | 改动 | 对应 |
|---|---|---|
| `app/graph/agent_nodes.py` | `memory_save_node` 包 `try/except`（记忆写入降级为尽力而为）；`memory_retrieve_node` 包 `try/except`（检索失败降级为空记忆上下文）；`print` 改 `logger` | BUG-01 |
| `app/memory/manager.py` | `llm.invoke` 加异常捕获；`add`/`update` 单条动作加异常捕获（失败跳过，不中断其余动作）；`print` 改 `logger` | BUG-01 |
| `app/api/services/agent_service.py` | 抽出模块级 `_collect_steps()`；新增 `_recover_messages()`，失败时从 SqliteSaver checkpoint 捞回已执行的工具轨迹；失败响应不再返回空 `steps` | BUG-01 |
| `app/llm/concurrency.py`（**新建**） | 提取并发闸门：`LOCAL_SLOTS` / `QUEUE_TIMEOUT` / `SEMAPHORE` / `local_slot(semaphore, timeout)`；`OllamaError` 用延迟导入避免循环依赖 | BUG-05 |
| `app/llm/client.py` | 闸门改为引用 `concurrency`；保留 `_LOCAL_SEMAPHORE` / `_QUEUE_TIMEOUT` / `_local_slot` 模块级名字作为薄适配（`tests/test_llm_client.py` 用 `patch.object` 覆盖它们） | BUG-05 |
| `app/llm/legacy.py` | 新增 `_gated_chat_ollama_cls()`（`lru_cache`），返回覆盖 `_generate`/`_stream`/`_agenerate`/`_astream` 的 `ChatOllama` 子类，推理调用纳入同一把信号量 | BUG-05 |
| `data/database/paper_registry.py` | 新增 `_REQUIRED_OBJECTS` 与 `_schema_ready()`（只读检查表+索引）；`initialize()` 就绪时直接返回 | BUG-12 |
| `app/models/store.py` | 版本号**未变时不写**：`INSERT OR REPLACE INTO schema_meta` 与 `PRAGMA user_version` 加前置比较 | BUG-12b |

### 3. BUG-01 的三层防护

原缺陷是「记忆服务不可用 → 整轮对话失败 + 已执行的工具轨迹全丢」。修复采用三层：

| 层 | 位置 | 作用 |
|---|---|---|
| **1. 源头隔离** | `memory_save_node` / `memory_retrieve_node` | 记忆节点**绝不抛异常**。记忆只是可选增强，缺了它 Agent 仍能正常调用工具 |
| **2. 函数级安全** | `extract_and_update_memories` | `llm.invoke` 失败 → 记 warning 并返回；单条 `add`/`update` 失败 → 跳过该条，不中断其余动作 |
| **3. 兜底恢复** | `AgentService._recover_messages` | 即使 `graph.invoke` 因其他原因抛异常，也从 SqliteSaver checkpoint 捞回已落盘的消息，保证已执行的副作用（下载、改元数据、重建索引）可见 |

**为什么第 3 层必要**：`graph.invoke` 抛异常时不返回 state，但工具轨迹已写进 checkpoint。不捞回来用户就不知道哪些副作用已发生，可能重复提交。

### 4. BUG-05 的实现要点

| 要点 | 说明 |
|---|---|
| 单一实现 | 闸门逻辑只在 `concurrency.py` 一处；`client.py` 保留模块级名字作为薄适配 |
| 共享同一把信号量 | `client_module._LOCAL_SEMAPHORE is concurrency.SEMAPHORE` → `True` |
| 覆盖 4 个内部方法 | `ChatOllama` 实现了 `_generate`/`_stream`/`_agenerate`/`_astream`，**必须全部覆盖**，漏一个就有并发漏洞 |
| 流式持槽 | `_stream` 的 `with local_slot():` 包住 `yield from`，槽位在整个迭代期间持有 |
| 避免循环导入 | `concurrency.py` 需要 `OllamaError`（定义在 `client.py`），用**延迟导入**（只在超时路径构造） |
| `lru_cache` | `build_legacy_chat_model` 会被反复调用（模块导入 + 每个 Agent 请求），保证全进程只有一个子类 |
| 已知局限 | 异步方法用同步信号量会阻塞事件循环。项目当前无 async 调用路径；若将来引入，需改为 `asyncio.Semaphore` |

### 5. BUG-12 / BUG-12b 的实测依据

用生产库副本逐项实测（schema 已就绪时）：

| 操作 | 是否写文件 |
|---|---|
| `CREATE TABLE/INDEX IF NOT EXISTS` | ❌ 无变化 |
| `PRAGMA journal_mode=WAL`（已是 WAL） | ❌ 无变化 |
| `executescript`（表已存在） | ❌ 无变化 |
| **`INSERT OR REPLACE` 同值** | ✅ **每次写入** |
| **`PRAGMA user_version=N`（已是 N）** | ✅ **每次写入** |
| 修复方案（版本未变则不写） | ❌ 无变化 |

**结论修正**：`PaperRegistry` 的 DDL **不写文件**，危害只是锁竞争（严重程度应下调）；真正"只读操作写库"的是 `ModelConfigStore` 的版本号写入。审计原判把两者混为一谈，且归因于"幂等 DDL"，不准确。详见 `CODE_BUG_AUDIT.md` BUG-12 的修正说明。

### 6. 验证结果

| 项目 | 结果 |
|---|---|
| 全量测试 | ✅ **493 passed**，70.44s |
| 生产数据 | ✅ **8 个文件 + `data/parsed/` 哈希与基线完全一致** |
| BUG-01 / BUG-05 动态验证 | ✅ **20/20 PASS** |
| BUG-12 / BUG-12b 验证 | ✅ **17/17 PASS** |
| AST 语法检查 | ✅ 8 个文件 0 错误 |

#### BUG-01 / BUG-05 验证明细（20 项）

| 类别 | 检查项 | 结果 |
|---|---|---|
| BUG-05 | OllamaClient 持槽时 ChatOllama 排队超时 | ✅ |
| BUG-05 | 错误码 `RATE_LIMITED` / 不可重试 / 是 `LLMError` 子类 | ✅ 3/3 |
| BUG-05 | 槽位可正常获取与释放（无泄漏/死锁） | ✅ |
| BUG-01 | `memory_save_node` 不抛异常、返回空 dict | ✅ 2/2 |
| BUG-01 | `memory_retrieve_node` 不抛异常、`memory_context` 降级为空、`current_user_input` 仍正确 | ✅ 3/3 |
| BUG-01 | `extract_and_update_memories` 在 `llm.invoke` 失败时不抛异常 | ✅ |
| BUG-01 | 单条动作失败（`embed_text` 抛异常）不中断函数 | ✅ |
| BUG-01 | `_collect_steps` 正确提取 tool_call / tool_result / 回答 | ✅ 3/3 |
| BUG-01 | 失败时 `success=False` / 保留错误 / **`steps` 不再为空（2 条）** / `tool_count` / `session_id` | ✅ 5/5 |

#### BUG-12 / BUG-12b 验证明细（17 项）

| 类别 | 检查项 | 结果 |
|---|---|---|
| 就绪库 | `PaperRegistry` ×5 构造后文件未变 | ✅ |
| 就绪库 | `ModelConfigStore` ×5 构造后文件未变 | ✅ |
| 只读 | `list_papers` 后文件未变 | ✅ |
| 全新库 | 建出 `papers` + 4 个索引 | ✅ 5/5 |
| 全新库 | 建出 3 张表 + `schema_meta` 版本 + `user_version` | ✅ 3/3 |
| 版本漂移 | `schema_meta` 与 `user_version` 被纠正 | ✅ 2/2 |
| 缺索引旧库 | 缺失的 `idx_papers_category` 被补建 | ✅ |

**关键回归点**：`_schema_ready()` 把索引也算入检查——否则早期版本建出的库会因跳过 DDL 而一直缺 `idx_papers_category` / `idx_papers_index_status`。

### 7. 剩余待办（迭代 2 结束时）

| 层级 | Bug | 说明 |
|---|---|---|
| **T2** | BUG-06 / 07 / 08 / 04 | Agent 模型选择静默失效、ContextVar、请求级超时、SSE 进度游标 |
| **T3** | BUG-18 / 10 / 19 / 41 | 错误契约、错误语义、工具 ok 判定、无效配置 |
| **T4** | BUG-16 / 13 / 23 / 17 / 15 / 14 / 20 / 21 / 22 | 输入截断、embedding 守卫、跨论文引用、数值校验、意图可复现、chunk ID、同步导入、QAService 重建、duration 字段 |
| **T5** | 16 项 Low | 安全加固、死代码清理、连接泄漏等 |
| **T6** | POT-01~05、TBD-01~03 | 需先复现或授权 |

---

## 迭代 3：T2 层全部（2026-12-04）

### 1. 修复范围

| Bug | 严重程度 | 状态 |
|---|---|---|
| **BUG-06** Agent 请求级模型选择静默失效 | High | ✅ 已修复并验证 |
| **BUG-07** Agent 请求级模型用 `global` 而非 `ContextVar` | High | ✅ 已修复并验证 |
| **BUG-08** Agent 无请求级超时与取消机制 | High | ✅ 已修复并验证 |
| **BUG-04** SSE 进度游标在 progress 截断后失效 | High | ✅ 已修复并验证 |
| **BUG-41** `progress_max_lines` 配置未生效（顺带） | Low | ✅ 已修复并验证 |
| **BUG-39** 前端 SSE `JSON.parse` 无保护（顺带） | Low | ✅ 已修复并验证 |
| **BUG-29** `append_progress` 读-改-写非原子（顺带） | Low | ✅ 已修复并验证 |

> BUG-41 / 39 / 29 属 T3/T5，但都落在本次修改的同一段代码里，一并处理成本极低。

### 2. 改动清单

| 文件 | 改动 | 对应 |
|---|---|---|
| `app/graph/agent_nodes.py` | `REQUESTED_MODEL_CONFIG_ID` 改 `ContextVar`；新增 `reset_requested_model(token)`；新增 `AgentModelUnsupportedError` 与 `resolve_agent_model_config()`；`_resolve_client` 去掉 `except` 静默回退，非 Ollama 明确报错 | BUG-06、07 |
| `app/api/services/agent_service.py` | `chat` 改用 `ThreadPoolExecutor` + `future.result(timeout)`；`contextvars.copy_context()` 传播 ContextVar；超时返回结构化 `timeout: True`；新增 `shutdown()`；`finally` 用 `reset_requested_model(token)` | BUG-07、08 |
| `app/api/routers/agent.py` | 入口提前校验模型配置：非 Ollama → 422 `MODEL_CAPABILITY_UNSUPPORTED`；配置无效 → 422 `MODEL_CONFIG_INVALID`；超时 → 504 `MODEL_TIMEOUT` | BUG-06、08 |
| `app/llm/legacy.py` | `build_legacy_chat_model` 增加 `timeout` 参数与 `client_kwargs={"timeout": ...}`（默认 120s，`ChatOllama` 原本**不设超时**） | BUG-08 |
| `app/api/task_store.py` | schema + `_REQUIRED_COLUMNS` 新增 `progress_seq INTEGER NOT NULL DEFAULT 0`；`append_progress` 改为**同一连接同一事务**内读-改-写，同时写 `progress_seq` | BUG-04、29 |
| `app/api/task_manager.py` | `TaskContext` / `TaskManager` 增加 `progress_limit` 并透传给 `emit` | BUG-41 |
| `app/api/services/api_service.py` | `TaskManager(...)` 传入 `progress_limit=self.settings.progress_max_lines` | BUG-41 |
| `app/api/routers/tasks.py` | SSE 游标从 `last_progress_len` 改为 `last_seq`（基于 `progress_seq`）；新增 `progress_reset` 事件 | BUG-04 |
| `frontend/src/api/types.ts` | 新增 `TaskSseProgressResetEvent` | BUG-04 |
| `frontend/src/hooks/useTaskEvents.ts` | 处理 `progress_reset`（替换而非追加）；`JSON.parse` 包 try/catch | BUG-04、39 |

### 3. BUG-07 与 BUG-08 的交互陷阱（关键）

`ContextVar` **不跨线程传播**。BUG-08 把 `graph.invoke` 移到 worker 线程后，若不处理，`agent_node` 读到的 `model_config_id` 会是 `None`——等于静默丢掉请求级模型选择。

解法：`executor.submit(contextvars.copy_context().run, _run)`。`copy_context()` 在**调用线程**复制上下文，`ctx.run` 在 worker 线程执行。

**验证**：worker 线程内 `REQUESTED_MODEL_CONFIG_ID.get()` 读到 `'cfg-xyz'`（调用线程设置的值），调用结束后主线程值已还原为 `None`。

### 4. BUG-04 的游标设计

| 项 | 旧实现 | 新实现 |
|---|---|---|
| 游标 | `last_progress_len = len(progress)` | `last_seq`（来自 `progress_seq`，单调递增） |
| `progress` 数组 | 截断到 200 行，长度到上限后**不再增长** | 同（仍截断，避免 DB 膨胀） |
| 结果 | `progress[200:]` 恒为空 → **第 200 行后前端永久看不到进度** | `pending = seq - last_seq`；`pending <= len(progress)` 走增量，否则发 `progress_reset` |
| 实测 | 250 行只收到 200 行（丢 50 行） | 250 行全部收到、无重复 |

**为什么不能简单"不截断"**：批量导入 5000 个文件会产生 ~35000 行进度，JSON blob 约 3.5MB，而 SSE 每 0.5s 读一次整列——截断是必要的，问题只在游标。

**`progress_reset` 的语义**：服务端窗口已滚动、丢弃了客户端没见过的行，客户端应**替换**而非追加。高频轮询时 `pending` 恒为 1，不会触发 reset；只有客户端中途接入或断线重连时才会触发（实测 `pending=250, 窗口=200, dropped=50`）。

### 5. BUG-08 的已知局限

超时后 worker 线程**无法强制终止**（Python 线程不可强杀），它会继续运行到完成，并**继续占用本地 LLM 槽位**（BUG-05 的闸门）。日志已明确记录。

要彻底解决需要把 Agent 对话改为异步任务（`POST /agent/chat` 返回 task_id，复用 `TaskManager`），成本较高，留待后续评估。当前修复的价值是：**不再阻塞 FastAPI 请求线程**（`/health` 等端点保持响应）、**前端能拿到明确的 504 而不是无限等待**。

### 6. 验证结果

| 项目 | 结果 |
|---|---|
| 后端全量测试 | ✅ **493 passed**，72.96s |
| 前端 `vitest` | ✅ **9 passed**（2 个文件） |
| 前端 `tsc --noEmit` | ✅ **0 错误** |
| 生产数据 | ✅ **8 个文件 + `data/parsed/` 哈希与基线完全一致** |
| T2 功能验证 | ✅ **26/26 PASS** |
| AST 语法检查 | ✅ 8 个文件 0 错误 |

#### T2 验证明细（26 项）

| 类别 | 检查项 | 结果 |
|---|---|---|
| BUG-07 | 两线程并发读到各自 config_id（`cfg-a` / `cfg-b`） | ✅ 2/2 |
| BUG-07 | 主线程未被污染 / set 后可读 / reset 后还原 | ✅ 3/3 |
| BUG-06 | 云端配置抛 `AgentModelUnsupportedError`、错误含 provider | ✅ 2/2 |
| BUG-06 | 本地配置正常解析 / `None` 返回 None | ✅ 2/2 |
| BUG-08 | 超时返回 `success=False` / `timeout=True` / 含"超时" / 未等到 3s | ✅ 4/4 |
| BUG-08 | worker 线程读到调用线程的 ContextVar / 调用后已还原 | ✅ 2/2 |
| BUG-04 | `progress` 截断到 200 / `progress_seq` 记录 250 | ✅ 2/2 |
| BUG-04 | 新逻辑收到全部 250 行、无重复、首末行正确 | ✅ 4/4 |
| BUG-04 | 高频轮询不触发 reset / 中途接入触发 reset（dropped=50） | ✅ 2/2 |
| BUG-04 | 老库迁移补出 `progress_seq` / `started_at` / 默认值 0 | ✅ 3/3 |

**对照实验**：同一 250 行进度，旧的 `len(progress)` 游标只收到 200 行（丢失 50 行），新游标收到全部 250 行。

### 7. 剩余待办（迭代 3 结束时）

| 层级 | Bug | 说明 |
|---|---|---|
| **T3** | BUG-18 / 10 / 19 | Agent 失败响应契约、QA JSON 解析失败误报、工具 ok 判定 |
| **T4** | BUG-16 / 13 / 23 / 17 / 15 / 14 / 20 / 21 / 22 | 输入截断、embedding 守卫、跨论文引用、数值校验、意图可复现、chunk ID、同步导入、QAService 重建、duration 字段 |
| **T5** | 13 项 Low | 安全加固、死代码清理、连接泄漏等 |
| **T6** | POT-01~05、TBD-01~03 | 需先复现或授权 |

---

## 迭代 4：T3 + T4 全部（2026-12-04）

### 1. 修复范围（13 项）

| Bug | 严重程度 | 状态 |
|---|---|---|
| **BUG-18** Agent 失败响应契约不一致 | Medium | ✅ 已修复并验证 |
| **BUG-10** QA JSON 解析失败误报为"Ollama 无法连接" | Medium | ✅ 已修复并验证 |
| **BUG-19** 工具 ok 判定依赖中文前缀（**实际恒为 True**） | Medium | ✅ 已修复并验证 |
| **BUG-16** 长上下文静默截断 | Medium | ✅ 已修复并验证 |
| **BUG-13** `ingest_pdf` 绕过 embedding 守卫 | Medium | ✅ 已修复并验证 |
| **BUG-14** 两套 chunk ID 公式 | Medium | ✅ 已澄清（新旧写入路径公式一致） |
| **BUG-23** 跨论文引文重定位仍标为 `fact` | Medium | ✅ 已修复并验证 |
| **BUG-17** 引用数值校验误杀 | Medium | ⚠️ 部分修复（见 §5） |
| **BUG-15** 意图解析 run-to-run 不一致 | Medium | ✅ 已修复并验证 |
| **BUG-11** Memory SQLite 连接不关闭 | Medium | ✅ 已修复并验证 |
| **BUG-20** Agent 批量导入同步阻塞 | Medium | ✅ 已修复并验证 |
| **BUG-21** `rag_paper_qa` 每次重建 `QAService` | Medium | ✅ 已修复并验证 |
| **BUG-22** `get_task_status` 读不存在的 `duration` | Medium | ✅ 已修复并验证 |

### 2. 改动清单

| 文件 | 改动 | 对应 |
|---|---|---|
| `app/api/errors.py` | 新增 `ErrorCode.AGENT_FAILED`（→ 500） | BUG-18 |
| `app/api/routers/agent.py` | 失败改抛 `ApiError(AGENT_FAILED)`，走全局 handler 出标准信封 | BUG-18 |
| `frontend/src/api/client.ts` | HTTP 200 + `success=false` 时保留 `error_code`/`message`/`details` | BUG-18 |
| `app/assist/qa.py` | `Answer` 新增 `error_kind`（`model`/`parse`）与 `error_code` | BUG-10 |
| `app/api/services/api_service.py` | `qa` 按 `error_kind` 分流：parse → 502「输出格式异常」；model → `map_llm_error`；citations 透传 `note` | BUG-10、23 |
| `app/tools/paper_tools.py` | 新增 `TOOL_ERROR_PREFIX`；3 处真实失败加前缀；`import_local_folder_confirmed` 改异步任务；`_qa_service()` 单例；`_task_duration_seconds()` | BUG-19、20、21、22 |
| `app/api/services/agent_service.py` | 新增 `_tool_result_ok()` 显式前缀分类器 | BUG-19 |
| `app/llm/client.py` | 新增 `CHARS_PER_TOKEN`/`DEFAULT_CONTEXT_TOKENS`/`CONTEXT_GUARD_RATIO`；`context_budget`；`_guard_prompt_length()`；修正 num_ctx 文档 | BUG-16 |
| `app/analysis/paper_analyzer.py` | 新增 `MAX_CONTEXT_CHARS = 20000`，`default_context_chars()` 加上限钳制 | BUG-16 |
| `app/services/paper_ingestion_service.py` | `_write_vectors` 委托 `ChromaVectorIndex.add_chunks`（带 `guard_write`） | BUG-13、14 |
| `app/assist/citation.py` | `_relocate` 禁止跨论文；新增 `_STRUCTURAL_NUMBER_RE` 剔除定位性数字 | BUG-23、17 |
| `app/workflow/intent.py` | `merge_intent` 年份改规则优先 | BUG-15 |
| `app/memory/store.py` | `get_connection` 改 `@contextmanager` + `finally: close()` | BUG-11 |
| `tests/test_workflow.py` | 更新 1 处断言 + 新增 1 个测试（见 §6） | BUG-15 |

### 3. BUG-19 的实际严重程度高于审计描述

审计写的是"用中文前缀判断工具是否成功，其他失败措辞会误判为成功"。**实际情况更严重**：

`app/tools/paper_tools.py` 中**没有任何返回以"错误"开头**（唯一异常处理器返回 `f"查询任务失败：..."`），因此 `not content.startswith("错误")` **恒为 True**——所有工具结果（含真实失败）都被标为 `ok=True`，该字段完全无信号。

修复采用**显式前缀约定**而非措辞猜测：

| 内容 | ok | 理由 |
|---|---|---|
| `错误：分类失败：…` | ❌ False | 真实失败（项目约定前缀） |
| `Error: foo is not a valid tool` | ❌ False | LangGraph ToolNode 无效工具调用 |
| `Error executing tool 'x' …` | ❌ False | LangGraph 工具执行错误 |
| `文献库中没有符合条件的论文。` | ✅ True | 空结果，工具**成功执行** |
| `论文中未找到依据。` | ✅ True | 正常拒答，是 `rag_paper_qa` 的正确行为 |

### 4. BUG-14 的澄清

审计称"两套 chunk ID 公式并存"。实测**新旧两条写入路径的公式完全一致**：

- `PaperIngestionService._write_vectors`：`sha256(paper_id + str(page) + str(chunk_index) + text)`
- `ChromaVectorIndex.make_chunk_id`：`sha256(str(paper_id) + str(page) + str(chunk_index) + text)`

第三套公式（`app/rag/vector_store.py:make_chunk_id`，用 `source` 作种子）**只存在于已确认 0 外部引用的死代码里**。因此 BUG-13 委托 `add_chunks` 不会改变 ID 语义、不会产生重复向量；死代码清理留待 T5（BUG-38）。

### 5. BUG-17 只做了部分修复（诚实说明）

| 审计建议 | 状态 |
|---|---|
| ① 排除章节号/页码模式 | ✅ 已实现（`_STRUCTURAL_NUMBER_RE`，同时作用于 claim 与 quote 两侧，保持对称） |
| ② 数值需在相同上下文出现（前后 10 字符有公共词） | ❌ **未实现**——复杂度与误判风险高 |
| ③ 误杀时降级为 `inference` 而非直接拒答 | ❌ **未实现**——会改变 `validate_claims` 的核心契约（当前是整条 reject） |

**残留问题**：claim "使用 50 层" vs quote "ResNet-50" 仍会通过校验（误放行）。这是 ② 才能解决的问题。

**为什么没有把 `-` 加进 `_NUMBER` 的 lookbehind**：那会把"ResNet-50"的误放行变成误杀——claim 侧 "50 层"（无连字符）会被提取，quote 侧 "ResNet-50"（有连字符）不提取，导致合法结论被拒。**用误杀换误放行不是改进。**

### 6. 测试契约变更（BUG-15）

`tests/test_workflow.py::test_model_output_is_validated_field_by_field` 原本断言 `notes` 含"倒置"。规则优先后，模型给的倒置年份被整体忽略，不再产生该提示。

**处理方式**：不削弱修复，而是**迁移覆盖**——
- 原测试改断言 `规则解析为准`（年份结果 `(2023, 2026)` 本来就仍通过）；
- **新增** `test_model_inverted_year_is_swapped_when_rule_has_no_year`：用无年份线索的查询（规则解析不出年份）验证倒置检测仍然生效。

全量测试从 493 增至 **494**。

### 7. 验证结果

| 项目 | 结果 |
|---|---|
| 后端全量测试 | ✅ **494 passed**，60.25s |
| 前端 `tsc --noEmit` | ✅ **0 错误** |
| 前端 `vitest` | ✅ **9 passed** |
| 生产数据 | ✅ **8 个文件 + `data/parsed/` 哈希与基线完全一致** |
| T3+T4 功能验证 | ✅ **57/57 PASS** |
| AST 语法检查 | ✅ 11 个文件 0 错误 |

#### 验证明细要点

| Bug | 关键验证 | 结果 |
|---|---|---|
| BUG-18 | `AGENT_FAILED` → 500 | ✅ |
| BUG-10 | parse → 502；model 超时 → `MODEL_TIMEOUT`/504；**对照**：旧逻辑把 parse 报成 503 | ✅ 5/5 |
| BUG-19 | 3 类失败判 False、4 类成功判 True；**对照**：旧逻辑对真实失败也返回 ok | ✅ 8/8 |
| BUG-16 | 20k 字符通过、64k 抛 `BAD_REQUEST`；预算可用环境变量调到 16384；分析上下文钳到 20000 | ✅ 8/8 |
| BUG-17 | 「第 3 节」/「p8」/「Figure 2」不被当数值；编造的 38.4 仍被拦截 | ✅ 5/5 |
| BUG-23 | 跨论文重定位返回 `None`；同论文重定位仍可用 | ✅ 3/3 |
| BUG-15 | 规则 2024 覆盖模型 2023；规则无年份时用模型值；差异记入 notes | ✅ 6/6 |
| BUG-22 | 90.0s 正常计算；未完成/非法格式返回 `None` | ✅ 3/3 |
| BUG-11 | 写入后能读回；**Windows 下文件可删除**（证明连接已关闭） | ✅ 2/2 |
| BUG-21 | 两次调用返回同一实例 | ✅ 2/2 |
| BUG-13 | 不再调 `vector_store.add_texts`、不再自行算 chunk_id、已委托 `add_chunks` | ✅ 4/4 |

### 8. 剩余待办

| 层级 | Bug | 说明 |
|---|---|---|
| **T5** | 13 项 Low | 安全加固（BUG-31/36/37，需用户确认）、死代码清理（BUG-38/40，1,925 行）、前端展示（BUG-34/35）、其余 |
| **T6** | POT-01~05、TBD-01~03 | 需先复现或授权 |
| **未完成** | BUG-17 的 ②③ | 数值上下文一致性校验、误杀降级为 inference |

**T1~T4 层已全部完成**（41 个确认 Bug 中的 28 个）。

---

## 迭代 5：T5 + T6 + BUG-17 剩余（2026-12-04）

> 详细改动与实证见 `reports/DEVELOPMENT_STATUS.md` §2。本节只做索引，避免两份文档漂移。

### 1. 修复范围（16 项）

| 层级 | 项 | 结果 |
|---|---|---|
| T5 安全 | BUG-31（usage/preflight 补鉴权）、BUG-36（DNS 解析后私网判定）、BUG-37（`PAPERFLOW_IMPORT_ROOTS` 白名单，默认不限制） | ✅ |
| T5 死代码 | BUG-38/40：实测删 **17 个文件 / 1,605 行**（审计的 19 个/1,925 行中有 2 个仍有引用，未删） | ✅ |
| T5 前端 | BUG-34（结构化字段 4→10 + 证据引文）、BUG-35（长期记忆列表/删除页面） | ✅ |
| T5 其余 | BUG-25/26/27/28/30/32/33 | ✅ |
| T6 | POT-01（搜索 deadline）、POT-02（schema 守卫）、POT-03（中断 ingest 回收）、POT-05（evidence 复制）、POT-04（误报） | ✅ 代码层 |
| T6 | TBD-01（静态）、TBD-02（静态，零运行验证）、TBD-03（CLI-only 确认） | ⚠️ 见 §2 |
| BUG-17 | ② 对称剔除标识符内数字；③ 数值不匹配降级为 `inference` | ✅ |

### 2. 迭代 5 交付时的诚实边界

| 项 | 状态 |
|---|---|
| TBD-02 云端适配器 | **零运行验证**（约束禁止云端调用）→ 不可视为可用能力 |
| TBD-01 pipeline resume | 仅静态审查 → **迭代 6 已补运行时契约测试**（见下） |
| POT-01/02/03 | 代码层修复 + 回归通过，**未做并发/崩溃注入压测** |

---

## 迭代 6：P1/P2 功能缺口（2026-12-04）

### 1. 修复范围

| 缺口 | 优先级 | 处理 |
|---|---|---|
| **GAP-17** Agent 长会话上下文无限累积 | P1 | 新增会话历史预算：每轮只把预算内最近消息送给模型；超长单条消息折叠；裁剪事实写进系统提示；裁完仍超预算则明确报错 |
| **GAP-27** 任务 `errors[]` 未在 UI 展示 | P2 | `TaskDetailDrawer` 合并 SSE 与详情接口的 errors，按 `code + message` 去重后结构化渲染（code 标签 + message + 附加字段） |
| **GAP-28** 无耗时预期 | P2 | 未结束任务显示预期耗时；数字只取实测值（分析 60–90s、pipeline 85s、索引 6s），未实测的类型只给定性说明 |
| **GAP-32** `resumable` 无 UI 说明 | P2 | 失败且可恢复时显示说明 Alert + 「从断点恢复」按钮 |
| **GAP-31** 业务库无迁移版本管理 | P2 | 新增 `schema_meta` 版本表与 `apply_migrations`；接入唯一有真实 ALTER 迁移的 `TaskStore` |
| **TBD-01** pipeline resume 运行时验证 | 遗留 | 用临时库构造真实失败/取消任务，验证 `thread_id` 沿用、`resume_of` 记录、runner_factory 收到原任务行 |

### 2. 改动清单

| 文件 | 改动 | 对应 |
|---|---|---|
| `app/graph/agent_nodes.py` | 新增 `history_budget_chars` / `trim_history` / `_shrink_message` / `_guard_prompt_size` / `AgentContextOverflowError`；`agent_node` 改为发送裁剪后的历史 | GAP-17 |
| `app/api/services/agent_service.py` | 捕获 `AgentContextOverflowError`，返回可操作建议（不加异常类名前缀） | GAP-17 |
| `app/core/schema_version.py`（**新建**） | `schema_meta` 表 + `apply_migrations`（按版本升序、失败不前进版本） | GAP-31 |
| `app/api/task_store.py` | `_migrate` 改用版本化迁移；`TASK_SCHEMA_VERSION` 由迁移表推导 | GAP-31 |
| `frontend/src/lib/taskHints.ts`（**新建**） | 耗时预期表 + `taskErrorItems` / `mergeTaskErrors` | GAP-27/28 |
| `frontend/src/components/TaskDetailDrawer.tsx` | 耗时预期 Alert、结构化错误列表、可恢复说明 + 恢复按钮 | GAP-27/28/32 |
| `tests/test_agent_history.py`（**新建**） | 12 个测试：预算计算、裁剪顺序、tool 配对、折叠不改原对象、系统提示说明、溢出报错 | GAP-17 |
| `tests/test_task_resume.py`（**新建**） | 5 个测试：失败/取消任务可恢复、thread_id 沿用、非 pipeline/已完成拒绝恢复 | TBD-01 |
| `tests/test_schema_version.py`（**新建**） | 8 个测试：迁移顺序、只执行一次、失败不前进、TaskStore 版本记录与幂等重开 | GAP-31 |
| `frontend/src/lib/taskHints.test.ts`（**新建**） | 7 个测试 | GAP-27/28 |
| `.env.example` | 新增 `PAPERFLOW_AGENT_HISTORY_CHARS` / `PAPERFLOW_AGENT_MESSAGE_CHARS` 说明 | GAP-17 |

### 3. 关键设计取舍

**GAP-17 只裁剪 prompt，不改 checkpoint。** 历史仍完整落盘（可追溯、前端仍能看到全部步骤），
模型看不到的旧消息会在系统提示里显式说明「较早的 N 条消息已省略」。理由：LangGraph 的
checkpoint 是 append-only 的，改写它需要 `update_state` 且容易与并发写冲突；而磁盘增长
（每轮约 1–10KB）远未到需要压缩的量级。

**裁剪必须保持 tool_call / tool_result 配对。** 孤立的 `ToolMessage` 会让 Ollama 直接返回
400。实现上从最旧端丢弃后，若首条是 `ToolMessage` 则继续丢弃，直到不是工具消息。

**折叠不修改原消息对象。** `_shrink_message` 用 `model_copy` 返回新对象，checkpoint 里的
原文保持不变——否则"折叠"会变成不可逆的历史改写。

**耗时预期不编造数字。** 只写有实测依据的三种（分析、pipeline、索引），其余类型给
「取决于什么」的定性说明。给用户一个错误的精确秒数，比给一个诚实的范围更糟。

### 4. 验证结果

| 项目 | 结果 |
|---|---|
| 后端全量测试 | ✅ **522 passed**（迭代 5 基线 497 → +25） |
| 新增测试 | ✅ `test_agent_history.py` 12 / `test_task_resume.py` 5 / `test_schema_version.py` 8 |
| 前端 `tsc --noEmit` | ✅ 0 错误 |
| 前端 `vitest` | ✅ **16 passed**（9 → +7） |
| 生产数据 | ✅ 未新增向量（Chroma count 527 前后一致）；测试全程使用临时库 |

### 5. 未完成 / 仍需授权

| 项 | 原因 |
|---|---|
| TBD-02 云端适配器运行验证 | 需用户授权调用云端 API（产生费用） |
| 并发 / OOM 压测 | 需高并发场景，可能影响本机正在运行的服务 |
| checkpoint 物理压缩 | 当前只裁剪 prompt；如单会话超过数万轮再考虑 `update_state` 重写 |

---

## 迭代 7：运行时验证（2026-12-04）

> 迭代 5/6 遗留的两项"未验证"在本轮关闭：pipeline resume 的 checkpoint 回放、并发/OOM 压测。
> 详细报告：`reports/RESUME_E2E_VERIFICATION.md`、`reports/CONCURRENCY_STRESS.md`。

### 1. TBD-01：进程崩溃后的 checkpoint 回放（PASS）

**做法**：`tools/verify_resume_e2e.py` 启动两个独立进程，共用同一个临时库
（registry / PDF / parsed / Chroma / checkpoint 全部隔离）：

1. 崩溃进程：真实检索 → 真实下载 → 真实 Qwen3:4B 分析，在 `classify_papers`
   入口 `os._exit(9)`；
2. 恢复进程：同一 `thread_id` 调 `graph.invoke(None)`。

**结果**：

| 节点 | 崩溃进程 | 恢复进程 |
|---|---|---|
| `parse_query` / `search_papers` / `download_papers` / `analyze_papers` | 各 1 | **各 0** |
| `classify_papers` | 1（进入即崩溃） | 1 |
| `save_to_library` / `generate_summary` | 0 | 各 1 |

- 恢复前 `next=['classify_papers']`，恢复后 `next=[]`；
- 恢复耗时 9.9s vs 全流程 45.7s；最终 1 篇分类入库，7 个阶段全部 `ok`；
- 生产 Chroma 条目数 527 前后一致（未触碰生产数据）。

**为什么这算证明**：恢复进程是全新进程，若 checkpoint 未生效，
`parse_query` / `search_papers` 必然重跑；实测为 0。

### 2. 并发 / 显存压测（PASS）

`tools/stress_concurrency.py`：

| 场景 | 结果 |
|---|---|
| 12 个并发 LLM 请求 | `max_active=1`、GPU 峰值 5170/6144 MiB（84.1%）、0 失败；完成时间呈等差数列（排队串行） |
| 8 线程 × 3 轮并发初始化同一个库（96 次） | 修复后 0 错误 |
| 8 个并发任务提交 | 8/8 completed，进度行完整；`queue_max=2` 时 4 次返回 `TASK_QUEUE_FULL` |

### 3. 压测新发现并修复：BUG-42 并发首次建库失败

| 项 | 内容 |
|---|---|
| 现象 | 8 线程并发首次初始化同一个库，必现 1 次 `sqlite3.OperationalError: attempt to write a readonly database` |
| 根因 | 4 个 store 并发执行 DDL；`PRAGMA journal_mode=WAL` 需要短暂排他锁，并发下返回 `SQLITE_BUSY` 变体；原兜底 `PRAGMA journal_mode=DELETE` 本身也可能失败并冒泡 |
| 影响 | 全新部署（空库）时，两个 pipeline 任务同时启动有小概率失败；库建好后不再触发 |
| 修复 | `app/core/schema_guard.py` 新增 `serialized_init`（按库路径加锁）；`PaperRegistry` / `AnalysisStore` / `ClassificationStore` / `DownloadManager` 的 `initialize()` 改为"加锁 → 锁内二次检查 → DDL"；WAL 兜底再包一层 `try` |
| 回归 | `tests/test_schema_concurrency.py`（8 线程 + Barrier 同时进入） |

### 4. 改动清单

| 文件 | 改动 | 对应 |
|---|---|---|
| `tools/verify_resume_e2e.py`（**新建**） | 两阶段崩溃/恢复验证脚本 | TBD-01 |
| `tools/stress_concurrency.py`（**新建**） | LLM 闸门 + store 并发 + 任务并发压测 | 并发验证 |
| `app/core/schema_guard.py` | 新增 `init_lock` / `serialized_init` | BUG-42 |
| `data/database/paper_registry.py` | `initialize` 串行化；WAL 兜底不再冒泡 | BUG-42 |
| `app/analysis/store.py` / `app/classification/store.py` / `app/download/download_manager.py` | `initialize` 串行化 | BUG-42 |
| `tests/test_schema_concurrency.py`（**新建**） | 并发建库回归（2 个测试） | BUG-42 |

### 5. 验证结果

| 项目 | 结果 |
|---|---|
| 后端全量测试 | ✅ **524 passed**（迭代 6 基线 522 → +2） |
| resume 端到端 | ✅ PASS（真实 LLM + `os._exit` + 同 thread_id 恢复） |
| 并发/显存压测 | ✅ PASS（12 请求串行、峰值 84.1%、0 失败） |
| 生产数据 | ✅ Chroma 527 前后一致；用量/事件日志已重定向到临时目录 |

### 6. 仍未验证

| 项 | 原因 |
|---|---|
| TBD-02 云端适配器 | 需授权调用第三方 API（产生费用） |
| 真实断电/蓝屏 | 注入式 `os._exit` 不覆盖磁盘缓存丢失；需物理环境 |
| 多 worker 跨进程闸门 | 当前信号量是进程内的，代码注释已声明 |

---

## 迭代 8：SCI 分区识别（2026-12-05）

用户提供 `JCR2025-UTF8.csv`（22,643 行）与 `FQBJCR2025-UTF8.csv`（21,772 行），
要求论文能同时显示 CCF 等级与 SCI 几区。

| 项 | 内容 |
|---|---|
| 数据 | `tools/build_sci_catalog.py` 校验表头/行数 → 复制入库 `resources/sci/` → 生成含 SHA256 的 `sci_catalog_2025.json` |
| 引擎 | `app/discovery/sci.py`：ISSN 优先 → 期刊名精确 → 名称包含（精度≥0.6）；JCR/中科院分开报；多类别取最优 Q 不算歧义；会议论文 NOT_LISTED |
| 接入 | `/api/v1/sci/catalog|check|paper/{id}`；详情/列表带 `ranking`；`papers` 表补 `publication/issn/eissn`；Agent 新增 `check_sci_quartile` |
| 前端 | 列表「分区」列、详情徽标 + Tooltip 证据、编辑弹窗补录出处 |
| 验证 | `tests/test_sci.py` 18 passed / 1 skipped；全量 542 passed；前端 tsc 0 错误 / vitest 16 passed |

详见 `reports/SCI_RANKING_FEATURE.md`。

---

## 迭代 9：数据源与 CCF 目录修复（2026-12-05）

### 1. Semantic Scholar HTTP 429

**现象**：检索返回"部分数据源失败：Semantic Scholar HTTP429"。

**根因（实测）**：
- 本机无 `S2_API_KEY`，匿名请求 `api.semanticscholar.org/graph/v1/paper/search`
  立即返回 HTTP 429，body 为 `Too Many Requests ... apply for a key`；
- 响应**没有 `Retry-After` 头**，代码原有的 3 次指数退避全部空转，每次检索白等约 8s；
- `allow_s2_anonymous` 字段此前**没有从环境变量读取**，无法通过配置关闭匿名访问。

**修复**：
- `DiscoveryConfig.from_env()` 读取 `PAPERFLOW_ALLOW_S2_ANONYMOUS`，默认 **False**；
- `SearchService._build_clients()` 在无 Key 且未显式开启时**直接跳过** S2，并在 notes 里给出
  "配置 S2_API_KEY 或设 PAPERFLOW_ALLOW_S2_ANONYMOUS=1"的提示；
- 有 Key 时自动启用（开关失效）；显式置 1 才允许匿名（仍可能 429）。
- `.env.example` 补充说明。

**验证**：`/api/v1/search` 的 `warnings=[]`，`elapsed_sources` 只剩 openalex/arxiv/crossref；
`tests/test_s2_anonymous.py` 3 passed。

### 2. CCF 目录改为用户提供的第七版（2026）

**核对结果**：用户给的 PDF 与项目 `backups/ccf/ccf-7th.pdf` 的 **SHA256 完全相同**
（`271b630b…`），即 `resources/ccf/ccf_catalog_2026.json` 已由该文件生成。
问题不在数据，而在 `catalog_for_year()` 把 2025 年论文绑到了 `CCF-2022`。

**修复**：
- `app/discovery/ccf.py` 新增 `PAPERFLOW_CCF_CATALOG_POLICY`（默认 `latest`）：
  `catalog_for_year()` 一律返回现行 `CCF-2026`；
- `evaluate_paper()` 结果新增 `catalog_policy` / `year_basis`；非 2026 年份的论文在
  `match_note` 里追加"按现行目录 CCF-2026 判定，非发表当年版本"；
- `by-year` 可恢复旧行为（2019/2022/2026 按发表年份绑定）。

**验证**：`/api/v1/ccf/catalog` → `current=CCF-2026, policy=latest`；
`/api/v1/search` 候选的 `ccf.catalog_version` 全为 `CCF-2026`，`warnings=[]`；
`tests/test_ccf.py` 20 passed（含新策略测试）。

### 3. 验证结果

| 项目 | 结果 |
|---|---|
| 后端全量 | ✅ **546 passed / 1 skipped**（迭代 8 基线 542 → +4） |
| 新增测试 | `tests/test_s2_anonymous.py` 3 / `tests/test_ccf.py` 新增 1 条策略测试 |
| 线上检索 | ✅ 无 S2 失败告警，3 个可用源正常返回 |
| 线上 CCF | ✅ 全部候选统一 CCF-2026 |

---

## 迭代 10：向量库 HNSW 加载失败（2026-12-06）

**现象**：RAG 问答对全部论文返回「检索失败：Error loading hnsw index」，
但 `/health` 仍为 ok、Dashboard 仍显示「已索引 11 篇」。

**错误判断（记录在案）**：最初看到 `link_lists.bin` 为 0 字节、
`index_metadata.pickle` 与 SQLite 行数不一致，判断为"索引半写入"。
按此重建后，脚本内查询成功但**新进程仍失败**——脚本内走的是内存 HNSW，
不能证明磁盘可用。

**真正根因**：Chroma 1.5.9 的 Rust HNSW 段**无法从非 ASCII 路径加载**。
同一份数据：

| 路径 | count() |
|---|---|
| `D:/pf-ascii-test` | ✅ 1437 |
| `D:/学习/pf-cn-test` | ❌ Error loading hnsw index |

项目在 `D:/学习/PapperFlow`，默认 `data/chroma` 含中文，所以每次打开都失败。

**修复**：
- 新增 `app/core/paths.py`：`PAPERFLOW_CHROMA_DIR` 优先；默认 `data/chroma`，
  非 ASCII 时落到 `%LOCALAPPDATA%/PaperFlow/chroma`；
- 三个模块的 `CHROMA_DIR` 统一引用该解析器；
- 新增 `tools/migrate_chroma_dir.py`（复制 + count + 真实查询校验，源目录保留）；
- `/health` 增加 `vector_store` 探活（真读 count，失败则 `degraded`）；
- **顺带修复**：`ChromaVectorIndex.search(paper_ids=...)` 把范围下推到
  `where={"paper_id": {"$in": ...}}`。原实现先取全库 top-k 再内存过滤，
  实测中文问句的目标论文不在前 12，导致误报"未找到依据"；
- `tests/conftest.py` 隔离 `CHROMA_DIR` 与 `_STORE` 单例。

**验证**：迁移后 1437 条向量；`/health` 报 `vector_store.ok`；
QA `answerable=true`（6 证据 / 4 引用 / 8.95s）；后端 **553 passed / 1 skipped**。
复盘详见 `reports/VECTOR_INDEX_INCIDENT.md`。

---

## 迭代 11：LLM 期刊抽取 + 年限预设（2026-12-06）

**需求**：让 LLM 识别检索到论文的期刊；年限选择更易用。用户明确选择"只从原文抽取，
不允许推断"，以及"预设快捷 + 自定义年份"。

**实现**：
- `app/discovery/venue_extractor.py`（新）：
  - 只处理 `publication` 为空的候选，最多 10 条，批量一次 LLM 调用；
  - prompt 明确禁止根据内容猜期刊；
  - **证据校验三重防线**：evidence 必须是输入文本子串、venue 必须出现在 evidence 中、
    不能把论文标题当期刊；模型带 `[venue_hint]` 前缀时自动剥离；
  - 结果进程内缓存（256 条），失败静默，已有发表信息不覆盖。
- `app/api/services/api_service.py`：抽取后回填 `publication` /
  `venue_source` / `venue_evidence` / `venue_evidence_field`，并重新做 CCF + SCI 判定；
  `warnings` 里报告抽取条数，可追溯。
- 前端 `Discovery.tsx`：发表年份预设（不限/近1/3/5年/自定义），选预设自动填起止年；
  结果里期刊名标注「LLM 抽取」并附原文证据 Tooltip，增加 CCF/JCR/中科院徽标。

**验证**：
- arXiv 源实测（`vision language model alignment`, 2025-2026）：
  6 条候选中 2 条经 LLM 抽取（BMVC 2026、NeurIPS 2025），证据均为原文 venue_hint；
  抽取后 CCF 判定分别为 CCF-C / CCF-A（此前为 UNKNOWN）。
- 年份筛选实测：请求 2024-2026，返回年份仅 2024/2026。
- 后端 **569 passed / 1 skipped / 3 subtests**（新增 8 项抽取测试）；前端 tsc 0 错误。
