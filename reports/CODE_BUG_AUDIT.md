# PaperFlow 代码 Bug 与稳定性审计报告

**审计日期**：2026-12-04
**审计范围**：`app/`（36,867 行）+ `data/database/` + `frontend/src/`（6,527 行）+ `tests/`（7,835 行）
**审计性质**：只读。**只发现、记录、验证 Bug，不修复 Bug。**

---

## 一、Bug 总体统计

### 1.1 按严重程度分布

| 严重程度 | 数量 | 定义 | 编号 |
|---|---|---|---|
| **Critical** | **0** | 数据丢失、敏感信息泄露、任意代码执行、核心不可用 | — |
| **High** | **9** | 核心功能崩溃、数据一致性严重破坏、任务错误执行 | BUG-01 ~ BUG-09 |
| **Medium** | **17** | 特定条件下功能失败、结果不正确、任务无法恢复 | BUG-10 ~ BUG-26 |
| **Low** | **15** | 局部体验、边界条件、非核心功能 | BUG-27 ~ BUG-41 |
| **合计** | **41** | | |

### 1.2 按证据等级分布

| 证据等级 | 数量 | 说明 |
|---|---|---|
| **已确认 Bug** | **33** | 有代码证据或可重复的测试结果 |
| **高风险潜在 Bug** | **5** | 逻辑存在明确风险，但未安全复现 |
| **待验证问题** | **3** | 需特定环境、数据或模型运行才能判断 |
| **误报/非 Bug** | **6** | 经检查排除的问题（见 §6） |

### 1.3 按模块分布

| 模块 | High | Medium | Low | 合计 |
|---|---|---|---|---|
| Agent（`app/graph` + `app/tools` + `agent_service`） | 6 | 4 | 2 | 12 |
| RAG/分析（`app/assist` + `app/analysis`） | 1 | 4 | 1 | 6 |
| 任务管理（`app/api/task_*` + `routers/tasks`） | 1 | 2 | 3 | 6 |
| LLM 层（`app/llm`） | 0 | 1 | 2 | 3 |
| Memory（`app/memory`） | 0 | 2 | 1 | 3 |
| 入库/文献库（`app/services` + `app/library`） | 0 | 2 | 1 | 3 |
| API 层（`app/api` 其他） | 0 | 1 | 2 | 3 |
| 前端（`frontend/src`） | 0 | 1 | 2 | 3 |
| 测试（`tests/`） | 0 | 1 | 0 | 1 |
| 安全 | 0 | 0 | 2 | 2 |

**分布特征**：**Agent 层占 High 级 Bug 的 67%（6/9）**，是当前最不稳定的模块。

---

## 二、已确认 Bug（High）

### BUG-01｜Agent 记忆保存失败摧毁整轮对话结果

| 项 | 内容 |
|---|---|
| **严重程度** | High |
| **分类** | Agent / 异常处理 |
| **文件路径** | `app/graph/agent_nodes.py:145-156`（`memory_save_node`）<br>`app/memory/manager.py:165`（`llm.invoke`）<br>`app/api/services/agent_service.py:91-97` |
| **问题原因** | `memory_save_node` 调用 `extract_and_update_memories(user_message)`，后者内部 `response = llm.invoke(prompt)`（`manager.py:165`）**无 try/except**。`memory_save_node` 本身也无异常保护。异常沿 LangGraph 向上传播到 `agent_service.chat` 的 `except Exception`（`agent_service.py:91`），返回 `{"success": False, "steps": []}` —— **`steps` 被硬编码为空列表，丢弃已成功的工具调用轨迹** |
| **触发条件** | ① Ollama 服务不可用或超时；② `nomic-embed-text` 未拉取（`embed_text` 在 `manager.py:193/214` 调用）；③ 记忆抽取的 LLM 调用失败；④ `agent_memory.sqlite` 被锁定 |
| **实际影响** | 用户看到"Agent 执行失败"，但工具**其实已经执行完毕**（可能已下载论文、已修改元数据、已重建索引）。用户既看不到成功的结果，也不知道哪些副作用已经发生，可能重复提交 |
| **验证方法** | 静态代码路径确认（异常传播链完整）；本次未动态复现（需在 Agent 对话中制造 Ollama 失败，会消耗 GPU 且可能留下副作用） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 95%） |
| **最小修复建议** | ① `memory_save_node` 包裹 `try/except Exception`，失败仅 `logger.warning`，返回 `{}`；② `agent_service.chat` 异常分支保留异常前已收集的 `steps`（需在 `try` 外初始化 `steps` 并在 `finally` 填充）；③ `extract_and_update_memories` 内部 `llm.invoke` 加异常捕获 |
| **修复后验收标准** | 断开 Ollama 后发起 Agent 对话：工具调用正常执行并返回结果，`steps` 完整，`success=True`，日志有 memory 失败告警 |

---

### BUG-02｜页码纠正在核验中完成但未持久化，错误页码传播到下游

| 项 | 内容 |
|---|---|
| **严重程度** | High |
| **分类** | 数据一致性 / 引用真实性 |
| **文件路径** | `app/analysis/analysis_service.py:263-273`（`EvidenceCheck.matched_page`）<br>`app/analysis/analysis_service.py:279-282`（`verified` 回填）<br>`app/analysis/store.py:206`（`save_analysis` 存 `model_dump()`）<br>`app/assist/citation.py:389`（`citations_from_analysis_field` 用 `evidence.page or default_page`） |
| **问题原因** | `verify_evidence` 在 `locate()` 中找到引文的真实页码并记入 `EvidenceCheck.matched_page`（`analysis_service.py:263`），但**只回填 `analysis_field.verified`**（第 282 行），**从不修改 `analysis_field.pages` 与 `evidence.page`**。`save_analysis` 保存 `json.dumps(analysis.model_dump())`，其中 `pages` 仍是模型标注的错误值。`EvidenceCheck` 对象只存在于 `AnalysisOutcome.checks`（内存），从不落库 |
| **触发条件** | 任何模型标注页码错误的分析（**实测普遍发生**） |
| **实际影响** | **生产库实证**：3 篇论文所有带证据的字段均为 `pages=[1]` + `verified=True`，且 `evidence.page` **全部为 `None`**（模型把页码写在字段级，不写在证据级）。<br>**影响范围（2026-12-04 修复后实测修正）**：对 3 篇论文执行 `reverify`（22 条核验全部通过），**只有 2 个字段的页码需要纠正**——`P-d87d482d5ae7.research_motivation`（p1→p2）、`P-de24ede0f541.contributions`（p1→p2）。其余 20 条引文确实位于第 1 页（摘要/引言），模型标注是对的。<br>**审计原判"实际在 p3-p8"是错误的**：该判断基于"模型常标 p1"的先验推断，未逐条核验。真实错误率是 2/22（9%），不是"几乎全部"。<br>缺陷本身仍然成立且已修复：`verify_evidence` 算出的 `matched_page` 被丢弃，`evidence.page` 恒为 `None`，导致下游 `citations_from_analysis_field` 只能用 `evidence.page or default_page` 回退到字段级页码。错误页码传播到：① 详情页 UI；② 深度阅读；③ 多论文比较；④ `verified=True` 让用户信任错误页码 |
| **验证方法** | ✅ **已复现**：调用项目 `verify_evidence` 得到 `matched_page=2`（`cited_page=1`），再检查生产库 `paper_analysis.analysis_json` 确认 `pages=[1]` 未被修正。<br>✅ **修复后复验**：对 3 篇论文执行 `reverify`，确认 `evidence.page` 由 `None` 变为真实页码、`model_cited_pages` 保留模型原始标注 |
| **是否已复现** | ✅ **是**（静态 + 生产数据 + 实测三重确认）；**影响范围已于修复后修正** |
| **最小修复建议** | `verify_evidence` 在 `locate()` 返回 `matched_page` 后，**同步回写** `analysis_field.pages`（用 `matched_page` 替换 `cited_page`）与对应 `evidence.page`；`_apply_verification` 结束后调用。需保留"模型原始标注"作为审计字段（如 `model_cited_pages`） |
| **修复后验收标准** | ~~对 Attention 论文重新分析后：`methodology.pages` ∈ [3,5]、`experimental_results.pages` ∈ [7,9]~~ ← **该预期是错的**，实测这两个字段的引文确实在 p1。<br>**修正后的验收标准**：① 生产库 `analysis_json` 的 `pages` 与 `EvidenceCheck.matched_page` 一致；② `evidence.page` 非 `None` 且等于命中页；③ `model_cited_pages` 保留模型原始标注；④ `reverify` 幂等（二次核验不覆盖 `model_cited_pages`）；⑤ 深度阅读的引用页码与 PDF 实际页码一致。<br>✅ **已全部通过**（见 `BUG_FIX_RECORD.md`） |

---

### BUG-03｜Agent 工具创建第二个 PaperFlowApi 单例，污染任务状态

| 项 | 内容 |
|---|---|
| **严重程度** | High |
| **分类** | 架构 / 数据一致性 |
| **文件路径** | `app/tools/paper_tools.py:571-583`（`_api_service`）<br>`app/api/dependencies.py:12-22`（`_api` 单例）<br>`app/api/task_manager.py:343-348`（`recover_interrupted`）<br>`app/api/task_store.py:298-319`（`mark_interrupted_on_startup`） |
| **问题原因** | `paper_tools._api_service()` 在 Agent 工具被调用时自建 `PaperFlowApi(ApiSettings.from_env())` 并 `initialize()`，与 `app.api.dependencies._api`（FastAPI lifespan 创建）**是两个独立实例**。两者共用同一个 `task_db`（`data/api/api_tasks.sqlite`，`config.py:44` 默认路径），但各有独立的 `TaskManager`（独立 `_futures` / `_cancel_events` / `ThreadPoolExecutor`）。第二个实例的 `initialize()` 调用 `task_manager.recover_interrupted()` → `mark_interrupted_on_startup()` → **`UPDATE api_tasks SET status='failed' WHERE status IN ('pending','running')`** |
| **触发条件** | FastAPI 已启动（lifespan 已建 `_api`），用户通过 Agent 对话触发 `search_papers_online` / `download_selected_papers` / `get_task_status`（这 3 个工具都调 `_api_service()`） |
| **实际影响** | ① **误杀运行中任务**：第二个实例启动时把第一个实例正在跑的 pipeline/download 任务标记为 `failed`（前端显示失败，但后台仍在执行，可能产生重复下载/重复入库）；② **Agent 创建的任务无法取消**：`dependencies._api.task_manager.cancel()` 查 `_cancel_events.get(task_id)` 返回 None → 抛 `TASK_NOT_CANCELLABLE`；③ 两套 `ThreadPoolExecutor` 使 `task_workers=2` 的并发上限失效（实际可达 4）；④ 重复构建 9 个 Service（含 Chroma 客户端）浪费显存与连接 |
| **验证方法** | 静态代码确认（两个独立实例 + 同一 `task_db` 路径 + `recover_interrupted` 的 UPDATE 语句）。本次未动态复现（会修改生产 `api_tasks.sqlite`，违反只读约束） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 90%） |
| **最小修复建议** | `paper_tools._api_service()` 改为：<br>`from app.api.dependencies import get_state`<br>`return get_state()`<br>删除 `_API_SERVICE` 全局变量。若工具需在无 FastAPI 上下文运行（如 CLI），保留 fallback 但加显式参数 |
| **修复后验收标准** | FastAPI 启动后发起 Agent 对话触发 `search_papers_online`：进程内只有 1 个 `PaperFlowApi` 实例；后台 pipeline 任务状态不变；Agent 创建的任务可通过 `/tasks/{id}/cancel` 取消 |

---

### BUG-04｜SSE 进度游标在 progress 截断后失效，长任务进度永久丢失

| 项 | 内容 |
|---|---|
| **严重程度** | High |
| **分类** | 任务管理 / SSE |
| **文件路径** | `app/api/task_store.py:250-254`（`current[-progress_limit:]`）<br>`app/api/routers/tasks.py:88-97`（`last_progress_len` 游标） |
| **问题原因** | `TaskStore.update` 的 `append_progress` 把 progress 数组截断到最近 200 行：`values.append(json.dumps(current[-progress_limit:]))`（`progress_limit` 默认 200）。`task_events` 的 SSE 生成器用 `last_progress_len` 作游标：`new_lines = progress[last_progress_len:]`，`last_progress_len = len(progress)`。当 progress 达到 200 行后，数组长度**不再增长**（始终 200），而 `last_progress_len` 已等于 200，导致 `progress[200:]` **恒为空列表** |
| **触发条件** | 任务 emit 超过 200 条进度行。**pipeline 任务 limit=100 时约 700 行**（download 200 + analyze 200 + classify 200 + save 100）；批量导入 500 个文件远超此数 |
| **实际影响** | 前端在第 200 行后**完全看不到任何进度**，直到任务结束。用户在最耗时的阶段（分析/分类）看到进度静止，误以为卡死 |
| **验证方法** | 静态代码确认（截断逻辑 + 游标逻辑矛盾）。未动态复现（需运行长任务） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 95%） |
| **最小修复建议** | 方案 A（推荐）：`progress` 改为带单调递增序号的结构 `[{seq, line}]`，SSE 用 `last_seq` 作游标；<br>方案 B（最小改动）：SSE 游标改为 `min(last_progress_len, len(progress))` 并在截断时补发一条"进度已截断"提示；<br>方案 C：提高 `progress_limit` 到 2000 并让 `ApiSettings.progress_max_lines` 生效（同时修 BUG-41） |
| **修复后验收标准** | 运行 `limit=100` 的 pipeline 任务，前端 SSE 收到全部 ~700 条进度行，无丢失；`/tasks/{id}` 的 `progress` 与 SSE 推送一致 |

---

### BUG-05｜Agent 与 Memory 链路绕过本地并发闸门，6GB 显存下有 OOM 风险

| 项 | 内容 |
|---|---|
| **严重程度** | High |
| **分类** | 稳定性 / 资源管理 |
| **文件路径** | `app/graph/agent_nodes.py:24`（`build_legacy_chat_model`）<br>`app/memory/manager.py:25`（同上）<br>`app/llm/client.py:46-65`（`_LOCAL_SEMAPHORE` / `_local_slot`）<br>`app/llm/legacy.py:46-59`（`ChatOllama` 构造） |
| **问题原因** | `OllamaClient._send`（`client.py:454`）与 `stream_chat`（第 402 行）都用 `with _local_slot():` 获取信号量（默认 1 个槽位），保护 6GB 显存。但 `build_legacy_chat_model` 返回 `langchain_ollama.ChatOllama`，后者用 httpx 直连 Ollama，**完全不经过本项目代码**，因此不受信号量保护 |
| **触发条件** | Agent 对话（`agent_node` 的 `model_with_tools.invoke`）或记忆抽取（`memory_save_node`）与后台 pipeline/分析任务（走 `OllamaClient`）同时进行 |
| **实际影响** | 两个推理请求并发 → 显存溢出（OOM）或被挤到 CPU offload（推理速度下降 10-100 倍）。项目注释已明确："实测 RTX 3060 Laptop 6GB 下 qwen3:4b@16k 占用约 5.4GB，**没有并发推理余量**" |
| **验证方法** | 静态代码确认（`ChatOllama` 不经过 `_local_slot`）。未动态复现（会造成 OOM，可能影响用户环境） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 95%） |
| **最小修复建议** | 将 `_local_slot` 提取到独立模块（如 `app/llm/concurrency.py`），在 `legacy.build_legacy_chat_model` 返回的模型外包装：<br>方案 A：用 LangChain `BaseCallbackHandler` 的 `on_llm_start`/`on_llm_end` 钩子获取/释放槽位；<br>方案 B：自定义 `ChatOllama` 子类重写 `_generate`/`_stream` |
| **修复后验收标准** | 同时发起 Agent 对话与 pipeline 分析任务：Ollama 只有一个推理在跑（`ollama ps` 确认），无 OOM，排队而非并发 |

---

### BUG-06｜Agent 请求级模型选择静默失效

| 项 | 内容 |
|---|---|
| **严重程度** | High |
| **分类** | Agent / 模型路由 |
| **文件路径** | `app/graph/agent_nodes.py:42-62`（`_resolve_client`）<br>`app/llm/legacy.py:34-59`（`build_legacy_chat_model`） |
| **问题原因** | `_resolve_client` 取 `client.model`（云端模型名，如 `gpt-4`）后传给 `build_legacy_chat_model(model_name=model)`，而后者**只构造 `ChatOllama`**（`legacy.py:21-22` 注释明确"只支持 Ollama，不会读取云端配置"）。云端模型名被发给本地 Ollama → Ollama 返回 404（模型不存在）→ `agent_node` 的 `model_with_tools.invoke` 抛异常 → `agent_service.chat` 的 `except Exception` 返回失败。<br>**更隐蔽的路径**：`_resolve_client` 自身的 `except Exception`（第 60 行）用 `print` 静默回退到默认 `llm`（qwen3:4b），**不记日志、不告知用户** |
| **触发条件** | 用户在 Assistant 页面选择云端模型（如 DeepSeek/GPT）后发起 Agent 对话 |
| **实际影响** | ① 若 Ollama 报 404 → 对话失败，错误信息为英文堆栈；② 若走 `_resolve_client` 的 except 分支 → **UI 显示使用云端模型，实际用本地 qwen3:4b**（隐私预期相反：用户以为数据发往云端，实际留在本机；或用户以为留在本机，实际... 取决于路径）。两种结果都不可接受 |
| **验证方法** | 静态代码确认（`build_legacy_chat_model` 只支持 Ollama 协议）。未动态复现（需配置云端 API Key，约束禁止） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 95%） |
| **最小修复建议** | 方案 A（推荐）：Agent 链路改用 `ModelRouter.client_for("research")`，并为 `BaseProvider` 增加 LangChain `bind_tools` 适配层（当前 `OllamaProvider.capabilities.tool_calling=False`，需先验证各供应商的 tool calling 能力）；<br>方案 B（最小）：`routers/agent.py` 校验 `model_config_id` 的 provider，非 ollama 时返回 422 明确错误；`agent_nodes._resolve_client` 的 except 改为 `logger.error` + 向上抛 |
| **修复后验收标准** | 选择云端模型发起 Agent 对话：要么真正使用云端模型（响应 `model` 字段与配置一致），要么返回明确的 422 错误说明"Agent 暂不支持云端模型"；不出现静默回退 |

---

### BUG-07｜Agent 请求级模型用 global 而非 ContextVar，并发会话串模型

| 项 | 内容 |
|---|---|
| **严重程度** | High |
| **分类** | Agent / 并发 |
| **文件路径** | `app/graph/agent_nodes.py:29-39`（`REQUESTED_MODEL_CONFIG_ID` / `set_requested_model`） |
| **问题原因** | 代码注释明确写："**用 ContextVar 而不是全局变量，避免并发会话互相串模型**"（第 30 行），但实现用的是 `global REQUESTED_MODEL_CONFIG_ID`（第 31、36、38 行）。`agent_service.chat` 的 `set_requested_model(model_config_id)` → `finally: set_requested_model(previous)` 是典型的全局变量存取模式，并发下会互相覆盖 |
| **触发条件** | 两个并发 `POST /api/v1/agent/chat` 请求携带不同的 `model_config_id`（例如用户 A 用本地模型，用户 B 用云端模型） |
| **实际影响** | 请求 A 的 `agent_node` 执行时读到请求 B 的 `model_config_id`（或反之）。结合 BUG-06，可能导致：① 模型错配；② `finally` 的还原操作把全局变量改成错误值，影响后续所有请求 |
| **验证方法** | 静态代码确认（注释与实现直接矛盾） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 100%——注释与代码不符是客观事实） |
| **最小修复建议** | 改为 `contextvars.ContextVar`：<br>`REQUESTED_MODEL_CONFIG_ID = ContextVar("requested_model", default=None)`<br>`def set_requested_model(cid): return REQUESTED_MODEL_CONFIG_ID.set(cid)`<br>`def _resolve_client(): cid = REQUESTED_MODEL_CONFIG_ID.get()`<br>`agent_service.chat` 的 finally 改为 `REQUESTED_MODEL_CONFIG_ID.reset(token)` |
| **修复后验收标准** | 并发 2 个 Agent 请求（不同 `model_config_id`），各自响应中的模型与请求一致；无交叉污染 |

---

### BUG-08｜Agent 无请求级超时与取消机制

| 项 | 内容 |
|---|---|
| **严重程度** | High |
| **分类** | Agent / 资源管理 |
| **文件路径** | `app/api/services/agent_service.py:83-90`（`invoke_config`）<br>`app/api/routers/agent.py:36-40`（同步 `def agent_chat`） |
| **问题原因** | `graph.invoke` 只设 `recursion_limit=max(4, max_steps*2)=16`（限制步数，不限制时间）。每轮 `agent_node` 的 `ChatOllama.invoke` 超时由 `build_legacy_chat_model` 的默认决定（`ChatOllama` 默认 `client_kwargs` 无超时，实际可能无限等待）。8 轮 × 最坏每轮 300s ≈ **40 分钟**。`agent_chat` 是同步 `def`，FastAPI 在默认 40 线程的线程池中执行 |
| **触发条件** | Agent 对话中模型陷入长生成、工具执行耗时（如 `import_local_folder_confirmed` 批量导入）、或 Ollama 无响应 |
| **实际影响** | ① 前端 600s 超时后后端继续运行，继续占用 LLM 槽位（结合 BUG-05 可能 OOM）；② 长时间占用 FastAPI 线程池线程，并发 40 个慢请求会耗尽线程池，**导致整个 API 无响应**（包括 `/health`）；③ 用户无法中止 |
| **验证方法** | 静态代码确认（无 timeout 参数、无取消机制） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 90%） |
| **最小修复建议** | 方案 A（推荐）：Agent 对话改为异步任务（`POST /agent/chat` 返回 task_id，复用 `TaskManager`），支持轮询与取消；<br>方案 B（最小）：`agent_service.chat` 用 `ThreadPoolExecutor.submit` + `future.result(timeout=settings.agent_timeout)`，超时返回 504；并为 `ChatOllama` 显式设置 `client_kwargs={"timeout": 120}` |
| **修复后验收标准** | Agent 对话超 300s 自动返回 504 并释放 LLM 槽位；10 个并发 Agent 请求不阻塞 `/api/v1/health` 响应 |

---

### BUG-09｜分析缓存命中路径 evidence_passed 恒为 0

| 项 | 内容 |
|---|---|
| **严重程度** | High |
| **分类** | 分析 / 数据展示 |
| **文件路径** | `app/analysis/analysis_service.py:699-717`（`_outcome_from_analysis`）<br>`app/analysis/analysis_service.py:392-396`（缓存命中分支）<br>`app/api/services/api_service.py:795-799`（emit 消息） |
| **问题原因** | `_outcome_from_analysis` 设置 `evidence_total=checks_count`（证据条数）但**未设置 `evidence_passed`**（`AnalysisOutcome` 默认 0）。`_analyze_inner`（第 491 行）与 `reverify`（第 541 行）在调用后会覆盖 `evidence_passed`，但**缓存命中分支**（第 396 行 `return self._outcome_from_analysis(existing, started, from_cache=True)`）直接返回，`evidence_passed` 保持 0 |
| **触发条件** | `AnalysisService.analyze(paper_id, force=False)` 且缓存签名有效（**第二次及以后分析同一篇论文**，这是常见路径） |
| **实际影响** | 前端与任务日志显示"证据 0/N 通过"，看起来像**全部证据核验失败**。`_run_analyze` 的 emit 消息（`api_service.py:797`）打印 `证据=0/9`，误导用户认为分析质量差。实际证据可能 100% 通过 |
| **验证方法** | 静态代码确认（`evidence_passed` 无赋值 + 缓存分支无覆盖） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 95%） |
| **最小修复建议** | `_outcome_from_analysis` 从 `analysis` 计算 `evidence_passed`：`sum(1 for _, f in analysis.iter_fields() for e in f.evidence if f.verified is True)`；或缓存命中时从 `analysis_json` 读取已保存的核验统计 |
| **修复后验收标准** | 对已分析论文再次调用 `POST /papers/{id}/analyze`（不 force）：返回 `evidence_passed` 等于首次分析的真实通过数，非 0 |

---

## 三、已确认 Bug（Medium）

### BUG-10｜QA JSON 解析失败被误报为"Ollama 无法连接"

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | API / 错误语义 |
| **文件路径** | `app/api/services/api_service.py:1146-1150`<br>`app/assist/qa.py:258-267`<br>`app/api/errors.py:119-135`（`map_ollama_error`） |
| **问题原因** | `QAService._ask_inner` 在 JSON 解析失败时设 `answer.error = "模型输出不是合法 JSON"`（`qa.py:263`）。`api_service.qa` 检测到 `answer.error` 后执行 `raise map_ollama_error(OllamaError(answer.error))`（第 1150 行）。`OllamaError` 构造时 `status=None` → `map_ollama_error` 走 `if status is None: return ApiError(SERVICE_UNAVAILABLE, f"无法连接 Ollama：{message}")` |
| **触发条件** | 模型输出非合法 JSON（Qwen3:4B 偶发，或输出被 `num_predict=1400` 截断） |
| **实际影响** | 返回 **HTTP 503 "无法连接 Ollama：模型输出不是合法 JSON"**。用户被误导去检查 Ollama 服务，实际是模型输出格式问题。同时丢失了 `evidence`（已检索到的证据）信息 |
| **验证方法** | 静态代码确认（错误传播链） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 95%） |
| **最小修复建议** | 区分错误类型：`answer.error` 若是模型层异常（`OllamaError`/`LLMError`）用 `map_llm_error`；若是解析失败用 `ApiError(MODEL_INFERENCE_FAILED, "模型输出格式异常")` 并附 `evidence` |
| **修复后验收标准** | 制造模型输出非 JSON：返回 502 `MODEL_INFERENCE_FAILED`，message 含"输出格式"，不含"无法连接 Ollama" |

---

### BUG-11｜Memory SQLite 连接不关闭（Windows 句柄泄漏）

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | 资源管理 |
| **文件路径** | `app/memory/store.py:16-22`（`get_connection`）<br>`app/memory/store.py:26,62,79,102,112`（5 处 `with get_connection()`） |
| **问题原因** | `get_connection()` 返回裸 `sqlite3.Connection`。`with conn:` 只提交/回滚事务，**不关闭连接**。项目其他 store 已修复此问题（`paper_registry.py:37-55` 注释明确："`with sqlite3.connect(...)` 只提交事务、**不关闭连接**：Windows 下文件句柄会一直占用到 GC"），但 `memory/store.py` 未同步修复 |
| **触发条件** | 每次 `retrieve_memories`（1 次 `get_all_memories` + N 次 `update_memory`）与 `extract_and_update_memories`（2 次 `get_all_memories` + N 次写） |
| **实际影响** | Windows 下句柄堆积：一次 Agent 对话泄漏 3-10 个连接。长期运行（数百次对话）后可能耗尽句柄，导致 `sqlite3.OperationalError: unable to open database file`。同时 `agent_memory.sqlite` 无法被外部工具删除/移动 |
| **验证方法** | 静态代码确认 + 与 `paper_registry.py` 的已修复实现对比 |
| **是否已复现** | ❌ 未复现（静态确认，置信度 95%） |
| **最小修复建议** | `get_connection` 改为 `@contextmanager`，`finally: conn.close()`；5 处调用点无需改动（`with` 语义不变） |
| **修复后验收标准** | 循环调用 `retrieve_memories` 1000 次后，`agent_memory.sqlite` 可被 `unlink()`（Windows 下不抛 `PermissionError`） |

---

### BUG-12｜PaperRegistry 构造即执行 DDL，只读操作也写库

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | 数据库 / 副作用 |
| **文件路径** | `data/database/paper_registry.py:32-35`（`__init__` 调用 `initialize()`）<br>`data/database/paper_registry.py:57-108`（`initialize`：5 条 CREATE + `PRAGMA journal_mode=WAL`） |
| **问题原因** | `PaperRegistry.__init__` 无条件调用 `self.initialize()`，执行 5 条 `CREATE TABLE/INDEX IF NOT EXISTS` + `PRAGMA journal_mode=WAL`。这些语句即使幂等也会**获取写锁**。`PaperRegistry()` 在项目中被大量构造（每个 Service、每个工具调用、每个 pipeline 任务的 `build_services`） |
| **触发条件** | 任何构造 `PaperRegistry()` 的代码路径，包括只读操作（列表、详情、健康检查） |
| **实际影响** | ① 只读操作产生写事务，与 `library_service.py:144-145` 的设计目标（"只读命令不该因为一次查询就在库里 CREATE TABLE"）矛盾；② 高频构造导致写锁竞争（`busy_timeout=15000` 可缓解但增加延迟）；③ **本次审计实证**：`tests/test_services.py::test_defaults_unchanged` 因构造 `PaperIngestionService()` → `PaperRegistry()` 而写生产库 |
| **验证方法** | ✅ **已复现**（本次执行 `test_services.py` 时观察到生产库被写，因此按约束主动排除该用例） |
| **是否已复现** | ✅ **是**（间接确认） |
| **最小修复建议** | `PaperRegistry.__init__` 不调用 `initialize()`；改为惰性（首次写操作时初始化）或提供 `PaperRegistry(auto_init=False)` 参数，由 `build_services` 等显式调用 `initialize()` |
| **修复后验收标准** | 只读操作（`list_papers`/`get_paper`/`stats`）不改变 `paper_registry_v2.sqlite` 的 mtime；`test_services.py::test_defaults_unchanged` 可安全执行 |

> **⚠️ 审计范围与归因修正（2026-12-04 开发阶段实测）**
>
> 本条原判有两处不准确，已用生产库副本逐项实测修正：
>
> **① `PaperRegistry` 的 DDL 并不写文件。** 实测（schema 已就绪的库）：
> `CREATE TABLE/INDEX IF NOT EXISTS` 与 `PRAGMA journal_mode=WAL`（已是 WAL）**均不改变文件哈希**。
> 因此"只读操作产生写事务"在**文件层面不成立**，剩余危害只是逐条执行 DDL 并短暂获取写锁。
> 本条的严重程度应下调：不是数据写入问题，而是**锁竞争**问题。
>
> **② 真正每次写文件的是 `ModelConfigStore`，且原因不是 DDL。**
> `ModelConfigStore.initialize()`（`app/models/store.py:129-181`）末尾有：
> ```python
> conn.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES('version', ?)", ...)
> conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
> ```
> 实测这两条**即使值完全相同也会真实写文件**（文件变更计数器递增）：
>
> | 操作（schema 已就绪） | 是否写文件 |
> |---|---|
> | `CREATE TABLE/INDEX IF NOT EXISTS` | ❌ 无变化 |
> | `PRAGMA journal_mode=WAL`（已是 WAL） | ❌ 无变化 |
> | `executescript`（表已存在） | ❌ 无变化 |
> | **`INSERT OR REPLACE` 同值** | ✅ **每次写入** |
> | **`PRAGMA user_version=N`（已是 N）** | ✅ **每次写入** |
>
> **实证**：对 3 篇论文执行 `reverify`（不调用模型、不涉及模型配置）后，`model_configs.sqlite`
> 变更计数器 53→54、哈希改变，而逻辑内容完全未变（`model_configs` 2 行、`schema_meta` 1 行、
> `task_bindings` 0 行）。触发链：`AnalysisService()` → `PaperAnalyzer()` → 模型路由 → `ModelConfigStore()` → `initialize()`。
> **无法用 `PAPERFLOW_MODEL_DB` 规避**（只改路径不改行为）。
>
> **结论**：BUG-12 应拆成两条——
> - **BUG-12（`PaperRegistry`）**：DDL 幂等但每次构造都执行 → 锁竞争。降级为 Medium 偏 Low。
> - **BUG-12b（`ModelConfigStore`）**：`INSERT OR REPLACE` + `PRAGMA user_version` 无条件写 → 真实文件写入。**这才是"只读操作写库"的实例**。
>
> ✅ **两者均已修复**（见 `BUG_FIX_RECORD.md` 迭代 2）。 |

---

### BUG-13｜ingest_pdf 绕过 ChromaVectorIndex 的 embedding 守卫

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | 数据一致性 |
| **文件路径** | `app/services/paper_ingestion_service.py:278-282`（`_write_vectors` 直接 `add_texts`）<br>`app/library/vector_index.py:293-298`（`add_chunks` 有 `guard_write`）<br>`app/rag/embedding_guard.py` |
| **问题原因** | `PaperIngestionService._write_vectors` 直接调用 `self.vector_store.add_texts(texts, metadatas, ids)`，而 `ChromaVectorIndex.add_chunks` 在写入前调用 `guard_write(self.store())` 检查 embedding 模型/维度与集合记录是否一致。**主入库路径（`ingest_pdf`）绕过了这个守卫** |
| **触发条件** | 用户修改 `PAPERFLOW_EMBED_MODEL` 后导入新论文（未重建索引） |
| **实际影响** | 不同向量空间的块被混入同一集合，检索结果错乱（相似度无意义）且**无任何报错**。`reindex` 路径（用 `add_chunks`）有守卫，`ingest_pdf` 路径没有，导致两条入库路径行为不一致 |
| **验证方法** | 静态代码对比（两处写入实现） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 95%） |
| **最小修复建议** | `_write_vectors` 改为委托 `ChromaVectorIndex.add_chunks(chunks)`（保留相同的 chunk ID 公式），或至少在 `add_texts` 前调用 `guard_write` |
| **修复后验收标准** | 修改 `PAPERFLOW_EMBED_MODEL` 后导入论文：返回 `EMBEDDING_MISMATCH`（409）错误，不写入任何向量 |

---

### BUG-14｜两套 chunk ID 公式并存，可产生重复向量

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | 数据一致性 |
| **文件路径** | `app/rag/vector_store.py:150-163`（`make_chunk_id(document)`：`source_page_chunkindex_content`）<br>`app/library/vector_index.py:73-85`（`make_chunk_id(metadata, text)`：`paper_id+page+chunk_index+text`） |
| **问题原因** | 旧链路 `app/rag/ingest.py` → `add_documents` 用 `source`（文件名）作 ID 种子；新链路 `PaperIngestionService._write_vectors` / `ChromaVectorIndex.add_chunks` 用 `paper_id` 作 ID 种子。同一篇论文经两条路径入库会产生**两份不同 ID 的向量** |
| **触发条件** | 用户曾手动运行 `python -m app.rag.ingest`（CLI 入口），之后又通过 API 导入同一论文 |
| **实际影响** | 同一 chunk 在集合中存在两份：① 检索时可能返回重复内容；② `delete_paper` 按 `paper_id` + `file_path` 删除能覆盖两种（`vector_index.py:332-365`），但 `add_chunks` 的 `existing` 查重只能覆盖新公式；③ `LibraryService.health()` 的 `duplicate_chunks` 能检测但未接入 API |
| **验证方法** | 静态代码确认（两处 ID 公式）。生产库检查：`paperflow_papers` 集合的 `duplicate_chunks` 状态未验证（需运行 `health()`，会读 Chroma） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 85%——需确认用户是否运行过旧 CLI） |
| **最小修复建议** | 删除旧链路 `app/rag/ingest.py` 与 `app/rag/vector_store.py:make_chunk_id`（死代码，见 GAP-29）；统一为 `paper_id` 公式 |
| **修复后验收标准** | `LibraryService.health()` 的 `duplicate_chunks` 为空（对现有生产库） |

---

### BUG-15｜意图解析字段值 run-to-run 不一致

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | 模型可靠性 |
| **文件路径** | `app/workflow/intent.py:333-424`（`merge_intent`） |
| **问题原因** | `merge_intent` 只做**合法性校验**（年份范围、数据源白名单、排序方式、论文类型词表），不校验一致性。Qwen3:4B 在 `temperature=0.0` 下仍产生不同输出（Ollama 的采样实现或 batch 差异） |
| **触发条件** | 同一 query 多次调用 `parse_intent`（用户重复点击检索、前端重试） |
| **实际影响** | **本次实测**："近三年图神经网络…" 两次调用得到 `year_from=2024` vs `2023`；英文 query 两次 `focus_terms` 为 3 项 vs 1 项。两个结果都通过合法性校验，导致**检索范围不可复现**（3 年 vs 4 年） |
| **验证方法** | ✅ **已复现**（本次测试 1，6 次调用） |
| **是否已复现** | ✅ **是** |
| **最小修复建议** | 方案 A：年份区间"规则优先"——`rule_intent` 能解析出年份时忽略模型值（规则是确定性的）；<br>方案 B：对同一 query 缓存 `Intent` 结果（TTL 60s）；<br>方案 C：在 `notes` 中记录模型原始值，让用户可见 |
| **修复后验收标准** | 同一 query 连续 5 次调用 `parse_intent`，`year_from`/`year_to`/`focus_terms` 完全一致 |

---

### BUG-16｜长上下文静默截断，无输入长度检查

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | LLM 层 / 可靠性 |
| **文件路径** | `app/llm/client.py:117-120`（注释与 `num_ctx` 决策）<br>`app/llm/client.py:207-229`（`build_payload` 不设 `num_ctx`）<br>`app/analysis/paper_analyzer.py:66-84`（`default_context_chars`） |
| **问题原因** | `OllamaClient` 默认**不设置 `num_ctx`**（注释："实测 24k 字符 = 6,792 prompt tokens 且未发生截断，说明模型默认上下文足够"）。实测 Ollama 服务端默认 `num_ctx≈8192`。当输入超限时 Ollama **静默截断**，不返回任何标志（`OllamaResponse` 只有输出截断标志 `done_reason=length`） |
| **触发条件** | 输入超 ~28,000 字符（8192 token × 3.4 字符/token）。可通过 `PAPERFLOW_ANALYSIS_CONTEXT_CHARS` 环境变量触发（代码只校验 `>= 4000`，无上限） |
| **实际影响** | **本次实测**：64k 字符输入时 `prompt_eval=8194`（**低于** 32k 字符时的 8743），证明输入被截断；模型输出偏离 schema（生成 `{"title":..., "authors":...}` 而非要求的 `{"topic", "n_sections"}`）。**无任何警告**，用户看到的是"模型答错了"而非"输入被截断" |
| **验证方法** | ✅ **已复现**（本次测试 6，三档上下文对比） |
| **是否已复现** | ✅ **是** |
| **最小修复建议** | ① 显式设置 `num_ctx`（默认 8192，或经显存评估后设更大）；② `generate_detail` 入口按 `len(prompt)/3.4` 估算 token，超限时抛 `LLMError(code="BAD_REQUEST", "输入超上下文上限")`；③ `default_context_chars()` 增加上限校验（≤ 28000）；④ 修正 `client.py:117-120` 的错误注释 |
| **修复后验收标准** | 64k 字符输入：返回明确错误"输入超上下文上限（估算 X token > 8192）"，不静默截断；注释与实际行为一致 |

---

### BUG-17｜引用数值校验存在误杀与误放行

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | RAG / 引用校验 |
| **文件路径** | `app/assist/citation.py:61-88`（`_NUMBER` / `_numbers` / `_unsupported_numbers`） |
| **问题原因** | `_NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*%?")` 提取 claim 中所有数字，要求每个都能在 quote 中找到。<br>**误杀**：claim 中的章节号/页码/序号（如"第 3 节提出…"、"见 p8"）被当数值，quote 中无对应数字则整条事实被拒；<br>**误放行**：claim "使用 50 层" 而 quote 中是 "ResNet-50" → 50 存在，校验通过但语义错配 |
| **触发条件** | 误杀：claim 含章节/页码引用；误放行：数字在 quote 中以不同语义出现 |
| **实际影响** | 误杀导致**合法事实被拒答**（用户看到"证据不足"，实际证据充分）；误放行导致数值编造未被拦截（数值校验的核心目的失效） |
| **验证方法** | 静态代码分析（正则与判定逻辑） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 85%） |
| **最小修复建议** | ① 排除章节/页码模式：`(?:第\s*\d+\s*[节页]|p\.?\s*\d+|section\s+\d+)`；② 数值校验改为"claim 中的数值必须与 quote 中的数值**在相同上下文**出现"（至少要求数字前后 10 字符内有公共词）；③ 误杀时降级为 `inference` 而非直接拒答 |
| **修复后验收标准** | claim "第 3 节提出了…" 不因缺 "3" 被拒；claim "50 层" vs quote "ResNet-50" 被判为不匹配 |

---

### BUG-18｜前端 agent_chat 失败响应契约不一致

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | 前后端契约 |
| **文件路径** | `app/api/routers/agent.py:51-57`（HTTP 200 + `success=false`）<br>`frontend/src/api/client.ts:129-132`（`INVALID_ENVELOPE`） |
| **问题原因** | `agent_chat` 失败时返回 **HTTP 200** + `{"success": false, "error_code": "AGENT_FAILED", "message": "..."}`。前端 `request<T>` 只检查 `if (!response.data?.success) throw new ApiError('后端返回了非成功响应', {code: 'INVALID_ENVELOPE'})`，**丢弃 `error_code` 与 `message`** |
| **触发条件** | 任何 Agent 对话失败（模型错误、工具异常、recursion 超限） |
| **实际影响** | 用户看到"后端返回了非成功响应"，看不到真实原因（如"模型不存在"、"工具执行失败"）。结合 BUG-01，用户完全无法诊断问题 |
| **验证方法** | 静态代码确认（后端返回结构 + 前端解析逻辑） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 100%） |
| **最小修复建议** | 方案 A（推荐）：后端失败时抛 `ApiError(ErrorCode.AGENT_FAILED, message)`，由全局 handler 转成标准错误信封（HTTP 500）；<br>方案 B：前端 `client.ts` 识别 `payload.success === false && payload.error_code` 并构造带 code/message 的 `ApiError` |
| **修复后验收标准** | Agent 对话失败时，前端显示后端返回的真实 message 与 error_code |

---

### BUG-19｜工具执行反馈的 ok 判定依赖中文前缀硬编码

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | Agent / 可观测性 |
| **文件路径** | `app/api/services/agent_service.py:120-129` |
| **问题原因** | `"ok": not str(getattr(item, "content", "")).startswith("错误")` —— 用中文前缀"错误"判断工具是否成功。工具返回其他失败措辞（"未找到"、"失败"、"无法"、英文错误）时误判为成功 |
| **触发条件** | 17 个工具中返回非"错误"前缀的失败消息（`get_paper_details` 返回"未找到该论文。"、`check_ccf_rank` 返回"CCF 状态：UNKNOWN"、`list_papers` 返回"文献库中没有符合条件的论文。"） |
| **实际影响** | 前端"执行进度"面板把失败标为成功，用户误以为操作完成。`rag_paper_qa` 的"论文中未找到依据"是**正常拒答**而非错误，也会被标为失败 |
| **验证方法** | 静态代码确认 + 工具返回消息抽样 |
| **是否已复现** | ❌ 未复现（静态确认，置信度 90%） |
| **最小修复建议** | 工具统一返回结构化状态：`{"ok": bool, "data": ..., "error": str}`；`ToolMessage.content` 为 JSON 字符串，前端解析 `ok` 字段。至少应把判定改为白名单（`ok` 默认为 False，只对明确成功消息返回 True） |
| **修复后验收标准** | 17 个工具的失败/成功判定准确率 100%；`rag_paper_qa` 的正常拒答标为 ok=true |

---

### BUG-20｜Agent 批量导入在 HTTP 线程内同步执行

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | Agent / 资源管理 |
| **文件路径** | `app/tools/paper_tools.py:419-445`（`import_local_folder_confirmed`）<br>`app/api/routers/agent.py:36-40`（同步 `def`） |
| **问题原因** | `import_local_folder_confirmed` 在 Agent 工具内**同步**调用 `import_files`（含 PDF 解析 + LLM 结构化分析 + 分类 + 向量索引）。`agent_chat` 是同步 `def`，FastAPI 在线程池执行 |
| **触发条件** | 用户通过 Agent 说"把 D:\Papers 导入文献库" |
| **实际影响** | ① 单篇 54-89s，10 篇 ≈ 10-15 分钟，**HTTP 请求阻塞数十分钟**；② 不受 `TaskManager` 管控：无进度、无取消、页面刷新即丢失；③ 占用 FastAPI 线程池线程；④ 结合 BUG-08（无超时），请求可能永不返回 |
| **验证方法** | 静态代码确认 |
| **是否已复现** | ❌ 未复现（静态确认，置信度 95%） |
| **最小修复建议** | 改为 `api.submit_import(folder, ...)` 返回 task_id（与 `download_selected_papers` 一致），Agent 用 `get_task_status` 回报进度 |
| **修复后验收标准** | Agent 导入 10 篇论文：`agent_chat` 在 30s 内返回 task_id；任务在 TaskCenter 可见、可取消、有 SSE 进度 |

---

### BUG-21｜rag_paper_qa 工具每次调用重建 QAService

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | 性能 / 资源管理 |
| **文件路径** | `app/tools/paper_tools.py:206-208` |
| **问题原因** | `answer = QAService().ask(question, k=6)` —— 每次工具调用新建 `QAService`，其构造函数新建 `EvidenceRetriever` → 新建 `PaperRegistry`（DDL，见 BUG-12）+ `ChromaVectorIndex` → `get_vector_store()`（进程级单例，OK）。但 `QAService.client` 属性首次访问时调 `get_model_router().client_for("qa")`（有缓存，OK） |
| **触发条件** | 每次 Agent 调用 `rag_paper_qa` |
| **实际影响** | ① 重建 `PaperRegistry` 触发 DDL（写锁）；② 丢失 `_translation_cache`（中文问题每次重新翻译，增加 0.5-3s）；③ 丢失 `_collect_cache`（60s TTL 证据缓存失效） |
| **验证方法** | 静态代码确认 |
| **是否已复现** | ❌ 未复现（静态确认，置信度 90%） |
| **最小修复建议** | `paper_tools` 模块级持有 `_QA_SERVICE` 单例（`QAService()`），或通过 `_api_service().qa_service` 复用 |
| **修复后验收标准** | 连续 3 次 `rag_paper_qa` 调用：第 2、3 次不触发 `PaperRegistry` 构造（可用 mock 验证），中文翻译缓存命中 |

---

### BUG-22｜get_task_status 读取不存在的 duration 字段

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | Agent / 数据契约 |
| **文件路径** | `app/tools/paper_tools.py:561` |
| **问题原因** | `f"\n阶段：{task.get('stage') or '—'}；耗时：{task.get('duration') or '—'}s"` —— `TaskStore` 的 `api_tasks` 表**没有 `duration` 字段**（只有 `created_at`/`started_at`/`completed_at`）。`duration` 是 `routers/tasks.py:39` 的 `_task_view` 计算出的**视图字段**，而 `paper_tools` 通过 `api.get_task()` → `task_manager.get()` → `store.get()` 拿到的是**原始行**，不含 `duration` |
| **触发条件** | 任何 Agent 调用 `get_task_status` |
| **实际影响** | Agent 回报任务耗时**永远显示"—s"**。用户问"下载任务花了多久"，Agent 无法回答（可能编造） |
| **验证方法** | 静态代码确认（schema 无该列 + 调用路径绕过 `_task_view`） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 100%） |
| **最小修复建议** | `paper_tools.get_task_status` 用 `started_at`/`completed_at` 自行计算耗时，或让 `TaskManager.get()` 返回 `_task_view` 处理后的数据 |
| **修复后验收标准** | Agent 查询已完成任务：耗时显示真实秒数 |

---

### BUG-23｜跨论文引文重定位仍标记为 fact

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | RAG / 引用真实性 |
| **文件路径** | `app/assist/citation.py:147-177`（`_relocate`）<br>`app/assist/citation.py:320-325`（调用处）<br>`app/assist/citation.py:353-360`（`Statement(label=LABEL_FACT)`） |
| **问题原因** | `_relocate` 的 docstring 明确写："优先同论文——跨论文'找到'同一句话通常是套话（如 `we evaluate on three datasets`），**不能当作证据**"。但代码在跨论文匹配时仍 `return _citation_from(candidate, quote, exact=..., note="（跨论文匹配，已降级为待核对）")`，`verified=True`；调用处把 citation 加入 `citations`，最终 `Statement(label=LABEL_FACT)`。**注释与实现矛盾** |
| **触发条件** | 模型引用论文 A 的 `evidence_id`，但 quote 实际出现在论文 B 的证据中（多论文检索场景） |
| **实际影响** | 输出为**事实**且标记已校验，note 里的"待核对"提示在 API 响应中不突出（`api_service.qa` 只透传 `verified`/`exact`，**不透传 `note`**）。用户可能把论文 B 的内容误认为论文 A 的结论 |
| **验证方法** | 静态代码确认（docstring 与实现矛盾） |
| **是否已复现** | ❌ 未复现（静态确认，置信度 90%） |
| **最小修复建议** | 方案 A（推荐）：`allow_relocate` 限制为同论文（`candidate.paper_id in preferred_papers`），跨论文不重定位；<br>方案 B：跨论文匹配时把 `Statement.label` 降级为 `LABEL_INFERENCE`；<br>方案 C：`api_service.qa` 透传 `citation.note` |
| **修复后验收标准** | 构造跨论文套话场景：输出为 `inference` 或被拒，不出现 `verified=true` 的跨论文 fact |

---

### BUG-24｜测试套件污染生产数据

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | 测试 / 数据安全 |
| **文件路径** | `tests/test_models_api.py:30-31`（`TestClient.__enter__()` 触发 lifespan）<br>`tests/test_observability.py:140`（`log_event`）<br>`tests/test_services.py:69`（`PaperIngestionService()`）<br>`tests/test_llm_client.py:47,130,152`（`OllamaClient()` + `_record_usage`） |
| **问题原因** | ① `test_models_api.py` 用 `TestClient(create_app()).__enter__()` **触发 lifespan** → `init_state` → `PaperRegistry()`（生产库 DDL）+ `TaskStore(生产 api_tasks.sqlite)`（DDL）+ `TaskManager.recover_interrupted()`（**UPDATE 生产任务状态**）。只隔离了 `PAPERFLOW_MODEL_DB`；<br>② `test_observability.py::TestLogEvent` 调 `log_event` → 追加到 `data/api/logs/events.jsonl`；<br>③ `test_services.py::test_defaults_unchanged` 构造 `PaperIngestionService()` → `PaperRegistry()`（生产库 DDL）；<br>④ `test_llm_client.py` 的 `OllamaClient().generate_detail` 即使 `_session.post` 被 mock，`_record_usage` 仍执行 → 追加到 `data/api/usage.jsonl` |
| **触发条件** | 本地或 CI 执行 `pytest tests/` |
| **实际影响** | **本次审计实证**：执行 480 个测试后，`events.jsonl` +1,906 字节、`usage.jsonl` +2,402 字节（纯追加，原内容哈希一致，未损坏）。若执行 `test_models_api.py`，会 DDL 写生产库 + `recover_interrupted` 把运行中任务标为 failed。生产环境的 `api_tasks.sqlite` 可能被 CI 污染 |
| **验证方法** | ✅ **已复现**（本次执行前后哈希比对；`test_models_api.py` 按约束主动排除未执行） |
| **是否已复现** | ✅ **是**（3/4 项已复现；`test_models_api.py` 静态确认） |
| **最小修复建议** | 新增 `tests/conftest.py`，用 session 级 `autouse` fixture + `monkeypatch` 把 `PAPERFLOW_API_TASK_DB`、`PAPERFLOW_MODEL_DB`、`data.database.paper_registry.DB_PATH`、`app.api.observability` 日志路径、`app.llm.usage` 账本路径全部指向 `tmp_path_factory`；或提供 `PAPERFLOW_TEST_MODE=1` 环境变量让各模块切换路径 |
| **修复后验收标准** | 执行完整 `pytest tests/`（含 `test_models_api.py`）后，8 个生产数据文件哈希全部不变 |

---

### BUG-25｜list_papers 工具无 limit 参数

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | Agent / 上下文管理 |
| **文件路径** | `app/tools/paper_tools.py:30-63` |
| **问题原因** | `list_papers(keyword="", category="", year=0)` 无 `limit`，返回库中**全部**论文（每篇 6 行文本）。`search_papers_by_metadata` 同样无 limit |
| **触发条件** | 库中论文数量增长（当前 3 篇，问题尚未显现） |
| **实际影响** | 100 篇论文 ≈ 600 行 ≈ 18,000 字符 ≈ 5,300 token，**单次工具结果就占满 8192 上下文的大部分**；结合 BUG-16（无输入检查），会导致后续推理静默截断 |
| **验证方法** | 静态代码确认 + token 估算 |
| **是否已复现** | ❌ 未复现（当前库仅 3 篇；静态确认，置信度 90%） |
| **最小修复建议** | `list_papers` 增加 `limit: int = 20` 参数，工具描述注明"最多返回 20 篇"；`search_papers_by_metadata` 同理 |
| **修复后验收标准** | 库中 100 篇论文时，`list_papers` 返回 20 篇 + 总数提示；单次工具结果 < 2,000 token |

---

### BUG-26｜search_papers_by_metadata 与 list_papers 实现重复

| 项 | 内容 |
|---|---|
| **严重程度** | Medium |
| **分类** | Agent / 工具设计 |
| **文件路径** | `app/tools/paper_tools.py:30-63`（`list_papers`）<br>`app/tools/paper_tools.py:79-100`（`search_papers_by_metadata`） |
| **问题原因** | 两个工具调用**完全相同**的 `service.list_papers(keyword, category, year)`，仅输出格式不同（前者多行详细，后者单行摘要）。工具描述也高度重叠（"查看本地文献库里的论文" vs "按照标题、摘要、关键词、领域和年份检索本地文献库的元数据"） |
| **触发条件** | 任何需要查询本地文献库的 Agent 对话 |
| **实际影响** | ① 增加模型工具选择的噪声（17 个工具中 2 个功能相同）；② 浪费工具 schema 的上下文预算（17 个 schema ≈ 3,000+ token）；③ 模型可能随机选择，输出格式不可预测 |
| **验证方法** | 静态代码对比 |
| **是否已复现** | ❌ 未复现（静态确认，置信度 100%） |
| **最小修复建议** | 删除 `search_papers_by_metadata`；`list_papers` 的输出格式由 `detail: bool = False` 参数控制 |
| **修复后验收标准** | 工具数从 17 降到 16；模型在"查本地论文"类问题上稳定选择 `list_papers` |

---

## 四、已确认 Bug（Low）

| 编号 | 严重程度 | 分类 | 文件/位置 | 问题原因 | 触发条件 | 实际影响 | 验证方法 | 已复现 | 最小修复建议 | 验收标准 |
|---|---|---|---|---|---|---|---|---|---|---|
| **BUG-27** | Low | LLM / 用量统计 | `app/llm/client.py:235-246` | repeat-retry 在 `except` 块内执行（第 242 行），若重试也抛异常则 `_record_usage_error`（第 245 行）不执行 | repeat-loop 重试再次失败 | 失败调用的 token/耗时未计入 `usage.jsonl`，用量统计偏低 | 静态代码 | ❌ | 把重试逻辑移出 except 块，或在重试的 except 中也调 `_record_usage_error` | 失败调用在 `usage.jsonl` 中有记录 |
| **BUG-28** | Low | 任务管理 / 内存 | `app/api/task_manager.py:296-304` | `pending` 任务 `future.cancel()` 成功后直接 return，`_run` 永不执行，`finally` 的清理（第 273-275 行）不触发 → `_futures` 与 `_cancel_events` 残留 | 取消 pending 任务 | 每个被取消的 pending 任务泄漏 1 个 `Future` + 1 个 `Event`；长期运行内存缓慢增长 | 静态代码 | ❌ | `cancel` 成功分支显式 `self._futures.pop(task_id, None)` + `self._cancel_events.pop(task_id, None)` | 取消 1000 个 pending 任务后 `_futures` 为空 |
| **BUG-29** | Low | 任务管理 / 并发 | `app/api/task_store.py:250-254` | `append_progress` 先用独立连接读（`_progress_of`），再用另一连接写 → 读-改-写非原子 | 两个线程同时 `emit` 同一任务（当前 `emit` 在单任务线程内，风险低） | 可能丢失进度行 | 静态代码 | ❌ | 读-改-写放入同一连接同一事务 | 并发 emit 不丢行 |
| **BUG-30** | Low | API / 健康检查 | `app/llm/client.py:497-503` | `is_available()` 只检查 `/api/tags` 返回 200，不检查目标模型是否在列表中 | Ollama 在线但 `qwen3:4b` 未拉取 | `/api/v1/health` 报 "ok"，但所有推理失败；用户困惑 | 静态代码 | ❌ | `is_available(model=None)` 增加模型存在性检查 | 模型未拉取时 health 报 `degraded` + `ollama_hint` 说明 |
| **BUG-31** | Low | API / 鉴权 | `app/api/main.py:164,184` | `/api/v1/usage/summary` 与 `/api/v1/llm/preflight` 未挂 `Depends(require_api_key)`（其他端点都挂了） | 配置了 `PAPERFLOW_API_KEY` 后 | ① 用量信息泄漏（模型/任务/token 统计）；② `/llm/preflight` 可被外部触发推理消耗资源 | 静态代码（对比其他 router 的 `dependencies=[Depends(require_api_key)]`） | ❌ | 两个端点加 `dependencies=[Depends(require_api_key)]` | 配置 API Key 后无 Key 访问返回 401 |
| **BUG-32** | Low | LLM / 上下文 | `app/rag/retriever.py:96` | `build_evidence_context` 输出 `页码：{item['page']}`，`Evidence.page` 可能为 None | chunk metadata 缺 `page` 字段（老向量） | 提示词中出现"页码：None"，模型可能据此编造页码 | 静态代码 | ❌ | `page` 为 None 时输出"页码：未知" | 提示词不出现 "None" |
| **BUG-33** | Low | Memory / 性能 | `app/memory/manager.py:28-85,104-118` | `retrieve_memories` 对每条记忆调 `embed_text`（O(N) 全量扫描，每次 15-20ms HTTP）；`extract_and_update_memories` 把**全部**记忆塞进 prompt | 记忆数量增长（当前 1 条） | 100 条记忆 → 检索 2s + prompt 膨胀 5,000 token | 静态代码 + 性能推算 | ❌ | 记忆表加 `embedding` 索引列（已存 JSON）+ 检索加 `LIMIT`；prompt 中记忆限制 top-5 | 100 条记忆时检索 < 200ms |
| **BUG-34** | Low | 前端 / 展示 | `app/library/library_service.py:543-545`<br>`frontend/src/components/PaperDetailDrawer.tsx:185-190` | `_structured_highlights` 硬编码 4 个字段（research_problem/methodology/contributions/limitations） | 任何论文详情页 | 10 个字段中 6 个无 UI；不展示证据引文与页码 | 静态代码 | ❌ | 遍历 `analysis.iter_fields()` 全部字段；详情页增加证据折叠面板 | 10 个字段全部可见；证据 quote 可见 |
| **BUG-35** | Low | Memory / 可用性 | 无前端页面 | 长期记忆无管理界面 | 记忆错误或用户想删除 | 记忆不可见、不可删；错误记忆会持续影响对话 | 静态（前端路由清单无 memory） | ❌ | 新增 `/api/v1/memory` CRUD + 前端列表页 | 用户可查看/删除记忆 |
| **BUG-36** | Low | 安全 / SSRF | `app/download/downloader.py:151-176` | `check_url_allowed` 只校验 scheme（http/https），**不过滤内网/元数据地址**（`127.0.0.1`、`169.254.169.254`、`10.0.0.0/8`） | 下载 URL 指向内网（URL 来自检索源，正常情况不会；但上游数据源被污染或用户构造候选时可能） | 可读取本机服务响应（如 `http://127.0.0.1:11434/api/tags`）或云元数据 | 静态代码 | ❌ | 增加内网地址黑名单（`ipaddress.ip_address().is_private/is_loopback/is_link_local`） | 下载内网 URL 返回明确错误 |
| **BUG-37** | Low | 安全 / 路径 | `app/api/routers/imports.py`<br>`app/library/folder_import.py:127-141` | `scan_folder(folder)` 接受**任意路径**，无白名单 | API 绑定非回环地址 + 未设 API Key（`main.py:33-38` 有警告） | 可扫描/导入服务器任意可读目录的 PDF（信息泄漏 + 资源消耗） | 静态代码 | ❌ | 增加 `PAPERFLOW_IMPORT_ROOTS` 白名单（默认空=不限制，保持兼容） | 非白名单路径返回 422 |
| **BUG-38** | Low | 死代码 | 见 §1.4（1,925 行） | 旧 Graph + 旧 RAG 链路形成自我引用闭环，0 外部引用；含两套 chunk ID 公式 | 维护时误改；用户运行旧 CLI | 维护成本；BUG-14 的根因 | 静态引用分析 | ✅（引用计数为 0 已确认） | 删除 19 个文件 | `app/` 行数减少 1,925；`pytest` 全绿 |
| **BUG-39** | Low | 前端 / SSE | `frontend/src/hooks/useTaskEvents.ts:110-119` | `JSON.parse(frame.data)` 无 try/catch | 后端返回非 JSON（如错误页） | 抛异常被外层 catch → 误判为网络问题，触发 3 次重连后放弃 | 静态代码 | ❌ | `JSON.parse` 包 try/catch，非 JSON 帧跳过并记 warning | 非 JSON 帧不触发重连 |
| **BUG-40** | Low | 命名 | `app/memory/inspect_memoty.py` | 文件名拼写错误（`memoty` → `memory`） | — | 可读性 | 静态 | ✅ | 重命名或删除（死代码） | — |
| **BUG-41** | Low | 配置 / 无效配置 | `app/api/config.py:50,65`<br>`app/api/task_store.py:227` | `ApiSettings.progress_max_lines` 被读取（`config.py:65`）但**从未传给 `TaskStore`**；`TaskContext.emit`（`task_manager.py:51-56`）调 `update(append_progress=...)` 用默认 `progress_limit=200` | 用户设置 `PAPERFLOW_API_PROGRESS_MAX_LINES` | 配置项完全无效，用户以为生效 | 静态代码（grep 确认 `progress_max_lines` 只出现在 config.py） | ✅（grep 确认） | `TaskContext` 持有 `progress_limit`，`emit` 时传入 | 设置环境变量后 `progress` 数组长度按配置变化 |

---

## 五、高风险潜在 Bug（未安全复现）

| 编号 | 严重程度 | 文件/位置 | 问题原因 | 触发条件 | 实际影响 | 未复现原因 | 最小修复建议 |
|---|---|---|---|---|---|---|---|
| **POT-01** | High | `app/api/services/api_service.py:173-180`（`_run_with_timeout`） | 搜索超时后 `future.cancel()` 无法终止已运行的线程（Python 线程无法强制终止），线程继续执行 `search_service.search(search_query, save=True)` → 继续写 `data/candidates/*.json` | 搜索超 90s | 超时返回 504，但后台继续检索并写文件；用户重试导致重复检索 + 重复候选文件 | 会写生产 `data/candidates/` | 超时后标记任务为"孤儿"并在完成时清理；或改用可中断的检索（分源超时） |
| **POT-02** | Medium | `app/api/services/api_service.py:665-718`（`_run_pipeline`）+ `app/workflow/services.py:build_services` | 每次 pipeline 任务都调 `build_services(config)` → `registry.initialize()` + `manager.initialize()` + `analysis_store.initialize()` + `classification_store.initialize()` + `config.ensure_dirs()` → **每次任务执行 4 组 DDL + mkdir** | 每次 pipeline 任务 | 与 BUG-12 叠加：任务启动即写生产库；2 个并发 pipeline 任务会竞争写锁 | 会写生产库 | `build_services` 改为接收已初始化的 services（复用 `PaperFlowApi` 单例）；或把 DDL 移到进程启动 |
| **POT-03** | Medium | `app/services/paper_ingestion_service.py:322-420`（`ingest_pdf`） | 三步（`register_paper` → `_write_vectors` → `update_index_status`）无事务。进程在步骤 5/6 崩溃 → 记录存在、`index_status='processing'`、向量不完整 | 导入过程中进程崩溃/断电 | 半完成记录；`LibraryService.health()` 能检测但未接入 API，无自动恢复 | 需制造崩溃 | 启动时扫描 `index_status='processing'` 且 `updated_at` 超时的记录，标记 `failed` 并提示 reindex |
| **POT-04** | Medium | `app/llm/client.py:446-495`（`_send`）+ `app/llm/usage.py` | `_record_usage` 写 `usage.jsonl` 无锁；多线程并发写同一文件 | 高并发推理 | JSON 行可能交错损坏（`jsonl` 解析失败） | 需高并发压测 | `UsageTracker.record` 加 `threading.Lock` |
| **POT-05** | Medium | `app/assist/retrieval.py:136-143`（`_collect_cache`） | 缓存的 `list[Evidence]` 对象被 `merge_evidence`（`retrieval.py:252`）**就地修改 `evidence_id`**，污染缓存内容 | 中文问题重复提问（缓存命中 + 再次 merge） | 理论上 `evidence_id` 与 prompt 中的编号可能不一致；本次分析认为因合并确定性，风险较低 | 需构造特定查询序列 | `merge_evidence` 创建 `Evidence` 副本而非就地修改；或缓存时深拷贝 |

---

## 六、待验证问题

| 编号 | 文件/位置 | 问题 | 需验证条件 |
|---|---|---|---|
| **TBD-01** | `app/api/task_manager.py:323-341`（`resume`）+ `app/workflow/graph.py` | pipeline 断点恢复的 checkpoint 与 resume 状态一致性 | 需构造中断的 pipeline 任务（会写数据库） |
| **TBD-02** | `app/llm/providers/{openai_compatible,anthropic,gemini}.py` | 3 个云端适配器零运行验证 | 需云端 API Key（约束禁止） |
| **TBD-03** | `app/assist/{deep_reading,research}.py` | 深度阅读/相关工作是否在 API 路径上（本次未找到 API 端点） | 需确认是否有未文档化的入口 |

---

## 七、误报/非 Bug（经检查排除）

| 编号 | 疑似问题 | 排除理由 |
|---|---|---|
| **FP-01** | `app/rag/vector_store.py:30` `_key` 使用 `hashlib` 但 `import hashlib` 在第 79 行（模块末尾） | `_key` 只在运行时（`embed_query`/`embed_documents`）被调用，此时模块已完全加载，`hashlib` 已在模块命名空间。**不会 NameError**。代码风格问题，非 Bug |
| **FP-02** | 前端 `client.ts` 默认 `timeout: 30_000` 与后端 `qa_timeout=180`/`search_timeout=90` 不匹配 | 各 API 模块已覆盖：`qa.ts` 300s、`search.ts` 90s、`agent.ts` 600s、`download`/`pipeline`/`compare` 20s。**已正确处理** |
| **FP-03** | `app/api/task_store.py:298-319` `mark_interrupted_on_startup` 中 `cursor.rowcount` 在 `with` 块外访问 | `with self._connect()` 的 `finally` 关闭连接，但 `sqlite3.Cursor.rowcount` 是缓存属性，连接关闭后仍可访问。**不会抛异常** |
| **FP-04** | `app/llm/base.py` 的 `structured_output` 只检查必填字段存在性，不做完整 JSON Schema 校验 | 代码注释已明确说明这是**有意的分层设计**（"模型层保证是 JSON，业务层保证是合法的业务对象"），且业务层确实用 Pydantic 校验。**设计决策，非 Bug** |
| **FP-05** | `app/api/main.py:180` `__import__("app.llm.router", fromlist=["get_router"])` 动态导入 | 可读性差但功能正确。**代码风格问题，非 Bug** |
| **FP-06** | `OllamaClient` 未继承 `BaseProvider`，`chat_detail` 签名不同（`format` vs `json_mode`） | `OllamaClient` 是既有类，`OllamaProvider`（`providers/ollama_provider.py`）作为适配器包装它并统一签名。**适配器模式正确，非 Bug** |

---

## 八、主要故障链路

### 链路 1：Agent 对话失败链（BUG-01 + BUG-18 + BUG-19）
```
Ollama 抖动 / embedding 模型缺失
 → memory_save_node 的 llm.invoke 抛异常（无保护）
 → LangGraph 图执行失败
 → agent_service.chat except Exception → {"success": false, "steps": []}   ← 工具轨迹全丢
 → routers/agent.py 返回 HTTP 200 + success=false
 → 前端 client.ts 判为 INVALID_ENVELOPE → 丢弃 error_code/message
 → 用户看到"后端返回了非成功响应"
```
**后果**：用户完全无法诊断；已执行的副作用（下载、修改元数据）不可见。

### 链路 2：任务状态污染链（BUG-03 + BUG-04）
```
FastAPI 启动（lifespan 建 _api 实例 A）
 → 用户发起 pipeline 任务（实例 A 的 TaskManager 管理）
 → 用户在 Agent 对话说"搜一下 XXX"
 → paper_tools._api_service() 建实例 B → initialize() → recover_interrupted()
 → UPDATE api_tasks SET status='failed' WHERE status IN ('pending','running')   ← 误杀
 → 前端显示任务失败，但后台仍在执行
 → 同时 progress 超过 200 行后 SSE 游标失效（BUG-04），前端看不到任何进度
 → 用户以为任务卡死，重新提交 → 重复下载/重复入库
```

### 链路 3：引用页码错误传播链（BUG-02 + BUG-23 + BUG-17）
```
Qwen3:4B 结构化抽取 → 标注 pages=[1]（实际 p3-p8）
 → verify_evidence 发现 matched_page=2，但只设 verified=True，不回写 pages
 → save_analysis 存 pages=[1] + verified=True
 → 详情页展示 p1（错误）
 → citations_from_analysis_field 用 evidence.page or default_page = 1
 → 深度阅读/多论文比较输出"第 1 页"（错误）
 → 跨论文重定位时 quote 来自论文 B 但仍标 verified=True（BUG-23）
 → 数值校验误杀合法事实（BUG-17）
 → 用户信任错误引用
```
**这是"引用真实性"的核心缺陷链**：引文文本真实，但页码不可靠。

### 链路 4：显存与并发失控链（BUG-05 + BUG-08 + BUG-20）
```
用户发起 Agent 对话（ChatOllama，不受 _LOCAL_SEMAPHORE 保护）
 + 后台 pipeline 分析任务（OllamaClient，受保护）
 → 两个推理并发 → 6GB 显存 OOM / CPU offload
 → 推理速度下降 10-100 倍
 → Agent 无请求级超时（BUG-08）→ 占用 FastAPI 线程池 40 分钟
 → 线程池耗尽 → /api/v1/health 也无响应
 → 若 Agent 调用 import_local_folder_confirmed（BUG-20）→ 同步阻塞数十分钟
```

### 链路 5：输入截断幻觉链（BUG-16 + BUG-21 + BUG-25）
```
用户设置 PAPERFLOW_ANALYSIS_CONTEXT_CHARS=64000（或库中论文增多使 list_papers 返回巨量文本）
 → 输入超 8192 token
 → Ollama 静默截断（无标志）
 → 模型行为退化，输出偏离 schema / 幻觉
 → 无输入长度检查 → 无警告
 → 用户看到"模型答错了"，实际是输入被截断
```

---

## 九、代码质量与稳定性分析

### 9.1 异常处理质量

| 模式 | 评价 | 实例 |
|---|---|---|
| ✅ **优秀** | 业务层不抛异常，返回带状态的结果 | `AnalysisService.analyze`（6 种状态）、`QAService.ask`（拒答分支）、`EvidenceRetriever.collect`（`last_error`） |
| ✅ **优秀** | 错误码归一化，不解析错误文本 | `LLMError.code`（11 种）、`ApiError`（30 种）、`map_llm_error` |
| ✅ **优秀** | 失败时清理副作用 | `ingest_pdf` 失败时删除已写向量 + 标 `failed`；`LibraryService.delete` 先删向量再删库 |
| ⚠️ **不足** | 异常捕获过宽导致错误语义丢失 | `api_service.qa` 把 JSON 解析失败包装成 Ollama 连接错误（BUG-10） |
| ⚠️ **不足** | 静默降级不记日志 | `agent_nodes._resolve_client` 的 `except Exception` 用 `print` 而非 `logger`（BUG-06） |
| ❌ **缺陷** | 关键路径无异常保护 | `memory_save_node`（BUG-01）、`memory_retrieve_node` |
| ❌ **缺陷** | 异常后丢弃已成功的结果 | `agent_service.chat` 的 `steps: []`（BUG-01） |

### 9.2 资源管理

| 资源 | 状态 |
|---|---|
| SQLite 连接 | ✅ `paper_registry`/`library_service`/`task_store`/`analysis_store` 都用 `@contextmanager` + `finally: close()`；❌ `memory/store.py` 未修复（BUG-11） |
| Chroma 客户端 | ✅ 进程级单例（`get_vector_store`）；⚠️ `PaperIngestionService` 自建第二个客户端 |
| HTTP Session | ✅ `OllamaClient` 复用 Session；⚠️ 无 `close()` 方法（进程级单例，影响小） |
| 线程池 | ✅ `TaskManager` + `PaperFlowApi._sync_executor` 都有 `shutdown`；❌ `paper_tools._api_service` 创建第二个未管理的线程池（BUG-03） |
| 文件句柄 | ✅ `fitz.open` 都用 `with`；`_extract_metadata` 显式 `doc.close()` |
| 临时文件 | ✅ 未发现残留（`test_download.py` 用 `TemporaryDirectory`） |

### 9.3 并发安全

| 组件 | 状态 |
|---|---|
| `TaskManager.submit` | ✅ 锁内二次检查幂等键 |
| `ModelRouter._cache` | ✅ `RLock` + `setdefault` 处理并发 |
| `PaperFlowApi._built` | ✅ 双重检查锁 |
| `REQUESTED_MODEL_CONFIG_ID` | ❌ 全局变量，并发串模型（BUG-07） |
| `TaskStore.append_progress` | ⚠️ 读-改-写非原子（BUG-29） |
| `UsageTracker.record` | ⚠️ 无锁写 jsonl（POT-04） |
| `_local_slot` 信号量 | ✅ 正确；但被 legacy 链路绕过（BUG-05） |
| SQLite 写锁 | ✅ `busy_timeout=15000` + WAL；但 `PaperRegistry.__init__` 的 DDL 加剧竞争（BUG-12） |

### 9.4 类型与契约

| 问题 | 实例 |
|---|---|
| Pydantic Schema 与实际数据不匹配 | ✅ 未发现（`PaperAnalysis.from_llm_payload` 校验严格） |
| 返回值与调用方预期不一致 | ❌ `get_task_status` 读 `duration`（BUG-22）；`_outcome_from_analysis` 漏 `evidence_passed`（BUG-09） |
| 前后端契约不一致 | ❌ `agent_chat` 失败响应（BUG-18）；`paper_detail` 的 `analysis_json` 被置 None 但前端未展示完整字段（BUG-34） |
| 配置项读取但未使用 | ❌ `progress_max_lines`（BUG-41） |
| 注释与实现矛盾 | ❌ `agent_nodes.py:30`（ContextVar vs global，BUG-07）；`citation.py:152`（"不能当作证据" vs 仍返回 fact，BUG-23）；`client.py:117-120`（"上下文足够" vs 实测 8192，BUG-16） |

### 9.5 代码规模与复杂度

| 文件 | 行数 | 评价 |
|---|---|---|
| `app/api/services/api_service.py` | 1,187 | ⚠️ 单文件承担全部业务编排（10 类任务执行体 + Dashboard + 搜索 + 文献库 + QA） |
| `app/library/library_service.py` | 1,196 | ⚠️ 职责过多（CRUD + 检索 + 一致性体检 + 修复 + GC） |
| `app/analysis/analysis_service.py` | 741 | ✅ 职责清晰 |
| `app/assist/qa.py` | 384 | ✅ 职责清晰 |
| `app/tools/paper_tools.py` | 609 | ⚠️ 17 个工具 + 单例管理混在一起 |
| 死代码 | 1,925（5.2%） | ❌ 应清理（BUG-38） |

---

## 十、测试执行情况

### 10.1 执行结果

| 测试文件 | 用例数 | 结果 | 备注 |
|---|---|---|---|
| `test_analysis.py` | — | ✅ 通过 | 含 PyMuPDF 合成 PDF |
| `test_classification.py` | — | ✅ 通过 | — |
| `test_library.py` | — | ✅ 通过 | — |
| `test_ccf.py` | — | ✅ 通过 | — |
| `test_cost.py` | — | ✅ 通过 | — |
| `test_legacy_compat.py` | — | ✅ 通过 | — |
| **第一批小计** | **186** | ✅ **全部通过** | — |
| `test_workflow.py` | — | ✅ 通过 | — |
| `test_assist.py` | — | ✅ 通过 | — |
| **第二批小计** | **98** | ✅ **全部通过** | — |
| `test_discovery.py` | — | ✅ 通过 | 假客户端，不触网 |
| `test_download.py` | — | ✅ 通过 | — |
| `test_ccf_download_filter.py` | — | ✅ 通过 | — |
| **第三批小计** | **124** | ✅ **全部通过** | — |
| `test_papers_api.py` | — | ✅ 通过 | `TestClient` 不进入 lifespan |
| `test_models.py` | — | ✅ 通过 | `tempfile` 隔离 |
| **第四批小计** | **47** | ✅ **全部通过** | — |
| `test_observability.py`（排除 `TestLogEvent`） | 10 | ✅ 通过 | 1 例 deselected |
| `test_services.py`（排除 `test_defaults_unchanged`） | 8 | ✅ 通过 | 1 例 deselected |
| `test_llm_client.py` | 7 | ✅ 通过 | 全 mock，但触发 usage 追加 |
| **第五批小计** | **25** | ✅ **全部通过** | — |
| **合计执行** | **480** | ✅ **全部通过** | — |

### 10.2 未执行的测试

| 测试 | 用例数 | 未执行原因 | 类型 |
|---|---|---|---|
| `tests/test_models_api.py` | 11 | `TestClient.__enter__()` 触发 lifespan → `init_state` → 生产库 DDL + `recover_interrupted()` UPDATE 生产 `api_tasks.sqlite` | **安全约束** |
| `tests/test_observability.py::TestLogEvent` | 1 | `log_event` 追加到生产 `data/api/logs/events.jsonl` | **安全约束** |
| `tests/test_services.py::test_defaults_unchanged` | 1 | `PaperIngestionService()` → `PaperRegistry()` 生产库 DDL | **安全约束** |

**注意**：这 13 个用例**不是环境阻塞，而是主动放弃**——它们会修改生产数据（BUG-24）。

### 10.3 静态分析

| 工具 | 结果 |
|---|---|
| AST 语法检查（173 个 `.py`） | ✅ **0 错误** |
| 前端 `tsc --noEmit` | ✅ **0 错误** |
| 前端 `vitest`（9 例） | ✅ **全部通过** |
| Ruff | ⚠️ 未执行（未确认是否安装；不安装新依赖） |
| mypy | ⚠️ 未配置（项目无 `mypy.ini`/`pyproject.toml` 配置） |
| ESLint | ⚠️ 未执行（`package.json` 无 lint 脚本） |

### 10.4 环境阻塞项

| 项目 | 状态 |
|---|---|
| Python 环境 | ✅ `D:\anaconda3\envs\local-agent`（3.11.18）可用 |
| pytest | ✅ 9.2.0 |
| Ollama | ✅ 在线，`qwen3:4b` + `nomic-embed-text` 已拉取 |
| 前端 `node_modules` | ✅ 存在 |
| 云端模型 API Key | ❌ 未配置（约束禁止调用） |
| Ruff / mypy / ESLint | ⚠️ 未安装/未配置 |

---

## 十一、建议修复顺序

详见 `BUG_FIX_PRIORITY.md`。摘要：

| 阶段 | Bug | 理由 |
|---|---|---|
| **第 1 批（数据正确性）** | BUG-02（页码持久化）、BUG-03（双单例）、BUG-09（evidence_passed） | 影响引用真实性与任务状态正确性；修复成本低 |
| **第 2 批（Agent 可用性）** | BUG-01（记忆隔离）、BUG-05（并发闸门）、BUG-06/07（模型选择）、BUG-08（超时） | Agent 层 6 个 High 级缺陷 |
| **第 3 批（可观测性）** | BUG-04（SSE 进度）、BUG-18（错误契约）、BUG-10（错误语义）、BUG-19（工具反馈） | 用户可见性问题 |
| **第 4 批（数据一致性）** | BUG-13（embedding 守卫）、BUG-14（chunk ID）、BUG-16（输入长度）、BUG-23（跨论文引用）、BUG-17（数值校验） | 长期可靠性 |
| **第 5 批（工程卫生）** | BUG-24（测试隔离）、BUG-11（连接泄漏）、BUG-12（DDL 副作用）、BUG-38（死代码）、其余 Low | 技术债 |

---

## 十二、审计局限

1. **未执行 13 个会写生产数据的测试**（`test_models_api.py` 等），这些路径仅静态分析
2. **未动态复现 BUG-01/03/04/05/06/07/08**（需制造 Ollama 失败、并发、长时间运行或写生产库），均为静态代码确认，置信度 85-100%
3. **未验证云端模型适配器**（约束禁止）
4. **未运行 Ruff/mypy/ESLint**（不安装新依赖）
5. **未做性能压测**，性能数据来自项目既有报告与本次单点实测
6. **BUG-02 的修复方案未验证**（`Evidence.page` 字段在生产库中全为 None，回写逻辑需确认）
7. **POT-01~05 与 TBD-01~03 未复现**，需特定环境或破坏性操作
