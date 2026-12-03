# PROJECT_AUDIT.md — PaperFlow 阶段 0 项目审计报告

> 审计对象：`D:\学习\PapperFlow`（目录名拼写为 PapperFlow，代码内标识为 PaperFlow）
> 审计时间：2026-12-01
> 审计方式：全量源码静态审计 + 数据库/向量库只读探查
> 审计约束：未修改、未删除、未重构任何现有代码与数据

---

## 0. 结论摘要

PaperFlow 目前是一个**以 RAG 问答和论文库管理为主体的原型**，其**采集主线（搜索→获取→下载）完全缺失**，**分析主线（全文解析→结构化分析→分类标签→落库）只完成了一半且未串联**。

一句话结论：**已有的能力集中在"论文进来之后"，而"论文怎么进来"这一步几乎没有实现，且"进来之后"存在两套并行、互不兼容的数据管线。**

| 维度 | 评价 |
|---|---|
| 核心主线 9 步 | 完整 1 步、部分 5 步、缺失 3 步 |
| 数据地基 | 双注册表 + 双数据库 + 单向量库混装两套元数据（严重） |
| 可运行性 | 静态无语法错误，但存在 3 处运行时必崩缺陷；本机无法执行验证（无依赖清单、无可用解释器环境） |
| 可维护性 | 中低：`sys.path` hack 遍布 14 个文件、模型名硬编码 9 处、无配置层、无测试 |
| 最亮眼的部分 | `app/rag/` 的**证据约束 + 引用校验 + 修复重试**闭环，是全项目工程质量最高的模块 |

---

## 1. 审计范围与方法

### 1.1 实际覆盖范围

| 审计项 | 覆盖情况 |
|---|---|
| 目录结构与模块职责 | 全量，40 个 `.py` 文件、4224 行 |
| 已有论文分析模块 | 全量，定位到 3 处并行的"分析"实现 |
| LangGraph 工作流 | 全量，2 张独立图 + 5 个运行脚本 |
| Tool Calling Agent | 全量，16 个工具定义 |
| SQLite 数据库 | 4 个库文件，逐表读取 schema 与行数 |
| Chroma 向量数据库 | 直接查 `chroma.sqlite3`，统计 175 条向量及其元数据键分布 |
| PDF 导入与管理 | 全量，定位到 3 处并行的解析实现 |
| RAG 模块 | 全量，含检索、证据装配、引用校验 |
| 多论文比较模块 | 全量检索，**不存在**（`compare|对比|比较` 零命中） |
| 长期记忆模块 | 全量，含存储、向量、提取、注入链路 |

### 1.2 方法与局限（必须明示）

- 本次为**静态审计 + 只读数据探查**，**未执行任何业务流程**（未跑 LangGraph、未调 LLM、未写库）。
- 原因：项目**无 `requirements.txt` / `pyproject.toml`**，工程内**无虚拟环境**；本机 Python 3.13 与 Python 3.11 的 site-packages 中均未找到 `langgraph`、`langchain_chroma`、`chromadb`；`__pycache__` 为 `cpython-311`，说明实际运行用的是另一个未被记录的解释器。
- 因此：凡标注 **【已核验】** 的结论，均有源码行号或数据库实测数字支撑；凡标注 **【静态推断】** 的结论，为基于语言语义的确定性推理，未做运行验证。
- 所有"不可运行"判断不应被理解为"业务逻辑错误"，仅表示**环境不可复现**。

> **环境补充（2026-12-01 22:41，由用户提供）**
>
> 实际解释器为 `D:\anaconda3\envs\local-agent\python.exe`（Python 3.11.18），
> 与 `__pycache__` 的 `cpython-311` 吻合。该环境已装齐：`requests 2.34.2`、
> `pymupdf 2.2`、`langchain-core 1.8.4`、`langgraph 1.2.24`、`langgraph-checkpoint-sqlite 3.1.3`、
> `chromadb 1.5.9`、`langchain-ollama 1.2.0`、`langchain-chroma 1.2.0`、`numpy 2.4.6`。
>
> 因此上文"环境不可复现"的**结论依然成立**（缺依赖清单与版本记录），但"无法执行"的**状态已解除**：
> - 已复核：`app/graph/workflow.py` 的分析图在该环境下**可正常编译**（11 个节点）。
> - 已复核：`BaseTool.__call__` 在 langchain-core 1.8.4 中**仍存在**，故本文 §5.1
>   关于「导入名与 `@tool` 重名导致调用失败」的判断成立（失败原因是参数签名不匹配，而非方法缺失）。
> - 已复核：`pdf_validator` 的 PyMuPDF 深检对真实 PDF 得出 11 页 / 12 页，与 `papers.total_pages` 一致。
> - **仍未复核**：LLM 相关流程（需本地 Ollama 服务在跑）、`paper_tools.py` 中两个工具的实际调用（需触发 Agent）。


---

## 2. 项目概况

### 2.1 规模

```
app/           35 文件 / 3478 行    业务代码
data/database/  3 文件 /  301 行    数据访问层（放在 data/ 下，非标准位置）
prompts/        1 文件 /   25 行
tests/          空
docs/           空
config/         空
```

### 2.2 目录与实现状态

| 目录 | 文件数 | 状态 | 说明 |
|---|---|---|---|
| `app/collectors/` | 0 | **空目录** | 采集器（目标步骤 1/2/4）预留位，从未实现 |
| `app/parser/` | 0 | **空目录** | PDF 解析预留位，实际解析散落在 3 处 |
| `app/core/` | 0 | **空目录** | 核心抽象/配置预留位，从未实现 |
| `app/storage/` | 0 | **空目录** | 存储抽象预留位，实际存储散落在 2 套 registry |
| `app/analysis/` | 1 | 单文件，**孤儿** | `PaperAnalyzer` 仅被自身 `__main__` 引用，无人调用 |
| `app/graph/` | 10 | 有实现，**两张互不相连的图** | 见图 2.3 |
| `app/llm/` | 1 | 极简封装 | 33 行，仅 `/api/generate` 直连 |
| `app/memory/` | 5 | 有实现，**注入环节断裂** | 见 §3.9 |
| `app/rag/` | 15 | **最完整** | 含引用校验闭环 |
| `app/services/` | 3 | 有实现，**与 rag 管线并行** | 新管线，与旧管线冲突 |
| `app/tools/` | 1 | 有实现，**2 个工具必崩** | 见 §5.1 |
| `config/` | 0 | 空目录 | 无配置层 |
| `tests/` | 0 | 空目录 | 零测试 |

### 2.3 现有数据流（实况）

```
                    ┌─────────────────────────────────────────┐
   人工放 PDF ─────►│ 管线 A（旧）app/rag/ingest.py           │
   (无下载器)       │ pdf_loader → splitter → vector_store    │──┐
                    │ 不写任何 registry！                     │  │
                    └─────────────────────────────────────────┘  │
                                                                  ├─► 同一个 Chroma
                    ┌─────────────────────────────────────────┐  │   collection
   人工给路径 ─────►│ 管线 B（新）paper_ingestion_service     │──┘   paperflow_papers
                    │ _read_pdf → _extract_metadata           │      （ID/metadata 不同构）
                    │ → _build_chunks → _write_vectors        │
                    │ → PaperRegistry(v2).register_paper      │
                    └─────────────────────────────────────────┘
                                                                  │
                    ┌─────────────────────────────────────────┐  │
                    │ 管线 C（旧-旧）library_manager.add_pdf  │──┘
                    │ 写 PaperRegistry(v1) + 同一 collection  │
                    └─────────────────────────────────────────┘

   分析：PaperAnalyzer（孤儿） / graph.nodes.analyze_paper_node（硬编码 demo，只吃 title+abstract）
   检索问答：retriever → qa_chain → citation_validator ✔ 可用
   采集：不存在
```

**三条写入路径、两套注册表、一个向量库**——这是当前最核心的结构性问题。

---

## 3. 逐项核查结果

### 3.1 目录结构与模块职责

| 发现 | 证据 |
|---|---|
| 5 个目录为空壳（collectors/parser/core/storage/config），预留了正确的分层意图，但无一落地 | `ls app/*/` |
| `app/`、`app/graph/`、`app/llm/`、`app/tools/`、`app/analysis/` 均**缺 `__init__.py`**，依赖 PEP 420 隐式命名空间包；`app/rag`、`app/memory`、`app/services` 有 | 【已核验】`find app -name __init__.py` |
| 14 个文件在模块顶部插入 `sys.path.insert(0, ...)` 来修复导入，属工程反模式（正确做法是项目根加入 `PYTHONPATH` 或以包方式安装） | 【已核验】如 `app/graph/nodes.py:5`、`app/tools/paper_tools.py:5` |
| 数据访问层 `paper_registry.py` 放在 `data/database/` 而非 `app/storage/`，与 `app/storage` 空目录职责重叠 | 【已核验】 |
| 职责边界混乱：`paper_tools.py`（工具层）同时承担了工具定义、业务编排、输出格式化、路径常量五重职责，441 行 | 【已核验】`app/tools/paper_tools.py` |

### 3.2 已有论文分析模块

存在**三处并行、互不复用**的"分析"实现：

| # | 位置 | 输入 | 输出 | 是否被调用 | 是否落库 |
|---|---|---|---|---|---|
| 1 | `app/analysis/paper_analyzer.py` (45行) | title + abstract | 自由文本 | **否（孤儿）** | 否 |
| 2 | `app/graph/nodes.py:24` `analyze_paper_node` | `state["title"]` + `state["abstract"]` | 自由文本 | 仅被 demo 图调用 | 否 |
| 3 | `app/graph/nodes.py:51` `quality_check_node` | 上述分析 + 摘要 | PASS/NEEDS_REVISION | 仅被 demo 图调用 | 否 |

关键结论（【已核验】）：
1. **三处分析的输入都只有"标题 + 摘要"，从不读取 PDF 全文。** 这与目标的"⑥PDF 解析 → ⑦结构化分析"直接矛盾：解析出的 53 个 chunk 除了进向量库，从未参与分析。
2. **分析结果是自由文本，不是结构化字段**。`prompts/paper_analysis.txt` 虽规定了 6 个维度（research_problem/methodology/dataset/contributions/limitations/research_field），但无 JSON schema 约束、无解析、无校验，模型实际输出格式不可控。
3. **`papers` 表没有任何分析结果字段**（§3.5 schema 可见），"分析结果落库"这一目标（步骤 9）**无存储载体**。目前唯一的落盘方式是用 `save_paper_note` 工具写一个自由格式 `.md`（`data/notes/`，仅 1 个文件、397 字符，内容为概括性描述，非单篇论文分析）。

### 3.3 LangGraph 工作流

存在**两张互不连通的图**：

**图 1：论文分析图**（`app/graph/workflow.py:23`）
```
START ─┬─► analyze ─► quality_check ─┬─retry─► prepare_retry ─┐
       │                              │                        │
       │                              └─done──► quality_done ──┤
       ├─► classify ──────────────────────────────────────────┤─► generate_report ► human_review ─┬─approve─► END
       └─► extract_keywords ──────────────────────────────────┘                                   ├─revise─► revise_after_human ─► generate_report
                                                                                                 └─reject─► END
```
评价：结构设计是合理的（并行分支 + 汇合 + 重试 + human-in-the-loop 中断恢复），**这是全项目对 LangGraph 用得最"正当"的地方**。但：

| 问题 | 证据 | 影响 |
|---|---|---|
| 该图**不接任何真实数据**，5 个运行脚本全部硬编码同一段 Transformer 摘要 | `run.py:13`、`debug.py:13`、`run_persistent.py:36`、`run_human_review.py:35` | 图是 demo，不是产品链路 |
| `classify_paper_node` 返回键名 **`research_fild`（拼写错误）**，而 State 定义为 `research_field` | `nodes.py:111` vs `state.py:9` | 【静态推断】`research_field` 恒为空 → 报告"研究领域"章节必空、分类结果**永久丢失** |
| 报告只做字符串拼接，不写库、不写文件 | `nodes.py:113-134` | 分析产出无处落地 |
| 质量检查依赖 LLM 自评且用 `"STATUS: PASS" in text` 判据 | `nodes.py:139-141` | 判据脆弱；LLM 若不遵守格式，会一直重试到 `max_retries` |
| 分析、分类、关键词三个节点串行调用同一个本地 4B 模型 3~5 次 | `nodes.py` | 单篇论文 5+ 次推理，Qwen3-4B 本地推理延迟与成本未评估 |

**图 2：Tool Calling Agent**（`app/graph/agent_workflow.py:27`）
`memory_retrieve → agent ⇄ tools → memory_save → END`
评价：标准的 ReAct 工具循环，实现正确。但它**是一个"论文库问答/管理聊天机器人"，不是论文采集分析流水线**。它无法搜索论文、无法触发采集、无法触发分析入库。

**结论**：目标主线的 9 个步骤，**没有任何一个是在 LangGraph 图里被编排的**。两张图分别停在"demo"和"聊天"层面。

### 3.4 Tool Calling Agent（工具层）

共 16 个工具（`paper_tools.py:420-442`），按职责分组：

| 组 | 工具 | 状态 |
|---|---|---|
| 笔记（与论文库无关） | `list_saved_papers`、`search_local_papers`、`save_paper_note` | 可用，但操作的是 `data/notes/*.md`，与 `papers` 表**完全脱节** |
| RAG 问答 | `rag_paper_qa` | 可用 |
| 旧管线（v1 注册表） | `import_paper_pdf`、`list_knowledge_papers`、`delete_knowledge_paper`、`reindex_knowledge_paper`、`update_paper_tags` | **其中 2 个必崩**（§5.1） |
| 新管线（v2 注册表） | `list_papers`、`get_paper_details`、`search_papers_by_metadata`、`update_paper_metadata`、`delete_paper`、`reindex_paper` | 可用，但与上一组**功能重叠** |

关键结论：**同一个 Agent 挂载了操作两套不同数据库的工具**。模型可能用 `import_paper_pdf` 写入 v1 库，再用 `list_papers` 从 v2 库读取，得到"导入成功但查不到"的现象。

### 3.5 SQLite 数据库

【已核验】直接读取库文件：

| 库文件 | 表 | 行数 | Schema 要点 |
|---|---|---|---|
| `paper_registry.sqlite` | `papers` | **0** | 旧版：`source_path`、`tags(JSON)`、`status` |
| `paper_registry_v2.sqlite` | `papers` | **1** | 新版：`file_path`、`total_pages`、`index_status`、`keywords(纯文本)` |
| `agent_memory.sqlite` | `checkpoints` / `writes` / `long_term_memory` | 16 / 22 / **0** | LangGraph 检查点与长期记忆共用一库 |
| `paperflow_checkpoints.sqlite` | （LangGraph 检查点） | 176 KB | 与 `agent_memory.sqlite` 里的 checkpoints **重复职责** |

**问题（严重）**：
1. **两套 `papers` 表结构不兼容**，靠"换一个文件名"规避冲突（`paper_registry.py:11-13` 的注释明确写了这一点）。这是**绕过问题而非解决问题**：两条管线永久分裂，且 v1 库当前是空的（0 行），说明旧管线实际上已被弃用却仍在被工具引用。
2. **没有 `parsed_content` / `analysis` / `tags` 的结构化存储**（v2）。目标步骤 7/8/9 的产出无落地表。
3. **无 `runs` / `job` 表**，无法追踪一次采集任务的进度与失败重试；`index_status` 只有 `pending/processing/indexed/failed` 四态，且 `processing` 状态无超时恢复机制——进程中断后记录永久卡在 `processing`。
4. `papers` 表的 `paper_id` 生成规则两套不一致：`P-{hash[:12]}`（v2）vs `paper_{hash[:16]}`（v1）。
5. `keywords` 在 v2 是纯文本、v1 是 JSON 字符串；`list_papers` 用 `LIKE '%kw%'` 匹配（`paper_registry.py:166-170`），会误命中 `transformer` ↔ `transformers`。

### 3.6 Chroma 向量数据库

【已核验】直接查 `data/chroma/chroma.sqlite3`：

- Collection 数量：**1 个**（`paperflow_papers`），被三处代码共享。
- 向量总数：**175**。
- 元数据键组合只有两种：

| 键集合 | 条数 | 来源 |
|---|---|---|
| `{chroma:document, chunk_index, file_path, page, source, total_pages}` | **122** | 旧管线（`rag/ingest.py` 或 `rag/library_manager`） |
| 上述 + `paper_id` | **53** | 新管线（`paper_ingestion_service`） |

**问题（严重）**：
1. **122 条向量没有 `paper_id`**。而 `delete_paper`、`reindex_paper`、`reindex_knowledge_paper` 全部用 `where={"paper_id": ...}` 删除（`paper_management_service.py:77`、`library_manager.py:252`）。这意味着**这 122 条向量永远删不掉、也永远无法按论文隔离检索**——是纯粹的孤儿数据。
2. 同一篇 `Attention is All you Need.pdf` 的内容在同一 collection 里存在**两套 ID 方案**的分块（96 条中 53 条带 `paper_id`），即**同一内容重复入库**。
3. 三套 chunk 大小/重叠参数不一致：`800/150`（服务层）、`800/150`（library_manager）、`1000/200`（`rag/splitter.py`）。检索质量因此不可控。
4. `id` 生成规则三套：sha256(paper_id+page+idx+text)、`paper_xxx_hash_pN_cM`、sha256(source+page+idx+content)。
5. 模块级**全局实例化**：`library_manager.py:34-42`、`vector_store.py:16-19` 在 import 时就构造 embeddings 与 Chroma 连接；`paper_tools.py` import 时即触发这些副作用。测试与离线环境无法导入。

### 3.7 PDF 导入与管理

**三套并行的 PDF 解析实现**：

| 位置 | 行数 | 元数据提取 | 页码保留 | 空页处理 |
|---|---|---|---|---|
| `app/services/paper_ingestion_service.py:139` `_read_pdf` | 18 | 有（正则+PDF meta） | 有 | 保留空页 |
| `app/rag/library_manager.py:75` `extract_pdf` | 21 | 仅 PDF meta | 有 | **跳过空页** |
| `app/rag/pdf_loader.py:4` `load_pdf` | 28 | 无 | 有 | 跳过空页 |

**问题**：
1. 三份重复逻辑，chunk 元数据字段不一致（只有第一份写 `paper_id` 与 `file_path`）。
2. 元数据提取质量**实测不可靠**：`Attention is All you Need.pdf` 被登记为 **`year = 2014`**（数据库实测），而该论文实际发表于 **NeurIPS 2017**。原因是 `_extract_metadata` 优先取 PDF `creationDate`、退化时取"正文前 5000 字符中第一个 19xx/20xx 数字"（`paper_ingestion_service.py:110-127`），而该文正文含 "WMT 2014"——**这是"猜年份"而非"查年份"**。
3. 无 OCR 分支（扫描版直接失败，`paper_ingestion_service.py:271-274` 有清晰报错，属正确处理）、无版面还原（双栏论文的阅读顺序、表格、公式均未处理）、无参考文献/章节切分。
4. "管理"能力（删除/重建索引）只清理 `papers` 表与按 `paper_id` 过滤的向量，**不删除 `data/papers/` 下的 PDF 文件**，也无删除审计。

### 3.8 RAG 模块

**这是全项目质量最高的模块**（`app/rag/`，约 900 行）：

- `retriever.py`：Top-K + 相关度阈值过滤，丢弃低分证据。
- `retriever.py:65` `assign_evidence_ids`：为每轮检索分配 `E1/E2` 编号。
- `qa_prompt.py`：强约束提示词（只能依据 Evidence、必须给逐字 quote、不足则 `answerable=false`）。
- `citation_validator.py`：**真正的亮点**——
  - Claim 必须有内容、必须有 `evidence_ids`、必须有 `quotes`；
  - `evidence_id` 必须在本次证据集内；
  - **`quote` 必须是证据原文的子串**（`quote not in source_text` 即判失败）→ 这是**可机器验证的反幻觉机制**，而非"提示模型别编"；
  - `answerable` 由"存在通过校验的 Claim"推导，**不采信模型自报的 `answerable`**（`citation_validator.py:101`）。
- `qa_chain.py`：校验失败 → 带失败原因修复一次 → 仍失败则**安全降级为拒答**（`qa_chain.py:156-190`）。

**局限**：
1. 检索是纯向量、单轮、无 rerank、无多查询扩展、无 BM25 混合。对术语/公式/数字类问题召回偏弱。
2. **无跨论文比较能力**：一次回答的所有证据可来自不同论文，但输出结构里**没有"论文"这一维度**，无法产出"论文 A 与 B 在方法上的对比"。
3. 检索作用域只能是"整个 collection"，无法限定到某一篇或某几篇（因为 122 条向量根本没有 `paper_id`，无法 filter）。
4. `score_threshold=0.35` 是魔法数字，与 Chroma 的 L2→relevance 转换耦合，换 embedding 模型即失效。

### 3.9 多论文比较模块

**不存在**（【已核验】全库检索 `compare|对比|比较` 零命中）。RAG 回答结构也不支持多论文对照。这是目标的**下游扩展功能**，当前缺失不构成主线阻塞。

### 3.10 长期记忆模块

实现完整度尚可：`store.py`（SQLite 表 + 迁移兼容）、`embedding.py`（nomic-embed + 余弦）、`manager.py`（检索打分、相似度阈值、add/update/skip 三动作决策、防模型编造 ID、禁止存密钥）。

**但注入环节是断的**（【已核验】）：

```
memory_retrieve_node  →  写入 state["memory_context"]  ✔
                                 │
agent_node            →  llm_with_tools.invoke(state["messages"])  ✘  从不读取 memory_context
```

`grep memory_context` 全库只有 3 处：写入 2 处、State 声明 1 处，**0 处读取**。也就是说：**每轮对话都花一次 embedding + 一次全表扫描去检索记忆，检索结果从未进入提示词，纯属空转。**

其他问题：
- `long_term_memory` 表实测 **0 行**——该能力从未被真实使用过。
- 检索是**全表线性扫描 + 逐条余弦**（`manager.py:37-80`），记忆量上到千级即明显变慢；同时会在检索路径里**写库**（为旧记忆补存向量），读操作带写副作用。
- 记忆提取在 `memory_save` 节点**每轮都调用一次 LLM**，与主线目标无关，属额外推理成本。

---

## 4. 目标主线完成度评分

| # | 目标步骤 | 状态 | 现有实现 | 主要缺口 |
|---|---|---|---|---|
| 1 | 按主题搜索论文 | **缺失** | 无 | `app/collectors/` 空；无 arXiv/OpenAlex/Crossref/S2 任何调用 |
| 2 | 元数据获取与统一格式 | **部分** | `_extract_metadata` + `papers` 表 | 来源是 PDF 内嵌信息（非权威源），year 实测错误；无 DOI/arXiv ID 字段 |
| 3 | 自动去重与筛选 | **部分** | 文件 SHA256 去重 | 仅"同一文件"去重；无 DOI/标题/作者级去重；无任何"筛选"（相关性/年份/期刊/被引） |
| 4 | 合法开放获取 PDF | **缺失** | 无 | 无 Unpaywall/OA 状态判断/许可校验 |
| 5 | 下载并保存 | **缺失** | 仅约定 `data/papers/` | 无下载器、无重试、无断点、无命名规范 |
| 6 | PDF 解析提取内容 | **完整（基础版）** | 3 套 PyMuPDF 实现 | 无 OCR、无版面/公式/表格处理、无章节结构、结果不单独落盘 |
| 7 | Qwen 结构化分析 | **部分** | 3 处"标题+摘要"分析 | 不用全文；非结构化输出；不落库；3 处重复 |
| 8 | 自动分类与标签 | **部分（近乎缺失）** | `classify_paper_node`（有 typo、不落库）；`category` 靠 CLI 手填 | 无标签体系；无多标签；分类结果不持久化且丢失 |
| 9 | 存入本地文献库 | **部分** | v2 registry + Chroma | 双库冲突；分析结果无表；122 条向量为孤儿 |

> 统计：**完整 1 / 部分 5 / 缺失 3**。

---

## 5. 已确认缺陷清单（不影响主线判断，但必须先修）

### 5.1 P0：运行时必崩（2 处，同一个根因）

`app/tools/paper_tools.py` 中**导入名与 `@tool` 定义名撞车**：

| 名称 | 导入位置 | 被 `@tool` 重新绑定位置 | 受害者 |
|---|---|---|---|
| `list_papers` | `:16`（来自 `app.rag.registry`） | `:279` | `list_knowledge_papers`（`:189` 调用它） |
| `update_paper_metadata` | `:15`（来自 `app.rag.registry`） | `:352` | `update_paper_tags`（`:265` 调用它） |

Python 在**调用时**解析模块全局名，此时 `list_papers` / `update_paper_metadata` 已被 `@tool` 装饰为 `StructuredTool` 实例。`StructuredTool.__call__` 的签名是 `(tool_input, ...)`，因此 `list_papers(keyword=..., category=...)` **必然抛 `TypeError`**。
→ 结论：**`list_knowledge_papers` 与 `update_paper_tags` 两个工具，只要被 Agent 调用就一定失败**（【静态推断】，确定性推理，与 langchain 版本无关）。

### 5.2 P0：状态键名拼写错误

`app/graph/nodes.py:111` 返回 `{"research_fild": result}`，`state.py:9` 定义为 `research_field`。
→ 分类结果写入一个不存在的键，`generate_report_node`（`:127`）与 `human_review_node`（`:195`）读到的 `research_field` 恒为空字符串。

### 5.3 P1：孤儿向量无法清理

见 §3.6。`delete_paper` / `reindex_paper` 按 `paper_id` 过滤删除，122 条无 `paper_id` 的向量永久残留；同一文档被重复入库。

### 5.4 P1：记忆检索空转

见 §3.10。检索成本已付，收益为零。

### 5.5 P2：工程健康

| 问题 | 证据 |
|---|---|
| 无 `requirements.txt` / `pyproject.toml`，环境不可复现 | 根目录无依赖文件 |
| 无 `.env` / 配置层，模型名硬编码 9 处（`qwen3:4b` ×4、`nomic-embed-text` ×5）、base_url 1 处 | `grep -rn "qwen3:4b\|nomic-embed-text"` |
| 无测试（`tests/` 空），但存在 `test_retrieval.py` 这种"手敲输入的脚本"冒充测试 | `app/rag/test_retrieval.py` |
| 无日志，全靠 `print`；无统一异常包装 | 全库 |
| `library_manager.py` 重复 `from pathlib import Path`（`:2` 与 `:8`） | 【已核验】 |
| `library_manager.py:340` 用 `__import__("sqlite3")` 内联绕过 registry 层直接写库 | 【已核验】 |
| 文件名拼写错误：`inspect_memoty.py` | 【已核验】 |

---

## 6. 审计结论

1. **方向偏了，但不是白做。** 项目把大量精力投在"论文进来之后"（RAG 问答、引用校验、记忆、Agent 工具），而**"论文怎么自动进来"这一步是空的**。这与本次任务定义的主线（搜索→获取→下载→解析→分析→归档）**次序是反的**。
2. **最严重的不是缺功能，是数据地基分裂。** 两套 registry、两套 ID、两套 chunk 参数共享一个向量库，导致 122/175 条向量不可管理。**在此之上继续加功能，只会把分裂复制到新模块。**
3. **LangGraph 用得"不缺"，但用错了地方。** 图 1 的并行+重试+人工中断结构是对的，但接的是硬编码 demo；图 2 是聊天循环，不承载主线。**不需要为了 LangGraph 而把 9 个步骤硬塞成 9 个节点**——真正需要图的地方只有"失败可重试、状态可恢复"的少数环节。
4. **真正值得保留并作为地基的资产**：`app/rag/` 的证据-引用-校验闭环（可复用于"分析结果的证据溯源"）、SQLite 注册表的基本 CRUD、PyMuPDF 解析能力、Ollama/Qwen 调用封装。

**下一步不写代码，等待确认 `MODULE_MAPPING.md` / `DEVELOPMENT_GAPS.md` / `UPDATED_ROADMAP.md` 中的处置方案。**
