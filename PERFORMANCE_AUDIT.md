# PERFORMANCE_AUDIT.md — PaperFlow 性能与资源审计（Phase 1）

- 审计日期：2026-12-02
- 目的：为接入 Dify 前端与响应时间/成本优化提供**基于实测与代码证据**的现状盘点
- 约束遵守：本阶段只审计，不改业务代码、不改数据库结构、不跑统一测试、不删功能
- 证据类型标注：
  - **[实测]**：本阶段用只读脚本测得（进程内 `perf_counter`，Ollama 本机服务，未动数据）
  - **[静态]**：代码走读结论（给文件:行号）
  - **[历史]**：阶段 8 报告已实测的数字，注明来源

---

## 0. 审计方法

| 手段 | 内容 | 是否改动系统 |
|---|---|---|
| 代码走读 | 14 个包、关键调用链逐文件核对 | 否 |
| 只读微基准 | 子进程冷导入、服务构造、检索/嵌入/生成的单次延迟 | 否 |
| SQL 只读检查 | 表清单、连接方式、WAL/索引 | 否 |
| 阶段 8 数据引用 | 工作流各阶段耗时、RAG 6 问、比较 43s | 否（已有日志） |

未执行：单元测试回归、任何写入型操作、任何代码修改。

---

## 1. 环境与常驻服务

- Windows + Python 3.11.18（conda `local-agent`）
- Ollama：`qwen3:4b`（Q4_K_M，2.5GB）、`nomic-embed-text`（F16，0.27GB）
- 存储：SQLite（`data/database/paper_registry_v2.sqlite`）+ Chroma（`data/chroma`）
- **无 Web 服务**：当前所有入口都是 CLI（`app/*/run_*.py`），无 FastAPI/HTTP 层 [静态]
- **无 asyncio**：全项目 `grep asyncio|async def|await` 为 0 命中 [静态]

---

## 2. 逐项审计（对应用户清单 1–18）

### 2.1 LangGraph 工作流及节点

现状 [静态]：`app/workflow/graph.py` 8 节点
`parse_query → search_papers → review_candidates → download_papers → analyze_papers
→ classify_papers → save_to_library → generate_summary`，条件边保证任何阶段空转都落到 summary。

- 节点不直接 import 服务，全部来自 `ServiceBundle`（`app/workflow/services.py:21`）——可注入、可测，架构对 API 化友好。
- **每次运行构造一次** `build_services()` **[实测] 54–245ms**、`build_workflow_graph()` **22ms**——对 CLI 可忽略；对 API 每请求重建也可接受，但没必要（见 B-08）。
- **重大功能缺口**：整个工作流**不写向量库**。`nodes.py` 中无任何 `ingest/add_chunks/reindex` 调用 [静态，grep 证实]；下载成功后 `papers.index_status` 停在 `pending`。这意味着 Dify 用户跑完"检索→入库"后，RAG 立刻问这篇论文会**检索不到**（向量库没有它的分块）。这不是性能问题，是集成前置缺口（见 B-06）。
- 每次运行创建 **3 个 `OllamaClient`**（意图解析 `run_workflow.py:380` + 分析器 + 分类器各自内部创建）[静态]。对象本身轻量（见 §2.3），不构成负担，但说明"客户端统一注入"没有做。
- 中断/恢复：`SqliteSaver` + `thread_id`，非交互停在 review 退出码 3 [历史：阶段 8 实测]。

### 2.2 Ollama 调用

现状 [静态]：`app/llm/client.py` 是对 `/api/generate` 的同步 `requests.post` 封装。

- **每次调用新建 TCP 连接**：`_post` 直接 `requests.post(...)`（`client.py:143-147`），没有 `requests.Session`。本地回环下单次开销 ~1-3ms，占比可忽略；真正的问题是没有连接复用与并发池，Dify 高频调用下会放大。
- **没有传 `keep_alive` / `num_gpu` / `num_thread`**：全项目 grep 无命中 [静态]。Ollama 用默认值（keep_alive 5 分钟），模型加载/驻留行为完全交给服务端默认——首次加载 **[实测] qwen3:4b 4.3s、nomic-embed-text 1.45s**。
- 超时：默认 300s；工作流给分析单独 `OllamaClient(timeout=max(30, analysis_timeout))`（`run_workflow.py:377-382`）。
- 重试：仅"token repeat limit"场景自动以 `repeat_penalty=1.3` 重试一次（`client.py:128-138`）——这是唯一内建的重试，429/网络错误全部上抛。

实测延迟 [实测，warm]：

| 调用 | 延迟 |
|---|---|
| generate num_predict=1（暖） | 0.07–0.14s |
| generate 32 tokens | 1.8–2.2s |
| 首次 generate（进程首调，含模型加载） | 4.3s |
| embed_query（暖） | 0.02–0.04s |
| embed_query（首次，含嵌入模型加载） | 1.45s |
| embed_documents ×8 | 0.067s（约 8ms/条） |

两个模型**可同时驻留**（实测 generate ↔ embed 交替无换出抖动：gen 0.12s / embed 0.02s），
但这是本机结论；显存紧张时策略会变，接入 Dify 后调用频率上升需要重新观察。

### 2.3 LLM 初始化方式

| 构造点 | 方式 | 代价 |
|---|---|---|
| `PaperAnalyzer`（`paper_analyzer.py:98-103`） | 每实例新建 `OllamaClient` | 轻（纯 Python 对象） |
| `PaperClassifier`（`classifier.py:311-316`） | 同上 | 轻 |
| `QAService` / `Comparer` / `DeepReader` / `ResearchAssistant` | 各自 `client` property 懒建（如 `qa.py:171-173`） | 轻 |
| 意图解析 | `nodes.py:130-135` 懒建 或 `run_workflow.py:380` 显式 | 轻 |
| 遗留：`graph/nodes.py:10`、`graph/agent_nodes.py:16`、`memory/manager.py:24` | **模块级** `OllamaClient` / `ChatOllama` | import 即创建 |

结论 [实测+静态]：`OllamaClient` 本身只是参数容器，**不存在"重复加载模型"**——
模型加载发生在 Ollama 服务端，客户端对象多建几个不加载权重。
真正的问题是：同一进程内同模型多客户端 → 无法共享 HTTP 连接池（配合 §2.2）。

### 2.4 Embedding 初始化方式

4 处 `OllamaEmbeddings` [静态]：

| 位置 | 时机 | 备注 |
|---|---|---|
| `app/rag/vector_store.py:16` | **模块级，import 即创建** | 全项目检索都复用它 |
| `app/services/paper_ingestion_service.py:87` | 每实例 | 与上一处重复 |
| `app/rag/library_manager.py:34` | **模块级**，且 38 行同时构造 `Chroma` | import 该模块就有副作用 |
| `app/memory/embedding.py:5` | 模块级（遗留） | 主链路不用 |

`OllamaEmbeddings` 对象构造 **[实测] PaperIngestionService 整体 init 0.05s**，不贵；
贵的是它背后每次检索的 HTTP 嵌入调用（warm 31ms，可接受）。
问题在**4 套配置没有统一出口**（模型名、base_url 各写各的），改 embedding 模型要动 4 处。

### 2.5 Chroma 初始化与检索

- `ChromaVectorIndex.store()`（`vector_index.py:110-125`）每实例懒建一个 `langchain_chroma.Chroma`
  （内部是 chromadb `PersistentClient`，打开 `chroma.sqlite3`）。
  **[实测]** 进程内首次建 **~5.4s**（被 `chromadb` 的懒 import 支配），之后新建实例 **0.01–0.12s**。
  含义：**常驻进程首请求 ~5s，之后每个请求的向量库握手几乎免费**；若 Dify 走"每次请求起子进程跑 CLI"的模式，则每请求都付 5s（见 API 设计的选型结论）。
- 检索路径 `similarity_search_with_relevance_scores`：每次调用都把 query 送 Ollama 嵌入（31ms）+ Chroma 查询。
  **没有查询缓存**——同一问题重复问两次就嵌两次。
- `EvidenceRetriever.collect()`（`assist/retrieval.py:77-122`）：`k*4` 取回 → 逐条 `PathIndex` 归属 → 去重。
  **[实测]** collect 单路 36–87ms；中文问题走双路检索（原始 + 翻译后）**0.69–0.87s**。
- `EvidenceRetriever.papers()`（`retrieval.py:44-46`）每次 `collect` 都执行 `registry.list_papers()` 全表查询并重建 `PathIndex`；
  中文问答一次 ask 会 collect 两次 → **2 次全表查询 + 2 次 PathIndex 构建** [静态]。
- 遗留 `get_vector_store()`（`rag/vector_store.py:27-36`）**每次调用新建 Chroma**；`add_documents`（旧管线）每次写入都走它。

### 2.6 SQLite 操作

- 全项目短连接模式：每个操作 `sqlite3.connect` → 操作 → 关闭 [静态]。
  **[实测]** 连接+单查询 2.8ms；`PaperRegistry()` 构造（含建表 IF NOT EXISTS）6.3ms；`list_papers` 2.9ms。
- **WAL 已被移除**：阶段 2 在受管文件系统上遇 "attempt to write a readonly database"，改为靠
  `busy_timeout=15000` 串行化 [静态/历史]。
  影响：多线程写会互相等待；Dify 并发写场景（同时入库/分析/管理）下锁竞争会显现。
- **连接泄漏（未修复的同类缺陷）**：`LibraryService._connect`（`library_service.py:190-193`）返回裸连接、
  `tables()`（:205-210）用 `with sqlite3.connect(...)`——这两处**不关闭连接**（阶段 8 修过 registry 的同款 bug，这里漏了）。
- 无索引层面的热点：`papers` 表有 title/year 索引；`paper_tags` 有索引；查询都走 `LIKE`/等值 [静态]。

### 2.7 PaperRegistry

- 19 个模块直接 import 它（扇入最高）[静态]——它是全局中心，API 化后所有请求都会经过它。
- `update_metadata` 白名单只允许 6 个字段（`paper_registry.py:229-245`）；
  `delete_paper_record` **只删 papers 行**（:268-277），注释明确"不负责 Chroma"。
- 风险组合：`PaperManagementService.delete_paper` 用它删库 → 留下 analysis/classification/tags 孤儿行（见 §2.9）。

### 2.8 PaperIngestionService

- 单类 5 个职责：PDF 读页、元数据提取、切块、写向量、登记入库（`paper_ingestion_service.py`，386 行）[静态]。
- `_read_pdf`（PyMuPDF 逐页）+ `parse_pdf`（结构化解析，也是 PyMuPDF）：手动"入库→分析"路径会**把同一 PDF 解析两遍** [静态]。
  页级解析 [实测] 0.3–1.2s/篇，结构化解析同量级——双解析约多付 0.5–2s/篇。
- `_write_vectors` 无条件 `add_texts`（依赖确定性 chunk id 幂等，但重复入库会**重新嵌入全部分块**）[静态]。
- `LibraryService.ingestion` 属性直接 `PaperIngestionService()`（`library_service.py:201-206`）——
  只为复用 `_read_pdf/_build_chunks` 两个方法，却连带创建 embedding 对象与生产路径绑定 [静态]。

### 2.9 PaperManagementService

- `__init__` 即 `PaperIngestionService()` 并**立即访问 `.vector_store`**（`paper_management_service.py:15-20`）→
  每次构造都打开 Chroma 客户端。**[实测] 单次构造 93–129ms**。
- `list_papers/get_paper_details/update_paper_metadata` 这些只读操作也要付这 129ms。
- **删除语义弱**：`delete_paper`（:65-96）= 单键向量删除 + `delete_paper_record`（只删 papers 行）。
  对比 `LibraryService.delete`（阶段 6：paper_id+file_path 多键删向量、单事务清 5 表 13 行）——
  **Agent 工具 `delete_paper` 走的是弱版本**，会产生 analysis/classification/tags 孤儿行 + 遗留向量残留 [静态]。
- `reindex_paper`（:98-140）同样与 `LibraryService.reindex` 平行实现，且用 ingestion 的无条件写入。

### 2.10 搜索、下载、解析、分类

| 模块 | 实测/静态 | 关键点 |
|---|---|---|
| 搜索 | 每源 1 请求，OpenAlex 2.27s / Crossref 2.28s [历史]；**[实测]** 每源一个 `requests.Session`（`http_client.py:335-336`），连接复用正确 | arXiv 403 外部问题；4 源并行 ThreadPoolExecutor；同查询无缓存 |
| 下载 | 2 篇 3.8s（含 3s 域名节流）；第二轮 0 请求 [历史] | `downloader.py:309` 裸 `requests.get`，无 Session [静态]；SSRF 防护+重试齐备 |
| 解析 | parse-only 0.3–1.2s/篇 [历史]；峰值内存 69.9MB [历史] | 全同步；无并行页处理 |
| 分析 | 93–102s/篇（11–12 页）；工作流内 52.7s（29 页综述）[历史] | 1 次 LLM 调用（+失败重试 1）；上下文 24k 字符 |
| 分类 | 19.0s/篇 [历史] | 1 次 LLM 调用（+repeat-limit 重试 1） |

### 2.11 Tool Calling Agent

两套工具族 [静态]：

1. `app/workflow/tools.py`：`paperflow_search` / `paperflow_ingest`。
   `full_pipeline` **在 Agent 的一个回合内同步跑完整个 LangGraph 工作流**（`_run` → `graph.invoke`，
   `tools.py:95-110`），单篇 77.5s+、多篇更久——Agent 调用方（无论 Dify 还是本地 Agent）会被阻塞到超时。
   且**每次工具调用重新 `build_workflow_graph`**（:103）。
2. `app/tools/paper_tools.py`：15 个 `@tool`。每次调用都在函数内 `PaperManagementService()`（:297 等）→
   每次付 129ms Chroma 构造 + 新 registry。`rag_paper_qa` 每次调用新建 `QAService`（5ms，可接受）。

无任何超时/取消机制：工具一旦开始跑全流程，Agent 无法中断（LangGraph 的 interrupt 在这个路径被 `checkpointer=None` 关掉了）[静态]。

### 2.12 RAG 问答模块

流程 [静态]：`QAService.ask` → `_collect_evidence`（中文：先原始检索，再调 LLM 翻译成英文检索，两次结果按分数合并）
→ 拼证据 → 1 次 LLM 生成 → `validate_claims` 逐条核验 → 拒答/事实/推断。

**[实测] 单次 ask 分解**（"训练使用的是什么优化器？"）：

| 环节 | 耗时 |
|---|---|
| 查询翻译（LLM） | 0.52s |
| 证据检索（中文两路） | 0.78s |
| 证据上下文构建 | <0.05s |
| 答案生成（LLM） | ≈3.4–5s（整题 5.49s；6 题均值 8.1s [历史]） |

- 中文问题的翻译是**无条件调用**（`_has_cjk` 即翻译，`qa.py:296-310`）——每问多付 0.5–3s。
- `merge_evidence` 已按分数合并（阶段 8 修复），检索质量达标，此处只谈耗时。
- 阶段 8 的数值校验（数字必须在引文中）不产生额外 LLM 调用 [静态]。

### 2.13 多论文比较模块

- `Comparer.analyze`：**1 次** LLM 调用产出全部差异（`comparison.py:249`），非逐维度调用 [静态]。
- `ResearchAssistant.gaps`：另 1 次（`research.py:221`）。
- **[实测]** `--compare P1 P2 --gaps` 全程 43s（2 次 LLM 调用 + 两次分析读取）。
- 维度数据直接来自阶段 3 分析 JSON，**零向量检索、零额外解析** [静态]——比较是读密集型，成本可控。

### 2.14 是否存在重复加载模型？

- 客户端对象层面：是（分析器/分类器/QA/比较/深读/研究/意图各自持有一个 `OllamaClient`），但对象轻量 [静态]。
- Ollama 服务端层面：**没有证据表明存在反复加载**。实测两个模型可同时驻留、交替调用无抖动（gen 0.12s / embed 0.02s）；
  首次加载成本 qwen 4.3s + nomic 1.45s，每个进程/每次 Ollama 重启各付一次 [实测]。
- 风险项：显存不足时 Ollama 会在两模型间换页，**本机未观察到，但接入 Dify 后并发升高需监控**（见 B-12）。

### 2.15 是否存在重复解析、重复 Embedding？

| 场景 | 是否重复 | 证据 |
|---|---|---|
| 手动"入库→分析"全链路 | **双解析**：`_read_pdf`（页文本，喂切块）+ `parse_pdf`（结构，喂 LLM） | [静态] 两个独立 PyMuPDF 入口 |
| 工作流路径 | 不重复（只走 `parse_pdf`），但**完全没有向量** | [静态] nodes.py 无 ingest |
| `--reindex` | 重读 PDF 页 + 重新嵌入全部分块（即使内容没变，embedding 也会重算；写入端靠 chunk id 去重兜底） | [静态] `reindex`→`_read_pdf`→`add_chunks` |
| 重复入库同一 PDF | 重新嵌入全部分块（`_write_vectors` 无条件 add，同 id 覆盖） | [静态] |
| RAG 同一问题重复问 | 重复嵌入 query + 重复 LLM 答案，无缓存 | [静态] |
| 分析重跑 | 不重复解析（`parse_only` 有 parsed JSON 缓存），但 LLM 重跑 | [静态] |

### 2.16 是否存在同步阻塞操作？

**全部是** [静态]：LLM（requests）、嵌入、Chroma、SQLite、PyMuPDF、LangGraph `invoke` 全同步；
唯一的并发是检索按源并行（ThreadPoolExecutor）与下载 workers。
对 CLI 无碍；对 API/Dify：任何长任务（分析 50–102s、比较 43s、深读 45s）都会占住工作线程，
FastAPI 默认线程池有限，几个并发用户就能把服务打满。

### 2.17 是否存在不必要的 Agent 推理？

| 场景 | 问题 | 证据 |
|---|---|---|
| 意图解析 | 规则结果已算好（`fallback = rule_intent(...)`，`intent.py:451`），但只要有 client 就**必定**再调一次 LLM（:458）；实测每次工作流 5.67s | [静态+历史] |
| 中文翻译检索 | 每个 CJK 问题无条件翻译调用（0.52–3s） | [静态+实测] |
| `paperflow_ingest` 工具 | 在 Agent 回合内同步跑全流程，期间 Agent 自身的推理循环被挂起 | [静态] |
| `rag_paper_qa` | 每问 2 次 LLM（翻译+答案）+ 2 次检索；对短问题无短路 | [静态] |
| 深度阅读 | 默认 4 节 × 1 调用 + 公式 1 调用 ≈ 5 次，串行 44.7s [历史] | 可并行/可缓存 |

### 2.18 是否存在大量重复 API 请求？

- 搜索：同一查询每次全量重新检索（OpenAlex/Crossref/arXiv 各 1 请求），**无查询缓存**；
  候选文件按时间戳落盘但不复用 [静态]。
- 检索：`EvidenceRetriever.papers()` 每次 collect 全量 `list_papers` + 重建 PathIndex [静态]。
- 下载：有完善的跳过逻辑（状态机 + hash），不存在重复下载 [静态/历史]。
- Ollama：无任何响应缓存；`generate` 无幂等键 [静态]。
- 外部 HTTP：429/退避实现正确（阶段 8 验证），不会造成风暴 [历史]。

---

## 3. 资源占用小结

| 资源 | 实测 | 说明 |
|---|---|---|
| 解析峰值内存 | 69.9MB（11 页） | tracemalloc，Python 对象 [历史] |
| QA 单次内存 | 0.52MB | 不含 Ollama 进程 [历史] |
| 冷启动 import | 3.9–5.5s | `app.assist.qa` 5.49s / `run_workflow` 3.95s [实测] |
| 常驻进程稳态 | 未测 | 当前无常驻服务 |
| 磁盘 | 单篇 PDF 0.8–2.2MB、向量 ~15KB/块 | [历史] |

---

## 4. 审计结论（一句话版）

1. **架构对 API 化友好**：Service 层可注入、CLI 与逻辑分离、LangGraph 状态可断点——加 FastAPI 壳不需要动业务代码。
2. **三个必须先解决的结构问题**：工作流不产出向量（RAG 断链）、Tool 层同步跑全流程（必超时）、
   `PaperManagementService` 弱删除语义（会产生脏数据）。
3. **四个高性价比耗时点**：意图无条件 LLM（5.7s）、中文翻译无条件调用（0.5–3s）、双解析（0.5–2s）、
   工具层每调用重建 Chroma（129ms）。
4. **部署形态决定成败**：冷启动 import 4–5.5s → 必须常驻进程，不能"每次请求起子进程跑 CLI"。
