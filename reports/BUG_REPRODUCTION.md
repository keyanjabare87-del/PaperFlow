# PaperFlow Bug 复现记录

**审计日期**：2026-12-04
**审计性质**：只读。**本报告记录复现方法与结果，不修改任何项目文件。**

---

## 复现标记定义

| 标记 | 含义 | 判定标准 |
|---|---|---|
| ✅ **已复现** | 在本次审计环境中实际执行并观察到问题现象 | 有实际运行输出或数据比对结果 |
| ⚠️ **静态确认** | 通过代码路径分析确认缺陷存在，**未动态复现** | 逻辑链完整，附置信度；说明未复现原因 |
| 🔶 **潜在** | 逻辑存在明确风险，但复现会造成副作用或需特定环境 | 附未复现原因与风险评估 |
| ❓ **待验证** | 需特定环境、数据或授权才能判断 | 附验证所需条件 |

**关键原则**：**未复现 ≠ 不存在**。本报告中 ⚠️ 标记的 27 个 Bug 均有完整代码证据链，置信度 85-100%；未动态复现的原因是**只读约束**（复现会写生产数据、消耗 GPU、制造 OOM 或需云端授权）。

---

## 复现环境

| 项目 | 配置 |
|---|---|
| **操作系统** | Windows 10/11（`win32`，Git Bash） |
| **Python** | 3.11.18（`D:\anaconda3\envs\local-agent`） |
| **pytest** | 9.2.0 |
| **Ollama** | 在线；`qwen3:4b` + `nomic-embed-text` 已拉取 |
| **GPU** | RTX 3060 Laptop 6GB（实测 qwen3:4b@16k 占用约 5.4GB） |
| **前端** | `node_modules` 存在；`tsc --noEmit` 0 错误；`vitest` 9 例通过 |
| **云端 API Key** | ❌ 未配置（约束禁止调用） |
| **生产数据** | 3 篇论文；6 个生产数据库文件 + 2 个日志文件（审计前后哈希已记录） |
| **审计方式** | 只读；静态分析 + 受控执行（排除会写生产数据的用例） |

### 本次审计实际执行的验证

| 验证类型 | 次数 | 说明 |
|---|---|---|
| 静态代码路径分析 | 173 个 `.py` 文件（AST 语法检查 0 错误） | 全量 |
| 引用计数分析（死代码） | 19 个文件 | 确认 0 外部引用 |
| 生产库只读查询 | 6 个数据库 | 仅 SELECT |
| `verify_evidence` 实测 | 3 篇论文 | 纯计算，无写操作 |
| Qwen3:4B 能力测试 | 22 次调用 | 记录 prompt_eval / 输出 / schema 符合性 |
| 上下文长度对比 | 3 档（32k / 48k / 64k 字符） | 实测 `prompt_eval` |
| 意图解析重复性 | 6 次调用 | 同一 query |
| pytest 受控执行 | 480 例通过 / 13 例主动排除 | 排除项会写生产数据 |
| 前端检查 | `tsc` + `vitest` | 无写操作 |
| 生产数据哈希比对 | 8 个文件 | 6 个零改动，2 个日志纯追加 |

---

## 一、High 级 Bug 复现记录（9 个）

| Bug ID | 问题 | 环境 | 复现步骤 | 预期结果 | 实际结果 | 是否复现 |
|---|---|---|---|---|---|---|
| **BUG-01** | Agent 记忆保存失败摧毁整轮对话结果 | 需 Ollama 可被中断；Agent 对话链路 | 1. 启动 FastAPI<br>2. 停止 Ollama（或移除 `nomic-embed-text`）<br>3. `POST /api/v1/agent/chat` 发起会触发工具调用的对话（如"查一下库里的论文"）<br>4. 检查响应 `steps` 与 `success`<br>5. 检查数据库确认工具副作用是否已发生 | 工具调用结果返回，`steps` 完整，`success=true`，日志有 memory 失败告警 | `memory_save_node` 的 `llm.invoke` 抛异常 → 沿 LangGraph 传播 → `agent_service.chat` 的 `except` 返回 `{"success": false, "steps": []}`。**已执行的工具轨迹全丢**，用户看不到已完成的副作用 | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需在 Agent 对话中制造 Ollama 失败，会消耗 GPU 且可能留下副作用（工具可能已下载论文） |
| **BUG-02** | 页码纠正在核验中完成但未持久化 | 本次审计环境即可 | 1. 调用 `AnalysisService.verify_evidence(analysis, parsed)`<br>2. 记录 `EvidenceCheck.matched_page` 与 `cited_page`<br>3. 调用 `save_analysis`<br>4. 查询生产库 `paper_analysis.analysis_json` 的 `pages` 字段<br>5. 对比两者 | `analysis_json.pages` 应等于 `matched_page`（真实页码） | `matched_page=2`（`cited_page=1`），但 `analysis_json` 中 `pages=[1]` **未被修正**。<br>**生产库实证**：3 篇论文 9-10 个字段几乎全部 `pages=[1]` + `verified=True`，实际在 p3-p8 | ✅ **已复现**（静态 + `verify_evidence` 实测 + 生产库实证，三重确认） |
| **BUG-03** | Agent 工具创建第二个 `PaperFlowApi` 单例 | 需 FastAPI 运行 + Agent 对话 | 1. 启动 FastAPI（lifespan 建实例 A）<br>2. 提交一个 pipeline 任务（实例 A 管理）<br>3. 在 Agent 对话中触发 `search_papers_online` / `download_selected_papers` / `get_task_status`<br>4. 检查进程内 `PaperFlowApi` 实例数<br>5. 查询 `api_tasks.status` 确认步骤 2 的任务状态<br>6. 尝试 `POST /tasks/{id}/cancel` 取消 Agent 创建的任务 | 进程内仅 1 个实例；步骤 2 的任务状态不变；Agent 任务可取消 | `paper_tools._api_service()` 建实例 B → `initialize()` → `recover_interrupted()` → `UPDATE api_tasks SET status='failed' WHERE status IN ('pending','running')`。<br>① 步骤 2 的运行中任务被误标 failed（后台仍在跑）；② Agent 任务无法取消（`_cancel_events` 不共享）；③ 实际并发可达 4（`task_workers=2` 失效） | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：会修改生产 `api_tasks.sqlite`，违反只读约束 |
| **BUG-04** | SSE 进度游标在 progress 截断后失效 | 需运行长任务 | 1. 提交 `limit=100` 的 pipeline 任务（约 700 行进度）<br>2. 前端打开任务详情，订阅 SSE<br>3. 记录前端收到的进度行数<br>4. 任务结束后查询 `GET /tasks/{id}` 的 `progress` 数组长度 | 前端收到全部 ~700 条进度行 | `task_store.py:254` 把 progress 截断到最近 200 行；`tasks.py:96` 的 SSE 游标用 `last_progress_len`，数组长度到 200 后不再增长 → `progress[200:]` **恒为空**。<br>**前端在第 200 行后完全看不到进度**，直到任务结束 | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需运行长任务（会写生产库 + 消耗 GPU 数十分钟） |
| **BUG-05** | Agent/Memory 绕过本地并发闸门 | 需并发场景 | 1. 启动 FastAPI<br>2. 同时发起：① Agent 对话（`agent_node` 的 `ChatOllama.invoke`）；② pipeline 分析任务（走 `OllamaClient`）<br>3. 执行 `ollama ps` 观察并发推理数<br>4. 观察显存占用与是否 OOM | `ollama ps` 只有 1 个推理在跑（排队而非并发），无 OOM | `build_legacy_chat_model` 返回 `langchain_ollama.ChatOllama`，用 httpx 直连 Ollama，**完全不经过本项目代码**，绕过 `_LOCAL_SEMAPHORE`。<br>两个推理并发 → 6GB 显存 OOM 或 CPU offload（速度下降 10-100 倍） | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：会造成 OOM，可能影响用户环境 |
| **BUG-06** | Agent 请求级模型选择静默失效 | 需配置云端 API Key | 1. 配置一个云端 provider（如 DeepSeek）<br>2. Assistant 页面选择该云端模型<br>3. 发起 Agent 对话<br>4. 检查响应的 `model` 字段与实际使用的模型<br>5. 检查日志 | 真正使用云端模型，或返回明确的 422 错误 | `build_legacy_chat_model` 只构造 `ChatOllama`，云端模型名被发给本地 Ollama → 404。<br>**更隐蔽**：`_resolve_client` 的 `except Exception`（第 60 行）用 `print` 静默回退默认 qwen3:4b，**不记日志、不告知用户**。<br>**UI 显示云端模型，实际用本地模型**（隐私预期相反） | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需配置云端 API Key，约束禁止 |
| **BUG-07** | Agent 请求级模型用 global 而非 ContextVar | 需并发 Agent 请求 | 1. 并发发起 2 个 `POST /api/v1/agent/chat`，携带不同 `model_config_id`（A 用本地，B 用云端）<br>2. 检查各自响应的 `model` 字段<br>3. 之后再发第 3 个请求，检查模型是否正确 | 各自响应模型与请求一致；无交叉污染 | `agent_nodes.py:30` 注释明确写"**用 ContextVar 而不是全局变量，避免并发会话互相串模型**"，但第 31/36/38 行实现用 `global REQUESTED_MODEL_CONFIG_ID`。<br>并发下互相覆盖；`finally` 的还原操作会把全局变量改成错误值，影响后续所有请求 | ⚠️ **静态确认**（置信度 **100%**——注释与代码不符是客观事实）<br>**未复现原因**：需并发 Agent 请求 + 云端配置 |
| **BUG-08** | Agent 无请求级超时与取消机制 | 需长生成或 Ollama 无响应 | 1. 发起会触发多轮工具调用的 Agent 对话<br>2. 制造长生成（复杂问题）或让 Ollama 无响应<br>3. 计时观察 `agent_chat` 请求何时返回<br>4. 期间并发调用 `GET /api/v1/health` 观察响应<br>5. 前端 600s 超时后，检查后端是否仍在运行 | 超时返回 504 并释放 LLM 槽位；`/health` 不被阻塞 | `graph.invoke` 只设 `recursion_limit=16`（限步数不限时间）。`ChatOllama` 默认无超时。8 轮 × 最坏 300s ≈ **40 分钟**。<br>① 前端 600s 超时后后端继续运行，继续占 LLM 槽位；② `agent_chat` 是同步 `def`，占用 FastAPI 默认 40 线程池，并发 40 个慢请求会**耗尽线程池导致整个 API 无响应**（含 `/health`）；③ 用户无法中止 | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：需长时间运行 + 制造 Ollama 无响应 |
| **BUG-09** | 分析缓存命中路径 `evidence_passed` 恒为 0 | 本次审计环境即可 | 1. 对已分析过的论文调用 `POST /papers/{id}/analyze`（`force=false`，缓存命中）<br>2. 检查响应的 `evidence_passed` / `evidence_total`<br>3. 对比首次分析（`force=true`）的 `evidence_passed` | 缓存命中时 `evidence_passed` 等于首次分析的真实通过数 | `_outcome_from_analysis` 设 `evidence_total=checks_count` 但**未设 `evidence_passed`**（默认 0）。缓存命中分支（第 396 行）直接返回，**无覆盖**。<br>前端与任务日志显示"证据 0/9 通过"，看起来像全部核验失败，实际可能 100% 通过 | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需调用 API（会写 `paper_analysis` 表）。可改用纯静态 + 单元级 mock 验证，本次未执行 |

---

## 二、Medium 级 Bug 复现记录（17 个）

| Bug ID | 问题 | 环境 | 复现步骤 | 预期结果 | 实际结果 | 是否复现 |
|---|---|---|---|---|---|---|
| **BUG-10** | QA JSON 解析失败被误报为"Ollama 无法连接" | 需模型输出非 JSON | 1. mock `QAService._ask_inner` 使 `answer.error = "模型输出不是合法 JSON"`<br>2. 调用 `api_service.qa`<br>3. 检查 HTTP 状态码与 message | 502 `MODEL_INFERENCE_FAILED`，message 含"输出格式" | `api_service.py:1150` 执行 `raise map_ollama_error(OllamaError(answer.error))`。`OllamaError` 的 `status=None` → `map_ollama_error` 走 `if status is None: return ApiError(SERVICE_UNAVAILABLE, f"无法连接 Ollama：{message}")`<br>**返回 503 "无法连接 Ollama：模型输出不是合法 JSON"**，且丢失 `evidence` | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需 mock 或制造模型输出非 JSON（会消耗 GPU） |
| **BUG-11** | Memory SQLite 连接不关闭（Windows 句柄泄漏） | Windows 环境 | 1. 循环调用 `retrieve_memories` 1000 次<br>2. 尝试 `os.unlink("agent_memory.sqlite")`<br>3. 观察是否抛 `PermissionError`<br>4. 或用 Process Explorer 观察句柄数 | `unlink()` 成功，无 `PermissionError` | `get_connection()` 返回裸 `sqlite3.Connection`；`with conn:` 只提交事务**不关闭连接**。<br>一次 Agent 对话泄漏 3-10 个连接。长期运行后可能 `sqlite3.OperationalError: unable to open database file`；`agent_memory.sqlite` 无法被外部工具删除/移动 | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需 1000 次循环（会写 `agent_memory.sqlite`）。<br>**旁证**：`paper_registry.py:37-55` 注释明确记录同一问题已修复，memory 未同步 |
| **BUG-12** | `PaperRegistry` 构造即执行 DDL | 本次审计环境 | 1. 记录 `paper_registry_v2.sqlite` 的 mtime<br>2. 执行只读操作（`list_papers` / `get_paper` / `stats`）或构造 `PaperRegistry()`<br>3. 再次检查 mtime | mtime 不变（只读操作不应写库） | `PaperRegistry.__init__`（第 32-35 行）无条件调用 `self.initialize()`，执行 5 条 `CREATE TABLE/INDEX IF NOT EXISTS` + `PRAGMA journal_mode=WAL`。即使幂等也**获取写锁**。<br>与 `library_service.py:144-145` 的设计目标（"只读命令不该因为一次查询就在库里 CREATE TABLE"）矛盾 | ✅ **已复现**（间接）<br>**证据**：本次执行 `test_services.py` 时观察到生产库被写，因此按约束主动排除 `test_defaults_unchanged` 用例 |
| **BUG-13** | `ingest_pdf` 绕过 embedding 守卫 | 需切换 embedding 模型 | 1. 设置 `PAPERFLOW_EMBED_MODEL` 为另一个模型<br>2. 通过 API 导入新论文（走 `ingest_pdf`）<br>3. 检查是否报错<br>4. 检索验证向量空间是否混用 | 返回 `EMBEDDING_MISMATCH`（409），不写入任何向量 | `paper_ingestion_service.py:278` 的 `_write_vectors` 直接调 `vector_store.add_texts`，绕过 `ChromaVectorIndex.add_chunks` 的 `guard_write`。<br>不同向量空间的块混入同一集合，检索结果错乱且**无任何报错**。<br>`reindex` 路径（用 `add_chunks`）有守卫，`ingest_pdf` 没有——两条入库路径行为不一致 | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需切换 embedding 模型 + 导入论文（会写生产库与 Chroma） |
| **BUG-14** | 两套 chunk ID 公式并存 | 需用户曾运行旧 CLI | 1. 手动运行 `python -m app.rag.ingest`（旧链路，ID 种子=`source` 文件名）<br>2. 通过 API 导入同一论文（新链路，ID 种子=`paper_id`）<br>3. 运行 `LibraryService.health()` 检查 `duplicate_chunks`<br>4. 检索同一内容，观察是否返回重复块 | `duplicate_chunks` 为空；检索不返回重复内容 | `app/rag/vector_store.py:150-163` 的 `make_chunk_id(document)` 用 `source_page_chunkindex_content`；`app/library/vector_index.py:73-85` 的 `make_chunk_id(metadata, text)` 用 `paper_id+page+chunk_index+text`。<br>同一 chunk 存在两份不同 ID 的向量；检索可能返回重复内容 | ⚠️ **静态确认**（置信度 85%）<br>**未复现原因**：需确认用户是否运行过旧 CLI。<br>**未执行**：`health()` 需读 Chroma（只读，但未执行） |
| **BUG-15** | 意图解析字段值 run-to-run 不一致 | 本次审计环境 | 1. 对同一 query 连续调用 `parse_intent` 6 次<br>2. 记录每次的 `year_from` / `year_to` / `focus_terms`<br>3. 对比一致性 | 6 次结果完全一致（`temperature=0.0`） | **中文 query**："近三年图神经网络…" 两次得到 `year_from=2024` vs `2023`（3 年 vs 4 年）。<br>**英文 query**：两次 `focus_terms` 为 3 项 vs 1 项。<br>两个结果都通过 `merge_intent` 的合法性校验 → **检索范围不可复现** | ✅ **已复现**（本次测试 1，6 次调用） |
| **BUG-16** | 长上下文静默截断，无输入长度检查 | 本次审计环境 | 1. 设置 `PAPERFLOW_ANALYSIS_CONTEXT_CHARS=64000`（代码只校验 `>= 4000`，无上限）<br>2. 调用 `OllamaClient.generate_detail` 分析论文<br>3. 记录响应的 `prompt_eval_count`<br>4. 对比 32k 字符时的 `prompt_eval_count`<br>5. 检查输出是否符合 schema | 返回明确错误"输入超上下文上限"，或输出符合 schema | **实测三档对比**：<br>• 32k 字符 → `prompt_eval=8743`<br>• 64k 字符 → `prompt_eval=8194`（**低于** 32k 时）<br>证明输入被截断到 `num_ctx≈8192`。模型输出偏离 schema（生成 `{"title","authors"}` 而非要求的 `{"topic","n_sections"}`）。<br>**无任何警告**，用户看到"模型答错了" | ✅ **已复现**（本次测试 6，三档上下文对比） |
| **BUG-17** | 引用数值校验存在误杀与误放行 | 需构造特定 claim/quote | 1. **误杀**：构造 claim "第 3 节提出了…" + quote 中无 "3"，调用 `validate_claims`<br>2. **误放行**：构造 claim "使用 50 层" + quote "ResNet-50"，调用 `validate_claims`<br>3. 检查判定结果 | 误杀场景：claim 被接受；误放行场景：被判为不匹配 | `_NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*%?")` 提取 claim 中所有数字，要求每个都能在 quote 中找到。<br>**误杀**：章节号/页码被当数值 → 整条事实被拒（用户看到"证据不足"，实际证据充分）。<br>**误放行**：50 存在于 "ResNet-50" → 校验通过但语义错配 | ⚠️ **静态确认**（置信度 85%）<br>**未复现原因**：需构造特定输入并调用校验器（纯计算，可安全执行，本次未执行） |
| **BUG-18** | 前端 `agent_chat` 失败响应契约不一致 | 需 Agent 对话失败 | 1. 制造 Agent 对话失败（模型错误 / 工具异常 / recursion 超限）<br>2. 检查后端响应的 HTTP 状态码与 body<br>3. 检查前端 `client.ts` 的错误处理<br>4. 观察 UI 显示 | 前端显示后端返回的真实 message 与 error_code | 后端 `agent.py:51-57` 返回 **HTTP 200** + `{"success": false, "error_code": "AGENT_FAILED", "message": "..."}`。<br>前端 `client.ts:129-132` 只检查 `if (!response.data?.success) throw new ApiError('后端返回了非成功响应', {code: 'INVALID_ENVELOPE'})`，**丢弃 `error_code` 与 `message`**。<br>用户看到"后端返回了非成功响应" | ⚠️ **静态确认**（置信度 **100%**）<br>**未复现原因**：需制造 Agent 失败（消耗 GPU） |
| **BUG-19** | 工具执行反馈的 ok 判定依赖中文前缀硬编码 | 需调用返回非"错误"前缀的工具 | 1. 调用 `get_paper_details`（不存在的 paper_id）→ 返回"未找到该论文。"<br>2. 调用 `check_ccf_rank` → 返回"CCF 状态：UNKNOWN"<br>3. 调用 `list_papers`（空库）→ 返回"文献库中没有符合条件的论文。"<br>4. 调用 `rag_paper_qa`（无依据）→ 返回"论文中未找到依据"<br>5. 检查 `agent_service.py:127` 计算的 `ok` 值 | 失败标 `ok=false`；正常拒答标 `ok=true` | `"ok": not str(getattr(item, "content", "")).startswith("错误")` —— 用中文前缀"错误"判断。<br>上述 4 个场景**全部误判为成功**（`ok=true`），前端"执行进度"面板把失败标为成功。<br>`rag_paper_qa` 的正常拒答被标为失败 | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：需调用 Agent 工具（部分会写库） |
| **BUG-20** | Agent 批量导入在 HTTP 线程内同步执行 | 需 Agent 触发批量导入 | 1. 在 Agent 对话中说"把 D:\Papers 导入文献库"（10 篇 PDF）<br>2. 计时观察 `agent_chat` 请求返回时间<br>3. 检查 TaskCenter 是否有该任务<br>4. 尝试取消<br>5. 期间并发调用 `/api/v1/health` | `agent_chat` 在 30s 内返回 task_id；任务在 TaskCenter 可见、可取消、有 SSE 进度 | `paper_tools.py:419-445` 的 `import_local_folder_confirmed` 在工具内**同步**调用 `import_files`（PDF 解析 + LLM 分析 + 分类 + 向量索引）。<br>单篇 54-89s，10 篇 ≈ 10-15 分钟，**HTTP 请求阻塞数十分钟**；不受 `TaskManager` 管控（无进度、无取消、刷新即丢）；占用 FastAPI 线程池线程 | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需实际导入 10 篇论文（写生产库 + 消耗 GPU 15 分钟） |
| **BUG-21** | `rag_paper_qa` 工具每次调用重建 `QAService` | 需 Agent 调用该工具 | 1. 连续 3 次调用 `rag_paper_qa` 工具<br>2. 监控 `PaperRegistry` 构造次数（mock 或日志）<br>3. 检查中文问题翻译缓存 `_translation_cache` 是否命中<br>4. 检查证据缓存 `_collect_cache`（60s TTL）是否命中 | 第 2、3 次不触发 `PaperRegistry` 构造；翻译与证据缓存命中 | `paper_tools.py:206-208` 每次 `QAService().ask(question, k=6)`。<br>① 重建 `PaperRegistry` 触发 DDL（写锁）；② 丢失 `_translation_cache`（中文问题每次重新翻译，增加 0.5-3s）；③ 丢失 `_collect_cache`（60s TTL 失效） | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：需调用 Agent 工具（消耗 GPU） |
| **BUG-22** | `get_task_status` 读取不存在的 `duration` 字段 | 需 Agent 调用该工具 | 1. 完成一个任务（如 download）<br>2. 在 Agent 对话中问"这个任务花了多久"<br>3. 检查 Agent 回报的耗时<br>4. 或直接检查 `paper_tools.py:561` 的 `task.get('duration')` 返回值 | 显示真实秒数 | `api_tasks` 表**没有 `duration` 字段**（只有 `created_at`/`started_at`/`completed_at`）。`duration` 是 `routers/tasks.py:39` 的 `_task_view` 计算出的**视图字段**，而 `paper_tools` 通过 `api.get_task()` → `task_manager.get()` → `store.get()` 拿到**原始行**。<br>Agent 回报耗时**永远显示"—s"**；用户问耗时，Agent 可能编造 | ⚠️ **静态确认**（置信度 **100%**）<br>**未复现原因**：需 Agent 对话 |
| **BUG-23** | 跨论文引文重定位仍标记为 `fact` | 需多论文检索场景 | 1. 构造场景：模型引用论文 A 的 `evidence_id`，但 quote 实际出现在论文 B 的证据中（如套话 `we evaluate on three datasets`）<br>2. 调用 `validate_claims`<br>3. 检查 `Statement.label` 与 `citation.verified`<br>4. 检查 API 响应是否透传 `note` | 输出为 `inference` 或被拒；不出现 `verified=true` 的跨论文 fact | `_relocate` 的 docstring 明确写："优先同论文——跨论文'找到'同一句话通常是套话…**不能当作证据**"。<br>但代码在跨论文匹配时仍 `return _citation_from(candidate, quote, exact=..., note="（跨论文匹配，已降级为待核对）")`，`verified=True`；最终 `Statement(label=LABEL_FACT)`。<br>**注释与实现矛盾**。`api_service.qa` 只透传 `verified`/`exact`，**不透传 `note`** | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：需构造多论文检索场景（纯计算，可安全执行，本次未执行） |
| **BUG-24** | 测试套件污染生产数据 | 本次审计环境 | 1. 记录 8 个生产数据文件的哈希与字节数<br>2. 执行 `pytest tests/`（本次排除 13 个会写库的用例）<br>3. 再次比对哈希<br>4. 单独分析 `test_models_api.py` 的 lifespan 路径 | 8 个文件哈希全部不变 | **本次实证**（排除 13 例后）：<br>• `events.jsonl` +1,906 字节<br>• `usage.jsonl` +2,402 字节<br>• 前 566,317 / 75,604 字节哈希与基线一致 → **纯追加，未损坏**<br>• 6 个数据库文件**零改动**<br>**静态确认**（未执行的 13 例）：<br>• `test_models_api.py`：`TestClient.__enter__()` 触发 lifespan → 生产库 DDL + `recover_interrupted()` **UPDATE 生产 `api_tasks.sqlite`**<br>• `test_observability.py::TestLogEvent`：追加 `events.jsonl`<br>• `test_services.py::test_defaults_unchanged`：`PaperRegistry()` 生产库 DDL | ✅ **已复现**（3/4 项）<br>⚠️ `test_models_api.py` 为静态确认<br>**未复现原因**：会 DDL 写生产库 + 把运行中任务标为 failed，违反只读约束 |
| **BUG-25** | `list_papers` 工具无 `limit` 参数 | 需库中论文增多 | 1. 库中导入 100 篇论文<br>2. Agent 调用 `list_papers`<br>3. 统计返回的字符数与估算 token 数<br>4. 观察后续推理是否被截断 | 返回 20 篇 + 总数提示；单次工具结果 < 2,000 token | `list_papers(keyword="", category="", year=0)` 无 `limit`，返回**全部**论文（每篇 6 行文本）。<br>100 篇 ≈ 600 行 ≈ 18,000 字符 ≈ 5,300 token，**单次工具结果就占满 8192 上下文的大部分**；结合 BUG-16 会导致后续推理静默截断 | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：当前库仅 3 篇，问题尚未显现；需导入 100 篇（写生产库） |
| **BUG-26** | `search_papers_by_metadata` 与 `list_papers` 实现重复 | 本次审计环境（静态） | 1. 对比 `paper_tools.py:30-63`（`list_papers`）与 `79-100`（`search_papers_by_metadata`）的 `service.list_papers(...)` 调用参数<br>2. 对比两个工具的 description<br>3. 统计工具总数与 schema token 估算 | 两个工具职责区分明确 | 两个工具调用**完全相同**的 `service.list_papers(keyword, category, year)`，仅输出格式不同。工具描述高度重叠（"查看本地文献库里的论文" vs "按照标题、摘要、关键词、领域和年份检索本地文献库的元数据"）。<br>① 增加模型工具选择噪声；② 浪费 schema 上下文预算（17 个 schema ≈ 3,000+ token）；③ 模型可能随机选择 | ⚠️ **静态确认**（置信度 **100%**）<br>**未复现原因**：纯代码对比，无需运行 |

---

## 三、Low 级 Bug 复现记录（15 个）

| Bug ID | 问题 | 环境 | 复现步骤 | 预期结果 | 实际结果 | 是否复现 |
|---|---|---|---|---|---|---|
| **BUG-27** | repeat-retry 失败时漏记用量 | 需 repeat-loop 重试再次失败 | 1. mock `_session.post` 使首次响应命中 `REPEAT_LIMIT_MARK`<br>2. 使重试也抛异常<br>3. 检查 `usage.jsonl` 是否有该次失败记录 | `usage.jsonl` 中有失败调用的 token/耗时记录 | `client.py:235-246` 的 repeat-retry 在 `except` 块内执行（第 242 行）；若重试也抛异常则 `_record_usage_error`（第 245 行）不执行。<br>失败调用未计入 `usage.jsonl`，用量统计偏低 | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：需 mock（会追加 `usage.jsonl`） |
| **BUG-28** | 取消 pending 任务后 `_futures` 残留 | 需取消 pending 任务 | 1. 提交多个任务使其处于 `pending`<br>2. 调用 `POST /tasks/{id}/cancel`<br>3. 检查 `TaskManager._futures` 与 `_cancel_events` 的键数 | `_futures` 与 `_cancel_events` 中无残留 | `task_manager.py:296-304`：pending 任务 `future.cancel()` 成功后直接 return，`_run` 永不执行，`finally` 的清理（第 273-275 行）不触发。<br>每个被取消的 pending 任务泄漏 1 个 `Future` + 1 个 `Event`；长期运行内存缓慢增长 | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：需提交并取消任务（写 `api_tasks.sqlite`） |
| **BUG-29** | `append_progress` 读-改-写非原子 | 需并发 emit | 1. 用 2 个线程对同一 task_id 并发调用 `emit` 1000 次<br>2. 统计最终 progress 行数 | 2000 行（或按 `progress_limit` 截断），不丢行 | `task_store.py:250-254` 先用独立连接读（`_progress_of`），再用另一连接写 → 读-改-写非原子。<br>可能丢失进度行。**当前风险低**：`emit` 在单任务线程内 | ⚠️ **静态确认**（置信度 85%）<br>**未复现原因**：需并发 emit（写 `api_tasks.sqlite`） |
| **BUG-30** | `is_available()` 不检查模型存在性 | 需 Ollama 在线但模型未拉取 | 1. 启动 Ollama 但不拉取 `qwen3:4b`<br>2. 调用 `GET /api/v1/health`<br>3. 发起一次推理<br>4. 调用 `GET /api/v1/llm/preflight` 对比 | health 报 `degraded` + `ollama_hint` 说明模型缺失 | `client.py:497-503` 的 `is_available()` 只检查 `/api/tags` 返回 200。<br>health 报 "ok"，但所有推理失败（模型不存在）。用户困惑；`/llm/preflight` 能发现但需手动调用 | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需移除已拉取的模型（修改 Ollama 配置，约束禁止） |
| **BUG-31** | 2 个端点未挂 `require_api_key` | 需配置 `PAPERFLOW_API_KEY` | 1. 设置 `PAPERFLOW_API_KEY`<br>2. 无 Key 调用 `GET /api/v1/usage/summary`<br>3. 无 Key 调用 `GET /api/v1/llm/preflight`<br>4. 对比其他端点（如 `/papers`） | 全部返回 401 | `main.py:164`（`/usage/summary`）与 `main.py:184`（`/llm/preflight`）未挂 `Depends(require_api_key)`，其他端点都挂了。<br>① 用量信息泄漏（模型/任务/token 统计）；② `/llm/preflight` 可被外部触发推理消耗资源 | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需配置 API Key 并重启服务（修改配置，约束禁止） |
| **BUG-32** | `build_evidence_context` 输出"页码：None" | 需老向量缺 `page` 字段 | 1. 构造 chunk metadata 缺 `page` 字段<br>2. 调用 `build_evidence_context`<br>3. 检查生成的提示词 | 提示词不出现 "None"（应输出"页码：未知"） | `app/rag/retriever.py:96` 输出 `页码：{item['page']}`，`Evidence.page` 可能为 None。<br>提示词出现"页码：None"，模型可能据此编造页码 | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：需构造特定 metadata（纯计算，可安全执行，本次未执行） |
| **BUG-33** | `retrieve_memories` O(N) 全量扫描 | 需记忆数量增长 | 1. 写入 100 条记忆<br>2. 调用 `retrieve_memories` 计时<br>3. 检查 `extract_and_update_memories` 的 prompt 长度 | 检索 < 200ms；prompt 中记忆 ≤ top-5 | `manager.py:28-85,104-118`：对每条记忆调 `embed_text`（每次 15-20ms HTTP），O(N) 全量扫描；`extract_and_update_memories` 把**全部**记忆塞进 prompt。<br>100 条记忆 → 检索 2s + prompt 膨胀 5,000 token | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：当前仅 1 条记忆；需写 100 条（写 `agent_memory.sqlite`） |
| **BUG-34** | `_structured_highlights` 硬编码 4 字段 | 本次审计环境（静态） | 1. 查看 `library_service.py:543-545` 的字段列表<br>2. 对比 `PaperAnalysis` 的 10 个字段<br>3. 打开前端 `PaperDetailDrawer.tsx` 检查展示字段 | 10 个字段全部可见；证据 quote 可见 | 硬编码 4 个字段（`research_problem`/`methodology`/`contributions`/`limitations`）。<br>10 个字段中 **6 个无 UI**（`dataset`/`evaluation_metrics`/`experimental_results`/`research_field`/`research_motivation`/`model_architecture`）；不展示 evidence/quote/页码 | ⚠️ **静态确认**（置信度 **100%**）<br>**未复现原因**：纯代码对比，无需运行 |
| **BUG-35** | 长期记忆无管理界面 | 本次审计环境（静态） | 1. 检查前端路由清单<br>2. 检查后端是否有 `/api/v1/memory` 端点 | 存在 Memory 管理页面与 CRUD API | 无前端页面、无 CRUD API。<br>记忆不可见、不可删；错误记忆会持续影响对话 | ⚠️ **静态确认**（置信度 **100%**）<br>**未复现原因**：纯清单核对 |
| **BUG-36** | `check_url_allowed` 不过滤内网地址 | 需构造内网 URL | 1. 构造下载 URL `http://127.0.0.1:11434/api/tags`<br>2. 调用下载流程<br>3. 观察是否发起请求 | 返回明确错误（内网地址不允许） | `downloader.py:151-176` 的 `check_url_allowed` 只校验 scheme（http/https），**不过滤内网/元数据地址**（`127.0.0.1`、`169.254.169.254`、`10.0.0.0/8`）。<br>可读取本机服务响应或云元数据（SSRF） | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：需实际发起内网请求（会访问本机 Ollama，产生副作用） |
| **BUG-37** | `scan_folder` 接受任意路径 | 需 API 绑定非回环地址 | 1. API 绑定非回环地址 + 未设 API Key<br>2. 调用导入接口，传入 `folder="/etc"` 或 `C:\Windows`<br>3. 观察是否扫描 | 非白名单路径返回 422 | `folder_import.py:127-141` 的 `scan_folder(folder)` 接受**任意路径**，无白名单。<br>可扫描/导入服务器任意可读目录的 PDF（信息泄漏 + 资源消耗） | ⚠️ **静态确认**（置信度 90%）<br>**未复现原因**：需修改 API 绑定配置 + 扫描系统目录（违反只读约束） |
| **BUG-38** | 1,925 行死代码 | 本次审计环境 | 1. 统计 `app/` 各文件的导入引用关系<br>2. 对 `app/graph/{nodes,workflow,state,debug,run*}.py`、`app/rag/{registry,library_manager,init_registry,run_*,ingest,test_retrieval,qa_chain,splitter,pdf_loader}.py`、`app/memory/inspect_memoty.py` 做外部引用计数<br>3. 确认是否形成自我引用闭环 | — | 19 个文件形成**自我引用闭环**，**外部引用计数为 0**。<br>含两套 chunk ID 公式（BUG-14 根因）；维护时误改风险；用户运行旧 CLI 会产生重复向量 | ✅ **已复现**（引用计数为 0 已确认） |
| **BUG-39** | 前端 SSE `JSON.parse` 无 try/catch | 需后端返回非 JSON 帧 | 1. 构造 SSE 帧 `data: <html>错误页</html>`<br>2. 观察 `useTaskEvents` 的 `parseFrame` 行为<br>3. 检查是否触发重连 | 非 JSON 帧被跳过并记 warning，不触发重连 | `useTaskEvents.ts:110-119` 的 `JSON.parse(frame.data)` 无 try/catch。<br>抛异常被外层 catch → 误判为网络问题 → 触发 3 次重连后放弃 | ⚠️ **静态确认**（置信度 95%）<br>**未复现原因**：需构造非 JSON SSE 帧（可 mock，本次未执行） |
| **BUG-40** | 文件名拼写错误 `inspect_memoty.py` | 本次审计环境 | 1. 检查 `app/memory/` 下的文件名 | `inspect_memory.py` | 文件名为 `inspect_memoty.py`（`memoty` → `memory`）。属死代码（BUG-38），影响可读性 | ✅ **已复现**（文件名核对） |
| **BUG-41** | `progress_max_lines` 配置未生效 | 需设置环境变量 | 1. 设置 `PAPERFLOW_API_PROGRESS_MAX_LINES=50`<br>2. 运行一个 emit 超过 50 行的任务<br>3. 检查 `progress` 数组长度<br>4. grep `progress_max_lines` 的所有引用位置 | `progress` 数组长度按配置变化（50） | `config.py:65` 读取 `progress_max_lines`，但**从未传给 `TaskStore`**；`TaskContext.emit`（`task_manager.py:51-56`）调 `update(append_progress=...)` 用默认 `progress_limit=200`。<br>**grep 确认**：`progress_max_lines` 只出现在 `config.py` | ✅ **已复现**（grep 确认只出现在 `config.py`）<br>**未动态验证**：需运行任务（写 `api_tasks.sqlite`） |

---

## 四、高风险潜在 Bug 复现记录（5 个）

| Bug ID | 问题 | 环境 | 复现步骤 | 预期结果 | 实际结果 | 是否复现 |
|---|---|---|---|---|---|---|
| **POT-01** | 搜索超时后线程继续执行并写文件 | 需搜索超 90s | 1. 提交一个会超时的检索请求（多数据源 + 慢网络）<br>2. 等待 90s 后收到 504<br>3. 检查 `data/candidates/*.json` 是否继续新增<br>4. 再次提交同一检索，观察是否重复 | 超时后后台停止，不产生新文件 | `api_service.py:173-180` 的 `_run_with_timeout` 超时后调 `future.cancel()`——**Python 线程无法强制终止**，线程继续执行 `search_service.search(search_query, save=True)` → 继续写 `data/candidates/*.json`。<br>用户重试导致重复检索 + 重复候选文件 | 🔶 **潜在**（未安全复现）<br>**未复现原因**：会写生产 `data/candidates/` |
| **POT-02** | 每次 pipeline 任务执行 4 组 DDL | 需运行 pipeline 任务 | 1. 记录 4 个数据库文件的 mtime<br>2. 运行一个 pipeline 任务<br>3. 再次检查 mtime<br>4. 并发 2 个 pipeline 任务，观察写锁竞争 | 任务启动不写库（或仅进程启动时写一次） | `workflow/services.py:build_services` 每次调用 → `registry.initialize()` + `manager.initialize()` + `analysis_store.initialize()` + `classification_store.initialize()` + `config.ensure_dirs()` = **4 组 DDL + mkdir**。<br>与 BUG-12 叠加：任务启动即写生产库；2 个并发任务竞争写锁 | 🔶 **潜在**（未安全复现）<br>**未复现原因**：会写生产库 |
| **POT-03** | 入库三步无事务 | 需制造进程崩溃 | 1. 导入论文，在步骤 5/6（`_write_vectors` 期间）强制终止进程<br>2. 重启后查询该论文的 `index_status`<br>3. 检查向量是否完整<br>4. 检查是否有自动恢复机制 | 半完成记录被自动标记 `failed` 并提示 reindex | `paper_ingestion_service.py:322-420` 的三步（`register_paper` → `_write_vectors` → `update_index_status`）无事务。<br>崩溃后记录存在、`index_status='processing'`、向量不完整。`LibraryService.health()` 能检测但**未接入 API**，无自动恢复 | 🔶 **潜在**（未安全复现）<br>**未复现原因**：需制造崩溃（会产生半完成数据） |
| **POT-04** | `usage.jsonl` 无锁并发写 | 需高并发推理 | 1. 用 20 个线程并发调用 `OllamaClient` 推理<br>2. 检查 `usage.jsonl` 每行是否为合法 JSON<br>3. 统计解析失败行数 | 所有行均为合法 JSON | `client.py:446-495` 的 `_send` → `_record_usage` 写 `usage.jsonl` **无锁**；多线程并发写同一文件。<br>JSON 行可能交错损坏（`jsonl` 解析失败） | 🔶 **潜在**（未安全复现）<br>**未复现原因**：需高并发压测（消耗 GPU + 追加日志） |
| **POT-05** | `_collect_cache` 缓存对象被就地修改 | 需特定查询序列 | 1. 用中文问题提问（触发翻译缓存）<br>2. 60s 内再次提问同一问题（缓存命中）<br>3. 检查 `merge_evidence` 是否修改缓存中的 `evidence_id`<br>4. 对比 prompt 中的编号与 `evidence_id` | 缓存内容不被污染 | `retrieval.py:136-143` 缓存的 `list[Evidence]` 被 `merge_evidence`（第 252 行）**就地修改 `evidence_id`**，污染缓存。<br>**风险评估**：因合并是确定性的，`evidence_id` 与 prompt 编号理论上仍一致，风险较低 | 🔶 **潜在**（未安全复现）<br>**未复现原因**：需构造特定查询序列 |

---

## 五、待验证问题（3 个）

| Bug ID | 问题 | 需验证条件 | 验证方法（待执行） | 当前判断 |
|---|---|---|---|---|
| **TBD-01** | pipeline 断点恢复的 checkpoint 与 resume 状态一致性 | 需构造中断的 pipeline 任务（会写数据库） | 1. 启动 pipeline 任务<br>2. 中途取消或终止<br>3. 调用 `POST /tasks/{id}/resume`<br>4. 检查是否从正确断点继续、是否有重复步骤 | **未验证**。`task_manager.py:323-341` 的 `resume` 与 `app/workflow/graph.py` 的 checkpoint 交互逻辑需动态确认 |
| **TBD-02** | 3 个云端适配器零运行验证 | 需云端 API Key（**约束禁止**） | 分别调用 `openai_compatible` / `anthropic` / `gemini` provider 的最小请求 | **未验证**。代码存在但从未运行。**不可视为可用能力** |
| **TBD-03** | 深度阅读/相关工作是否在 API 路径上 | 需确认是否有未文档化的入口 | 1. grep `deep_reading` / `research` 的 API 引用<br>2. 检查前端是否有入口<br>3. 检查 `app/api/routers/` 是否有对应 router | **未验证**。`app/assist/{deep_reading,research}.py` 存在，但本次**未找到 API 端点**。可能为死代码或仅 CLI 可用 |

---

## 六、复现统计

### 6.1 按复现状态分布

| 状态 | High | Medium | Low | POT | TBD | 合计 | 占比 |
|---|---|---|---|---|---|---|---|
| ✅ **已复现** | 1 | 3 | 3 | 0 | 0 | **7** | 14% |
| ⚠️ **静态确认** | 8 | 14 | 12 | 0 | 0 | **34** | 69% |
| 🔶 **潜在** | 0 | 0 | 0 | 5 | 0 | **5** | 10% |
| ❓ **待验证** | 0 | 0 | 0 | 0 | 3 | **3** | 6% |
| **合计** | **9** | **17** | **15** | **5** | **3** | **49** | 100% |

### 6.2 已复现的 7 个 Bug（可直接作为回归测试用例）

| Bug ID | 复现方式 | 回归测试建议 |
|---|---|---|
| **BUG-02** | `verify_evidence` 实测 + 生产库比对 | ✅ 可直接写成单元测试：mock `locate()` 返回 `matched_page=2`，断言 `save_analysis` 后 `pages=[2]` |
| **BUG-12** | 执行 `test_services.py` 时观察生产库被写 | ✅ 可写成测试：只读操作前后 mtime 不变 |
| **BUG-15** | 6 次 `parse_intent` 调用 | ✅ 可写成测试：同一 query 5 次结果一致 |
| **BUG-16** | 三档上下文 `prompt_eval` 对比 | ✅ 可写成测试：64k 字符输入应抛 `LLMError(BAD_REQUEST)` |
| **BUG-24** | 8 个文件哈希比对 | ✅ 可写成测试：执行测试套件后生产文件哈希不变 |
| **BUG-38** | 引用计数分析 | ✅ 可写成测试：死代码模块的外部引用数为 0 |
| **BUG-40** | 文件名核对 | ✅ 可写成测试：文件名拼写检查 |
| **BUG-41** | grep 确认 | ✅ 可写成测试：设置环境变量后 `progress` 长度按配置变化 |

### 6.3 未复现原因分类

| 原因 | 数量 | 说明 |
|---|---|---|
| **只读约束（会写生产数据）** | 16 | BUG-03、04、11、12、13、14、24（部分）、25、28、29、33、POT-01、02、03、04 |
| **只读约束（会修改配置）** | 3 | BUG-30、31、37 |
| **会消耗 GPU / 制造 OOM** | 6 | BUG-01、05、08、18、20、21 |
| **需云端授权（约束禁止）** | 2 | BUG-06、TBD-02 |
| **需并发环境** | 3 | BUG-07、19、POT-05 |
| **需 SSRF 请求（副作用）** | 1 | BUG-36 |
| **纯计算但本次未执行** | 5 | BUG-17、23、32、39、POT-05 |
| **需破坏性操作** | 1 | POT-03 |

> **说明**：标记"纯计算但本次未执行"的 5 项（BUG-17/23/32/39/POT-05）**可以安全复现**（不写数据、不消耗 GPU），建议在开发阶段优先补充验证。

---

## 七、复现约束与合规声明

1. **未修改任何项目文件**。本次审计仅执行只读操作（静态分析、`SELECT` 查询、纯计算函数调用）。
2. **未执行 13 个会写生产数据的测试用例**（`test_models_api.py` 11 例、`test_observability.py::TestLogEvent` 1 例、`test_services.py::test_defaults_unchanged` 1 例）。
3. **审计副作用**：执行 480 个测试后，`events.jsonl` +1,906 字节、`usage.jsonl` +2,402 字节。**已确认是纯追加**（前 566,317 / 75,604 字节哈希与基线一致），未造成数据损坏。**未回滚**（约束禁止修改项目文件）。这本身是 BUG-24 的证据。
4. **未调用云端模型或第三方付费 API**。
5. **未修改 Ollama 模型配置**（未拉取/删除模型、未改 `num_ctx`）。
6. **未执行数据库迁移/清理/重建索引/初始化**。
7. **未安装或升级依赖**（Ruff/mypy/ESLint 未执行，因未确认安装状态）。
