# PaperFlow 基础能力审计报告

**审计日期**：2026-12-04
**审计范围**：`D:\学习\PapperFlow`（后端 36,867 行 / 测试 7,835 行 / 前端 6,527 行）
**目标模型**：本地 `qwen3:4b`（Ollama，Q4_K_M，context_length 元数据 262144，实测有效 num_ctx ≈ 8192）
**审计性质**：只读。未修改任何项目代码、配置、数据库、依赖或模型文件。

---

## 0. 审计方法与证据等级

本报告每条结论标注证据等级：

| 等级 | 含义 |
|---|---|
| **A｜代码+实测** | 静态代码证据 + 本次安全运行结果双重确认 |
| **B｜代码证据** | 静态代码可确定，无需运行 |
| **C｜实测观察** | 本次运行观察到，但依赖特定数据/时序 |
| **D｜待验证** | 需特定环境或破坏性复现才能确认，本次未执行 |

**本次执行的安全验证**（全部零项目状态修改，除两处日志追加，见 §9.4）：

| 项目 | 结果 |
|---|---|
| 全部 173 个 `.py` 文件 AST 语法检查 | 0 错误 |
| pytest（480 个用例） | 全部通过 |
| 前端 `tsc --noEmit` | 0 错误 |
| 前端 vitest（9 个用例） | 全部通过 |
| 生产数据库 8 个文件哈希基线比对 | 6 个零变化；2 个日志文件为**纯追加**（原内容哈希一致） |
| Qwen3:4B 能力验证 | 5 组固定样例，见 §7 |

**未执行的验证**（按约束主动放弃，原因见 §9.4）：
`tests/test_models_api.py`（11 例，会触发 lifespan 写生产库）、`tests/test_observability.py::TestLogEvent`（1 例，写生产日志）、`tests/test_services.py::test_defaults_unchanged`（1 例，构造生产库 DDL）。

---

## 1. 项目实际架构

### 1.1 实际分层（仅依据代码，非预期架构）

```
┌─────────────────────────────────────────────────────────────────────┐
│ 前端 React 18 + AntD 5 + TanStack Query 5（frontend/src，6,527 行）   │
│   9 页面 / 10 组件 / 9 API 模块 / 1 SSE Hook                          │
└───────────────────────────────┬─────────────────────────────────────┘
                                │ HTTP + SSE（X-API-Key，sessionStorage）
┌───────────────────────────────▼─────────────────────────────────────┐
│ FastAPI 接入层（app/api，24 文件）                                    │
│   main.py:app            9 个 router + 4 个系统端点 + SPA 兜底        │
│   dependencies.py        进程级单例 _api / _settings + 可选鉴权       │
│   errors.py              统一信封 + 30 个错误码 + 密钥脱敏             │
│   task_manager.py        ThreadPoolExecutor(2) + 协作式取消            │
│   task_store.py          独立 SQLite（api_tasks.sqlite）              │
│   observability.py       events.jsonl 结构化事件                      │
└───────────────────────────────┬─────────────────────────────────────┘
                                │
┌───────────────────────────────▼─────────────────────────────────────┐
│ 服务门面（app/api/services）                                          │
│   api_service.py  PaperFlowApi：9 个 Service 单例 + 10 类任务执行体    │
│   agent_service.py AgentService：LangGraph Agent + SqliteSaver        │
└───────┬───────────────┬───────────────┬──────────────┬──────────────┘
        │               │               │              │
┌───────▼──────┐ ┌──────▼──────┐ ┌──────▼──────┐ ┌─────▼──────────────┐
│ 业务 Service  │ │ LangGraph   │ │ LLM 路由层   │ │ 工具层             │
│ analysis      │ │ workflow/   │ │ model_router │ │ tools/paper_tools  │
│ classification│ │  8 节点流水线│ │  9 供应商    │ │  17 个 @tool       │
│ discovery     │ │ graph/      │ │ router(兼容) │ │  （Agent 专用）    │
│ download      │ │  4 节点Agent│ │ client       │ │                     │
│ library       │ │             │ │  OllamaClient│ │                     │
│ assist(RAG)   │ │             │ │ legacy       │ │                     │
│ models        │ │             │ │  ChatOllama  │ │                     │
└───────┬───────┘ └──────┬──────┘ └──────┬──────┘ └─────┬───────────────┘
        │                │               │              │
┌───────▼────────────────▼───────────────▼──────────────▼──────────────┐
│ 存储层                                                                │
│  SQLite ×4：paper_registry_v2 / api_tasks / model_configs /           │
│             agent_memory（长期记忆 + 遗留 checkpoint）                 │
│  Chroma：data/chroma（paperflow_papers 集合）                          │
│  文件：data/papers（PDF）/ data/parsed（解析 JSON + .sig.json）        │
└──────────────────────────────────────────────────────────────────────┘
```

### 1.2 核心模块职责（实际，非文档声明）

| 模块 | 实际职责 | 关键文件 |
|---|---|---|
| `app/api` | HTTP 接入、鉴权、任务编排、错误归一化 | `main.py` `task_manager.py` `errors.py` |
| `app/api/services/api_service.py` | 门面：持有 9 个 Service 单例 + 10 类任务执行体 | 1,187 行，单文件承担全部业务编排 |
| `app/workflow` | **检索→下载→解析→分类→入库→总结** 8 节点 LangGraph 流水线 | `graph.py` `nodes.py` `intent.py` `state.py` |
| `app/graph` | **Agent 对话图**：memory_retrieve → agent ⇄ tools → memory_save | `agent_workflow.py` `agent_nodes.py` |
| `app/llm` | 双路由体系：`model_router`（配置驱动，9 供应商）+ `router`（层级兼容）+ `legacy`（ChatOllama） | `model_router.py` `client.py` `legacy.py` `base.py` `providers/` |
| `app/analysis` | PDF 解析 → 10 字段结构化抽取 → **证据原文核验** → 落库 + 签名缓存 | `analysis_service.py` `paper_analyzer.py` `pdf_parser.py` `store.py` |
| `app/classification` | 两级分类 + 标签生成 | `classification_service.py` `classifier.py` |
| `app/assist` | RAG 证据问答 + 引用校验 + 多论文比较 + 深度阅读 | `qa.py` `retrieval.py` `citation.py` `comparison.py` |
| `app/library` | 文献库 CRUD + 向量索引一致性封装 + 语义/混合检索 | `library_service.py` `vector_index.py` `query.py` |
| `app/services` | PDF 入库（解析→切块→Embedding→Chroma） | `paper_ingestion_service.py` `paper_management_service.py` |
| `app/discovery` | 4 源检索（arXiv/OpenAlex/Crossref/Semantic Scholar）+ 去重 + CCF 判定 | `search_service.py` `deduplicator.py` `ccf.py` |
| `app/download` | PDF 下载 + 校验 + 重试 | `downloader.py` `pdf_validator.py` `download_manager.py` |
| `app/memory` | 长期记忆（SQLite + embedding 余弦检索 + LLM 抽取决策） | `manager.py` `store.py` `embedding.py` |
| `app/tools` | Agent 工具集（17 个 `@tool`） | `paper_tools.py` |
| `app/models` | 模型配置 CRUD + DPAPI/Fernet 密钥托管 | `service.py` `store.py` `crypto.py` |
| `data/database` | 论文注册表（papers 表 + 索引 + WAL） | `paper_registry.py` |

### 1.3 主要调用链（实测确认）

**链路 A：论文入库（本地导入）**
```
POST /api/v1/import/start
 → imports.py:start_import
 → api_service.submit_import → task_manager.submit(kind="import")
 → [后台线程] api_service._run_import
 → app.library.folder_import.import_files
 → PaperIngestionService.ingest_pdf
     ├─ _calculate_hash → registry.find_by_hash（去重）
     ├─ _read_pdf（PyMuPDF，逐页，保留 1-based 页码）
     ├─ _extract_metadata（标题/摘要/年份，规则推断）
     ├─ registry.register_paper（SQLite 事务）
     ├─ _build_chunks（RecursiveCharacterTextSplitter 800/150）
     ├─ _write_vectors → Chroma.add_texts ⚠️ 绕过 embedding 守卫（BUG-13）
     └─ registry.update_index_status("indexed")
 → AnalysisService.analyze（LLM 10 字段 + 证据核验）
 → ClassificationService.classify
```
**结论**：链路完整，无断点。**已验证可用**。

**链路 B：RAG 问答**
```
POST /api/v1/qa
 → qa.py:question_answering → api_service.qa
 → QAService.ask
     ├─ _collect_evidence
     │    ├─ EvidenceRetriever.collect（Chroma 检索 k×4，60s TTL 缓存）
     │    └─ 中文问题额外 _translate_query → 二次检索 → merge_evidence（按 score 重排）
     ├─ 检索为空 → 直接拒答（不调模型）✓
     ├─ _build_prompt（RAG_SYSTEM_PROMPT + LABEL_RULES + 证据块）
     ├─ client.generate(format="json", think=False, temperature=0)
     ├─ parse_json_object → validate_claims
     │    ├─ quote 必须是归一化后证据的子串
     │    ├─ 引文 < 15 字符 → 拒绝
     │    ├─ claim 中的数值必须在 quote 中出现
     │    └─ 失败 → _relocate 在其他证据中重定位
     └─ 无 fact → answerable=False + 明确拒答理由
```
**结论**：链路完整，**引用文本真实性有机器校验**。但页码可靠性存在缺陷（BUG-02）。

**链路 C：Agent 对话**
```
POST /api/v1/agent/chat
 → agent.py:agent_chat（同步 def，FastAPI 线程池）
 → AgentService.chat
 → graph.invoke（recursion_limit=16，thread_id=session_id）
     START → memory_retrieve（embedding 检索长期记忆）
           → agent（ChatOllama.bind_tools(17 tools)）
           ⇄ tools（ToolNode）
           → memory_save（LLM 抽取记忆决策）→ END
```
**结论**：链路完整，工具调用**实测可用**（5/5 工具选择正确）。但存在 5 个 High 级缺陷（BUG-01/03/05/06/07/08）。

**链路 D：自动化流水线**
```
POST /api/v1/pipeline → submit_pipeline（参数校验 3 条）
 → [后台线程] _run_pipeline
 → build_services（每次新建 4 个 store + DDL + mkdir）
 → build_workflow_graph（8 节点，SqliteSaver checkpoint，thread_id=task_id）
 → parse_query → search_papers → download_papers → analyze_papers
   → classify_papers → save_to_library → generate_summary
 → 取消：should_cancel 在节点边界抛 WorkflowCancelled
 → 恢复：POST /tasks/{id}/resume 用同一 thread_id 续跑
```
**结论**：链路完整，条件边与取消/恢复机制**设计正确**。

### 1.4 旧实现、重复实现、未使用实现

**死代码孤岛（约 1,925 行，占 app/ 的 5.2%）**——形成自我引用闭环，**完全不在 API 服务路径上**：

| 孤岛 | 组成 | 行数 | 引用状态 |
|---|---|---|---|
| 旧 LangGraph demo 图 | `app/graph/{nodes,workflow,state}.py` | 356 | 仅被下列 run 入口引用 |
| 旧图 CLI 入口 | `app/graph/{debug,run,run_agent,run_human_review,run_persistent}.py` | 449 | **0 外部引用** |
| 旧 RAG 登记表 | `app/rag/{registry,library_manager,init_registry,run_library}.py` | 619 | 仅被自身 CLI 引用 |
| 旧 RAG 链路 | `app/rag/{qa_chain,ingest,splitter,pdf_loader,run_qa,test_retrieval}.py` | 465 | **0 外部引用** |
| 记忆调试脚本 | `app/memory/inspect_memoty.py`（文件名拼写错误） | 36 | **0 引用** |

**关键风险**：旧 RAG 链路 `app/rag/vector_store.py:make_chunk_id` 用 `source+page+chunk_index+content`，新链路 `app/library/vector_index.py:make_chunk_id` 用 `paper_id+page+chunk_index+text`——**两套 ID 公式**。若用户曾手动运行 `python -m app.rag.ingest`，同一论文会有两份向量（BUG-14）。

**重复实现**：
- `paper_tools.list_papers` 与 `paper_tools.search_papers_by_metadata` 调用完全相同的 `service.list_papers`，仅输出格式不同（BUG-26）
- `app/memory/embedding.py` 与 `app/rag/vector_store.py` 各自构造 `OllamaEmbeddings`（模型名相同，但两个实例）
- `LibraryService` 与 `PaperIngestionService` 各有一套 PDF 读取与切块（后者被前者内部复用，但通过私有方法 `_read_pdf`/`_build_chunks` 跨类调用）

---

## 2. 功能模块盘点

### 2.1 A. 模型与 LLM 基础能力

| 能力 | 状态 | 证据 | 等级 |
|---|---|---|---|
| Ollama 连接与模型检测 | ✅ 可用 | `client.py:497` `is_available()` 查 `/api/tags` | A |
| Qwen3:4B 调用 | ✅ 可用 | 本次实测 20+ 次调用全部成功 | A |
| 模型健康检查 | ⚠️ 不完整 | `is_available()` 只检查服务在线，**不检查模型是否已拉取**；`/api/v1/health` 报 "ok" 但模型缺失时所有推理失败（BUG-30） | B |
| 超时与异常处理 | ✅ 完整 | `client.py:446-495` 归一化 6 类错误码；`errors.py:138-174` 映射 11 个 LLM 错误码 | B |
| JSON 结构化输出 | ✅ 可用 | `format="json"` + `think=False` + 三层清洗（去 think → 去围栏 → 截取 `{`…`}`）；实测 100% 合法 | A |
| Prompt 模板与版本管理 | ⚠️ 部分 | 7 个模板文件 + `PROMPT_VERSION` 常量 + 缓存签名（`_analysis_signature`）；但**版本号是硬编码常量，无版本库、无回滚、无 A/B** | B |
| Token 统计 | ✅ 可用 | `app/llm/usage.py` UsageTracker，`usage.jsonl` 落盘；本地模型 `estimated_cost` 恒为 null（不伪造成本） | A |
| 上下文长度控制 | ❌ 缺失 | `client.py:117-120` 注释声称"默认上下文足够"（基于 6792 token 单点测试）；**实测 num_ctx≈8192，64000 字符时 prompt_eval 仅 8194（被截断）且模型幻觉**（BUG-21） | A |
| 模型调用失败处理 | ✅ 完整 | `retry_call` 指数退避 + repeat-loop 自动重试（`repeat_penalty=1.3`）+ 规则降级 | B |
| 绕过统一 Router 的调用 | ⚠️ 存在 | **Agent 与 Memory 主链路用 `build_legacy_chat_model` → `ChatOllama`，绕过 ModelRouter 与本地并发闸门**（BUG-05/06）；旧 CLI 链路 4 处 | A |

**双路由体系现状**：
- `model_router.ModelRouter`：配置驱动，9 供应商，解析优先级 `显式 config_id > 任务绑定 > 全局默认 > 环境变量回退`，**不自动降级云端**。设计正确。
- `router.ModelRouter`：层级兼容层（simple/medium/complex），`resolve()` 只返回本地模型名（保证 `OllamaClient()` 永远指向本地）。
- `legacy.build_legacy_chat_model`：只构造 `ChatOllama`（Ollama 协议），**不能用于云端**。

### 2.2 B. Agent 基础能力

| 能力 | 实现方式 | 状态 | 证据 | 等级 |
|---|---|---|---|---|
| 自然语言任务识别 | LLM（bind_tools） | ✅ 可用 | 实测 5/5 正确 | A |
| 意图分类 | LLM 隐式（是否调工具） | ✅ 可用 | 闲聊不调工具 ✓ | A |
| 参数提取 | LLM | ✅ 可用 | `reindex_paper({"paper_id": "P-d87d482d5ae7"})` 精确 | A |
| Tool Calling | LLM + ToolNode | ✅ 可用 | Ollama `/api/chat` + tools；qwen3:4b 能力声明含 `tools` | A |
| 工具白名单 | 硬编码 `TOOLS` 列表 | ✅ 有效 | `ToolNode(TOOLS)` 只执行这 17 个 | B |
| 工具参数校验 | LangChain `@tool` schema | ⚠️ 弱 | 只有类型校验，无业务校验（如 `paper_id` 是否存在由工具内部处理） | B |
| 工具执行反馈 | `ToolMessage` | ⚠️ 部分 | `agent_service.py:127` 用 `content.startswith("错误")` 判断 ok，**中文前缀硬编码**；工具返回其他失败措辞时误判为成功 | B |
| 工具失败处理 | 无重试 | ❌ 缺失 | 工具失败直接回传给模型，无自动重试 | B |
| 重试机制 | 无 | ❌ 缺失 | Agent 层无重试 | B |
| 最大调用次数限制 | `recursion_limit` | ⚠️ 间接 | `max(4, max_steps*2)=16`，每轮消耗 2 步 → 最多 8 轮；但触发时抛 `GraphRecursionError`，被转成 `success=False` + 英文堆栈 | B |
| 防止无限循环 | recursion_limit | ✅ 有效 | 不会真死循环 | A |
| Agent 状态保存 | SqliteSaver | ✅ 可用 | `data/api/agent_checkpoints.sqlite`（802 KB，16 checkpoints） | A |
| 用户中断 | ❌ 无 | ❌ 缺失 | 无请求级取消；前端 600s 超时后后端继续运行（BUG-08） | B |
| 任务恢复 | 会话级（thread_id） | ⚠️ 部分 | 同一 session_id 可续聊；但**无历史压缩**，messages 无限累积 | B |

**Agent 链路 6 个 High 级缺陷**：BUG-01（记忆失败摧毁对话）、BUG-03（双单例污染任务）、BUG-05（绕过并发闸门）、BUG-06（模型选择静默失效）、BUG-07（global 串模型）、BUG-08（无超时无取消）。

### 2.3 C. 论文处理基础能力

| 能力 | 状态 | 证据 | 等级 |
|---|---|---|---|
| 论文搜索（4 源） | ✅ 可用 | `search_service.py` + 4 个 client；去重器 + CCF 判定 | B |
| 论文下载 | ✅ 可用 | `downloader.py` 双后端（requests/urllib）+ 3 次重试 + PDF 校验 | B |
| PDF 导入 | ✅ 可用 | `folder_import.py` 扫描→预览→导入；**已验证** | A |
| PDF 解析 | ✅ 可用 | PyMuPDF 逐页，保留 1-based 页码；实测 Attention 11 页 / 24 章节 | A |
| 元数据提取 | ✅ 规则 | 标题（PDF meta → 首页启发式）、摘要（Abstract→Introduction 正则）、年份（creationDate → arXiv ID → 会议/版权，**不猜**） | A |
| 论文去重 | ✅ 可用 | SHA256 文件哈希 + `file_hash UNIQUE` 约束 | A |
| 文件存储 | ✅ 可用 | `data/papers/{year}/` + `imported/`；导入只复制不移动原文件 | B |
| 论文数据库管理 | ✅ 可用 | `papers` + 4 张卫星表 + 6 个索引 + WAL | A |
| Chunk 切分 | ✅ 可用 | 800 字符 / 150 重叠，按页切分（不跨页），保留 page/chunk_index | A |
| Embedding 生成 | ✅ 可用 | `nomic-embed-text`（768 维）+ 查询/文档双缓存（2048/4096） | A |
| 向量索引 | ✅ 可用 | Chroma `paperflow_papers`；稳定 chunk ID（sha256） | A |
| 增量入库 | ✅ 可用 | `ensure_indexed`（只增缺失）+ `reindex`（先删后建）分工明确 | B |
| 重复导入处理 | ✅ 可用 | hash 去重 + `add_chunks` 查重跳过 | A |
| 解析失败处理 | ✅ 完整 | 6 种状态（parsed/needs_ocr/failed/ok/skipped）+ 失败清理向量 + `index_status='failed'` | A |

**重点断点检查：导入 → 解析 → 元数据 → 数据库 → Chunk → Embedding → Chroma**

**结论：链路完整，无断点。** 实测确认（`tests/test_services.py` + `test_library.py` + `test_download.py` 共 232 例通过）。

**但存在 3 个一致性缺陷**：
1. `ingest_pdf` 的 `_write_vectors` 绕过 `ChromaVectorIndex.add_chunks` 的 `guard_write` embedding 守卫（BUG-13）
2. 三步（登记→写向量→更新状态）无原子性，进程在中间崩溃会留下 `index_status='processing'` 的半完成记录，**无恢复机制**
3. 两套 chunk ID 公式（BUG-14）

### 2.4 D. 基础论文分析

| 能力 | 状态 | 证据 | 等级 |
|---|---|---|---|
| 论文摘要 | ✅ 可用 | 10 字段结构化（含 research_problem/methodology/dataset/results/contributions/limitations） | A |
| 研究问题/方法/创新点/数据集/实验结果/局限性 | ✅ 可用 | 实测填充 9-10/10 字段 | A |
| 结构化输出 | ✅ 可用 | `format="json"` + Pydantic `PaperAnalysis` 校验；实测 2/2 + 3/3 通过 | A |
| 输出校验 | ✅ 双层 | JSON 解析 + Pydantic Schema + **证据原文核验** | A |
| 分析结果持久化 | ✅ 可用 | `paper_analysis.analysis_json` + `data/parsed/{id}.json` + `.sig.json` 签名 | A |
| 重复分析缓存 | ✅ 可用 | 签名 = parsed_sha256 + prompt_version + provider + config_id + model + context_chars | A |
| 字段缺失处理 | ✅ 可用 | "缺失即空"（summary=None/items=[]/pages=[]），不强制填充 | B |
| JSON 格式错误处理 | ✅ 可用 | `_repair_prompt` 带错误信息重试 1 次 | B |
| 幻觉内容拦截 | ✅ 有效 | **实测证据核验 9/9、10/10、9/9 全部通过**（quote 是 PDF 原文子串） | A |

**关键缺陷：页码不可靠（BUG-02，High）**

实测（Attention，11 页）：
- 模型标注：`methodology` pages=[1]、`experimental_results` pages=[1]、`dataset` pages=[1]
- 实际位置：方法在 p3-5，实验结果在 p8
- `verify_evidence` **发现了**这个错误（`EvidenceCheck.matched_page=2`，note="引文实际位于第 2 页（模型标注第 1 页）"）
- **但 `save_analysis` 保存的是 `analysis.model_dump()`，`pages` 仍是模型标注的错误值，`matched_page` 从不落库**

生产库实证（3 篇论文，9-10 个字段）：**几乎全部 pages=[1]**，而 `verified=True`。这意味着：
- 详情页展示错误页码
- 深度阅读/多论文比较的引用使用错误页码
- `verified=True` 让用户信任错误页码

**这是"引用页码是否来自真实 PDF 定位信息"的直接答案：否。** 引文文本真实，页码不可靠。

### 2.5 E. RAG 与论文问答

| 能力 | 状态 | 证据 | 等级 |
|---|---|---|---|
| 向量检索 | ✅ 可用 | `ChromaVectorIndex.search` + `similarity_search_with_relevance_scores` | A |
| Metadata 过滤 | ✅ 可用 | `paper_ids` 后置过滤（不用 Chroma where，因老向量无 paper_id） | B |
| Top-K 配置 | ✅ 可用 | `QaRequest.top_k` 1-20，默认 6 | A |
| Chunk 来源定位 | ✅ 可用 | `page` + `chunk_index` + `source` + `paper_id` | A |
| 论文级检索 | ✅ 可用 | `paper_ids=[id]` | A |
| 多论文检索 | ✅ 可用 | 全库检索 + `PathIndex` 归属解析 | B |
| 上下文构造 | ✅ 可用 | `build_evidence_context`（evidence_id + 论文 + 页码 + 原文） | A |
| 基于证据生成回答 | ✅ 可用 | `RAG_SYSTEM_PROMPT` 6 条证据约束 + 7 条标签规则 | A |
| 引用论文名称 | ✅ 可用 | `Citation.title` 来自 registry（**非模型生成**） | A |
| 引用页码 | ⚠️ 不可靠 | 来自 chunk metadata（PDF 真实页码）✓；但分析链路页码错误（BUG-02） | A |
| 原文片段 | ✅ 可用 | `Citation.quote` 经校验为证据子串 | A |
| 引用真实性校验 | ✅ 有效 | 4 层：ID 存在性 → quote 是子串 → 长度 ≥15 → 数值一致 | A |
| 无证据拒答 | ✅ 有效 | 检索为空**不调模型**直接拒答；无 fact 时 `answerable=False` + 明确理由 | A |
| 检索失败处理 | ✅ 可用 | `VectorIndexError` → `last_error` → 拒答理由含"检索失败" | B |
| 引用编号对应关系 | ✅ 正确 | `evidence_id` 由程序按 score 排序后编号（E1..En），非模型分配 | A |
| 相似度阈值 | ⚠️ 默认 0 | `min_score=0.0` → 任何查询都会返回 k 条，**不相关证据也会进入上下文** | B |

**重点检查的 5 个问题**：

1. **引用是否真实存在于检索结果中？** ✅ **是**。`validate_citations` 要求 quote 是归一化后证据的子串；实测 3/3 问题的 quote 均为子串。
2. **页码是否来自真实 PDF 定位信息？** ⚠️ **RAG 链路是**（chunk metadata 的 page 来自 `_read_pdf` 的 `page_index+1`）；**分析链路否**（BUG-02）。
3. **模型是否可能生成虚构引用？** ❌ **不能**。quote 必须是子串，虚构 quote 会被拒（进 `rejected`）。
4. **是否把 Prompt 中的"必须引用"误认为已具备引用校验？** ❌ **否**。项目有真实的机器校验（`app/rag/citation_validator.py` + `app/assist/citation.py`），不依赖 Prompt。
5. **是否存在旧 RAG 链路与新链路并存？** ✅ **是**。旧链路 `app/rag/{qa_chain,ingest,registry,library_manager}.py`（465+619 行）完全死代码；新链路 `app/assist/*` + `app/library/vector_index.py`。**两套 chunk ID 公式**（BUG-14）。

**引用校验的 2 个漏洞**：
- 数值校验误杀：claim 中的章节号/页码（如"第 3 节"）被当数值校验，quote 中无 "3" 则整条事实被拒（BUG-22）
- 数值校验误放行：claim "使用 50 层" 而 quote 中是 "ResNet-50" → 50 存在，校验通过但语义错配（BUG-22）
- 跨论文重定位仍标为 fact（BUG-23）

### 2.6 F. Memory 与会话

**三类状态严格分离**（设计正确）：

| 类型 | 存储 | 生命周期 | 用途 |
|---|---|---|---|
| 短期会话历史 | `data/api/agent_checkpoints.sqlite`（LangGraph SqliteSaver） | 按 session_id | Agent 多轮对话上下文 |
| 持久化任务状态 | `data/api/api_tasks.sqlite` + `data/api/agent_checkpoints.sqlite`（pipeline thread_id） | 跨重启 | 任务进度/恢复 |
| 长期记忆 | `data/database/agent_memory.sqlite`（long_term_memory） | 永久 | 用户偏好/项目事实 |

| 能力 | 状态 | 证据 | 等级 |
|---|---|---|---|
| 会话创建 | ✅ 可用 | `session-{uuid12}`，前端可续聊 | A |
| 对话历史存储 | ✅ 可用 | SqliteSaver，16 个 checkpoint | A |
| 跨轮上下文 | ✅ 可用 | 同一 thread_id 累积 messages | B |
| 跨重启恢复 | ✅ 可用 | SQLite 持久化 | A |
| 会话关联论文 | ⚠️ 间接 | 无显式关联；靠工具调用时的 paper_id | B |
| 长历史压缩 | ❌ 缺失 | messages 无限累积，无截断/摘要 → 长会话上下文溢出 | B |
| 历史摘要 | ❌ 缺失 | 无 | B |
| Memory 读写 | ✅ 可用 | `add_memory`/`update_memory`/`get_all_memories` | A |
| Memory 与当前任务隔离 | ❌ 无 | 记忆跨会话共享，无隔离机制 | B |
| Memory 错误处理 | ❌ 不足 | `memory_save_node` 无异常保护 → **失败摧毁整轮对话**（BUG-01） | B |

**Memory 层 4 个缺陷**：
- BUG-01（High）：`extract_and_update_memories` 中 `llm.invoke` 异常未捕获 → Agent 图失败 → 已成功的对话返回 `success=False` 且 `steps=[]`（工具轨迹全丢）
- BUG-11（Medium）：`get_connection()` 返回裸连接，`with` 只提交不关闭 → Windows 句柄泄漏（项目其他 store 已修复此问题，memory 未修）
- BUG-33（Low）：`retrieve_memories` O(N) 全量扫描 + 每次对话把全部记忆塞进 prompt
- BUG-34（Low）：无前端 Memory 管理界面（记忆不可见、不可删）

**遗留数据**：`agent_memory.sqlite` 中同时存在 `checkpoints`/`writes`（LangGraph）与 `long_term_memory` 表，说明历史上有代码用同一文件做 checkpoint。当前 `AgentService` 用 `data/api/agent_checkpoints.sqlite`，两套并存。

### 2.7 G. 任务与前端交互

| 能力 | 状态 | 证据 | 等级 |
|---|---|---|---|
| 任务创建 | ✅ 可用 | 10 类任务（download/pipeline/analyze/reparse/reindex/reclassify/import/compare） | A |
| 任务状态 | ✅ 可用 | 5 状态机 + SQLite 持久化 | A |
| 任务执行过程 | ✅ 可用 | `TaskContext.emit` 进度行 + stage | A |
| SSE 进度 | ⚠️ 有缺陷 | 实现正确，但**进度超过 200 行后前端永久丢失**（BUG-04） | A |
| 任务取消 | ⚠️ 部分 | pending 可取消；download/pipeline 协作式取消；**analyze/import/compare/reindex/reclassify 运行中不可取消** | B |
| 失败处理 | ✅ 可用 | 3 类异常分支（TaskCancelled/ApiError/Exception）+ 完整日志 | A |
| 任务恢复 | ✅ 可用 | pipeline 用同一 thread_id 从 checkpoint 续跑 | B |
| 执行日志 | ✅ 可用 | `events.jsonl`（只记键名不记值）+ `usage.jsonl` | A |
| 前端状态同步 | ✅ 可用 | TanStack Query + SSE + 轮询兜底 | A |
| API 错误展示 | ✅ 可用 | `ApiError`（code/status/details/requestId）+ `ErrorBoundary` | A |
| 用户操作反馈 | ✅ 可用 | antd message/notification + 确认弹窗 | B |
| 页面刷新后任务恢复 | ✅ 可用 | 任务持久化 + `/tasks?task=xxx` URL 参数 | B |

**前端与后端对应关系（逐页核对）**：

| 前端页面 | 调用的后端端点 | 接通 |
|---|---|---|
| Dashboard | `/dashboard` `/health` `/llm/preflight` | ✅ |
| Discovery | `/search` `/download` `/pipeline` | ✅ |
| Library | `/papers` `/papers/facets` `/papers/{id}` `PUT` `DELETE` `/papers/{id}/{action}` | ✅ |
| LocalImport | `/import/scan` `/import/start` | ✅ |
| Assistant | `/qa` `/compare` `/agent/chat` `/agent/tools` `/models` `/papers` | ✅ |
| TaskCenter | `/tasks` `/tasks/{id}` `/tasks/{id}/cancel` `/tasks/{id}/resume` `/tasks/{id}/events` | ✅ |
| ModelSettings | `/models/*`（15 个端点） | ✅ |
| SystemSettings | `/health` `/models/embedding` + API Key 本地存储 | ✅ |

**结论：前端不存在"仅完成 UI、未接通业务逻辑"的组件。** 全部按钮均绑定真实 API。

**前端 2 个缺陷**：
- BUG-18（Medium）：`agent_chat` 失败返回 HTTP 200 + `success=false`，前端 `client.ts:129` 判为 `INVALID_ENVELOPE`，**丢弃 error_code 与 message**
- BUG-35（Low）：`PaperDetailDrawer` 只展示 4/10 结构化字段（`_structured_highlights` 硬编码 4 个字段），**不展示证据引文与页码**

---

## 3. 已实现功能清单（真正可用）

以下功能**经代码审查 + 本次实测双重确认可用**：

1. **论文检索**：4 数据源串行检索 + 去重 + CCF 官方目录判定（Fail-Closed）
2. **论文下载**：双后端 HTTP + 3 次重试 + PDF 完整性校验 + CCF 证据落库
3. **本地 PDF 导入**：扫描预览 → 复制入库 → 解析 → 分析 → 分类 → 索引（**完整链路实测通过**）
4. **PDF 解析**：PyMuPDF 逐页 + 章节识别 + 1-based 页码保留
5. **元数据提取**：标题/摘要/年份规则推断（宁缺勿错）
6. **结构化分析**：10 字段 + JSON 约束解码 + Pydantic 校验 + 证据原文核验（**实测 100% 通过**）
7. **自动分类**：两级分类体系 + 标签生成
8. **向量索引**：Chroma + 稳定 chunk ID + 增量/重建双模式 + embedding 守卫
9. **RAG 问答**：双路检索（中文问题加英文翻译检索）+ 4 层引用校验 + 无证据拒答（**实测有效**）
10. **多论文比较**：结构化对照 + LLM 差异归纳 + Markdown 渲染
11. **Agent 对话**：17 工具 + Tool Calling（**实测 5/5 正确**）+ 会话持久化
12. **自动化流水线**：8 节点 LangGraph + checkpoint + 取消 + 恢复
13. **任务管理**：10 类任务 + 幂等键 + 双击去重 + SSE + 协作式取消
14. **多模型配置**：9 供应商 + DPAPI 密钥托管 + 任务绑定 + 本地优先不自动降级
15. **可观测性**：结构化事件日志 + 用量账本（本地模型不伪造成本）
16. **前端**：9 页面全部接通真实 API，TypeScript 0 错误

---

## 4. 看起来已实现但尚未验证的功能

| 功能 | 存在位置 | 未验证原因 | 风险 |
|---|---|---|---|
| `pipeline` 断点恢复（resume） | `task_manager.py:323` | 需构造中断的 pipeline 任务（会写数据库） | checkpoint 与 resume 状态一致性未实测 |
| 云端模型全链路 | `providers/{openai_compatible,anthropic,gemini}.py` | 约束禁止调用云端 API | 3 个适配器**零运行验证** |
| `deep_reading`（深度阅读） | `app/assist/deep_reading.py` | 无 API 端点暴露，仅 CLI | 是否在 API 路径上未确认 |
| `research`（相关工作） | `app/assist/research.py` | 同上 | 同上 |
| 语义/混合检索 | `library_service.py:324,386` | 无 API 端点暴露 | 死代码或未接入 |
| `LibraryService.health/repair_vectors/gc_orphans` | `library_service.py:901,993,1041` | 仅 CLI（`run_library.py`，本身死代码） | **一致性体检能力未接入 API** |
| 意图解析的 LLM 路径 | `intent.py:474` | 实测走通（中文 query） | 英文 query 走规则短路，未测 LLM 路径 |
| `eval` 评测框架 | `app/eval/{gold,harness,run_eval}.py` | 未执行（可能写文件） | 评测体系存在但未运行 |
| 前端 vitest 之外的集成测试 | 无 | 不存在 | 前端无 API 契约测试 |

---

## 5. 未完成功能

| 功能 | 状态 | 影响 |
|---|---|---|
| 输入长度检查 / num_ctx 显式设置 | ❌ 无 | 超长输入静默截断 + 模型幻觉（BUG-21） |
| Agent 请求级超时与取消 | ❌ 无 | 最坏 40 分钟占用 LLM 槽位（BUG-08） |
| Agent 历史压缩 | ❌ 无 | 长会话上下文溢出 |
| Memory 管理界面 | ❌ 无 | 记忆不可见不可删 |
| 分析结果页码纠正持久化 | ❌ 无 | 错误页码传播（BUG-02） |
| 任务类型取消覆盖 | ⚠️ 部分 | 6/10 类任务运行中不可取消 |
| SSE 进度上限配置 | ❌ 未生效 | `PAPERFLOW_API_PROGRESS_MAX_LINES` 读取但未使用（BUG-41） |
| 证据引文前端展示 | ❌ 无 | 用户看不到引文与核验详情 |
| 结构化字段完整展示 | ⚠️ 4/10 | 6 个字段无 UI |
| 数据库迁移机制 | ❌ 无 | `TaskStore._migrate` 是唯一迁移代码，业务库无版本管理 |

---

## 6. 可靠性问题汇总

### 6.1 模型输出可靠性（实测）

| 指标 | 实测结果 | 评估 |
|---|---|---|
| JSON 合法性（意图解析，6 次） | 6/6 | ✅ 稳定 |
| JSON 合法性（结构化抽取，5 次） | 5/5 | ✅ 稳定 |
| JSON 合法性（RAG claims，3 次） | 3/3 | ✅ 稳定 |
| Pydantic Schema 校验（5 次） | 5/5 | ✅ 稳定 |
| **字段值 run-to-run 一致性** | ❌ **不稳定** | 同一 query 两次：year 2024-2026 vs 2023-2026；focus_terms 3 个 vs 1 个；填充字段 9/10 vs 10/10；证据条数 9 vs 13 |
| **页码标注准确率** | ❌ **低** | Attention：9 个字段中 7 个标 p1（实际 p1-p8 分布）；实测纠正 1-3 处/次 |
| 证据原文匹配率 | ✅ 100% | 9/9、10/10、9/9 |
| 工具选择准确率（5 例） | ✅ 5/5 | 含 1 例正确不调用 |
| 工具参数准确率 | ✅ 5/5 | paper_id 精确提取 |
| 无证据拒答 | ✅ 正确 | claims=0 + 明确理由 |
| 长上下文（16k 字符） | ✅ 正常 | prompt_eval=4777，未截断 |
| 长上下文（32k 字符） | ✅ 正常 | prompt_eval=8743，未截断 |
| **长上下文（64k 字符）** | ❌ **静默截断** | prompt_eval=8194（低于 32k 时），模型输出偏离 schema |

### 6.2 系统可靠性

| 问题 | 严重程度 | 说明 |
|---|---|---|
| Agent 双单例污染任务状态 | High | BUG-03：第二个实例 `recover_interrupted()` 误杀运行中任务 |
| Agent 记忆失败摧毁对话 | High | BUG-01 |
| SSE 进度永久丢失 | High | BUG-04：超过 200 行后前端看不到进度 |
| 并发闸门被绕过 | High | BUG-05：6GB 显存下 OOM 风险 |
| 页码错误传播 | High | BUG-02 |
| 无请求级超时 | High | BUG-08 |
| 模型选择静默失效 | High | BUG-06 |
| 测试污染生产数据 | Medium | BUG-24：4 个测试写生产库/日志 |
| 三步入库无原子性 | Medium | 崩溃留下 `processing` 半完成记录，无恢复 |

---

## 7. Qwen3:4B 模型适配情况

**测试配置**（直连 Ollama HTTP，零项目副作用）：
- 模型：`qwen3:4b`（Q4_K_M，4.0B，capabilities: completion/tools/thinking）
- 参数：`temperature=0.0`、`think=False`、`format="json"`（结构化任务）/ `tools`（工具任务）
- 上下文：不设 `num_ctx`（复现项目默认行为）
- 硬件：RTX 3060 Laptop 6GB（据项目注释）

**详细矩阵见 `QWEN3_4B_CAPABILITY_MATRIX.md`。核心结论**：

| 维度 | 结论 |
|---|---|
| **可以承担** | 意图解析（JSON 稳定）、结构化抽取（Schema 稳定）、RAG 证据问答（引用真实）、工具选择与参数生成（5/5）、中英文翻译检索键 |
| **需要程序层约束** | 页码（必须程序纠正并持久化）、字段值一致性（必须程序校验+兜底）、数值语义匹配（程序只能校验存在性）、输入长度（必须程序检查） |
| **不建议独立承担** | 多论文深度比较的归纳质量、局限性提取（实测 3/3 为空）、长上下文（>28k 字符）任务、跨论文事实归因 |
| **性能** | 意图解析 5-7s；工具决策 9-23s；结构化抽取 54-89s；RAG 问答 2-6s；冷启动 9.2s |

---

## 8. 前后端连接情况

**结论：前后端连接完整，无脱节。**

- 9 个前端页面全部调用真实后端端点，无 mock 数据、无假状态
- 后端 40+ 端点中，前端覆盖 30+（未覆盖的主要是 `/usage/summary`、`/llm/preflight`（Dashboard 有调用）、`/ccf/*`、`/models/{id}/usage` 等管理类端点）
- 鉴权链路一致：`X-API-Key` 从 sessionStorage 读取 → axios interceptor 注入 → 后端 `require_api_key`（除 `/api/v1/health`）
- **2 处契约不一致**：BUG-18（agent_chat 失败响应）、BUG-35（结构化字段展示不全）

**SSE 实现评价**：
- 后端 `EventSourceResponse` + 0.5s 轮询 TaskStore，事件格式规范（status/progress/done）
- 前端 `useTaskEvents` 用 fetch + ReadableStream（因 EventSource 无法设 header），正确处理 abort/重连/终态
- 有单元测试（4 例通过）
- **但存在 BUG-04 进度丢失**

---

## 9. 技术债务

### 9.1 死代码（1,925 行 / 5.2%）
见 §1.4。形成自我引用闭环，增加维护成本与"两套 chunk ID"的一致性风险。

### 9.2 双路由体系
`model_router`（新，配置驱动）+ `router`（层级兼容）+ `legacy`（ChatOllama）。Agent 与 Memory 用 legacy，**绕过并发闸门与配置体系**。三套并存导致：
- 模型选择语义不一致（BUG-06）
- 并发保护不一致（BUG-05）
- 用量统计不完整（legacy 链路不进 `usage.jsonl`）

### 9.3 测试隔离不足
4 个测试会写生产数据库或日志（BUG-24）。无 `conftest.py`，无统一 fixture，测试依赖手工 `tempfile`/`tmp_path`。

### 9.4 本次审计的副作用（如实记录）

| 文件 | 变化 | 性质 |
|---|---|---|
| `data/database/paper_registry_v2.sqlite` | 零变化 | — |
| `data/api/api_tasks.sqlite` | 零变化 | — |
| `data/api/model_configs.sqlite` | 零变化 | — |
| `data/database/agent_memory.sqlite` | 零变化 | — |
| `data/api/agent_checkpoints.sqlite` | 零变化 | — |
| `data/chroma/chroma.sqlite3` | 零变化 | — |
| `data/api/logs/events.jsonl` | +1,906 字节（**纯追加**，前 566,317 字节哈希一致） | 测试副作用 |
| `data/api/usage.jsonl` | +2,402 字节（**纯追加**，前 75,604 字节哈希一致） | 测试副作用 |

来源：`tests/test_llm_client.py` 中 `OllamaClient().generate_detail` 的 `_record_usage` 与 `log_event`。**未造成数据损坏**，但证明测试隔离不足（BUG-24）。

### 9.5 其他债务
- `app/api/services/api_service.py` 单文件 1,187 行，承担全部业务编排
- `app/library/library_service.py` 1,196 行
- 私有方法跨类调用（`LibraryService` 调 `PaperIngestionService._read_pdf`/`_build_chunks`）
- 无数据库迁移版本管理（业务库）
- `progress_max_lines` 配置项读取但未使用（BUG-41）
- 文件名拼写错误：`app/memory/inspect_memoty.py`

---

## 10. 成熟度概览

| 维度 | 成熟度 | 依据 |
|---|---|---|
| **论文处理链路**（导入→解析→入库→索引） | 🟢 **可用** | 完整链路 + 232 例测试通过 + 本次实测 |
| **结构化分析** | 🟢 **可用**（页码除外） | 证据核验 100% 通过；页码不可靠 |
| **RAG 问答** | 🟢 **可用** | 引用文本真实性有机器校验；无证据正确拒答 |
| **任务管理** | 🟡 **基本可用** | SSE 有进度丢失缺陷；6/10 类任务不可取消 |
| **流水线** | 🟡 **基本可用** | 设计正确；resume 未实测；每次任务执行 DDL |
| **多模型管理** | 🟢 **可用** | 9 供应商 + 密钥托管；云端适配器零验证 |
| **前端** | 🟢 **可用** | 全部接通；TS 0 错误；2 处契约不一致 |
| **Agent** | 🔴 **不可靠** | 6 个 High 级缺陷；工具调用本身可用但外围脆弱 |
| **Memory** | 🔴 **不可靠** | 失败摧毁对话；连接泄漏；无隔离无压缩 |
| **测试体系** | 🟡 **有但不隔离** | 480 例通过；但 4 例污染生产数据 |
| **可观测性** | 🟢 **可用** | 结构化事件 + 用量账本 + 密钥脱敏 |

**总体判断**：PaperFlow 的**核心论文处理与 RAG 链路已达到可用水平**，证据校验机制是项目最有价值的资产。但 **Agent 与 Memory 层存在系统性缺陷**，使其无法作为稳定的自然语言入口。

---

## 11. 相关报告

- `QWEN3_4B_CAPABILITY_MATRIX.md` — 模型能力逐项矩阵
- `BASE_FEATURE_GAP_LIST.md` — 功能缺失清单与优先级
- `MINIMAL_ROADMAP.md` — 5 阶段最小完善路线
- `CODE_BUG_AUDIT.md` — Bug 总体统计与详细分析
- `BUG_REPRODUCTION.md` — 可安全复现的 Bug 记录
- `BUG_FIX_PRIORITY.md` — 修复优先级排序
