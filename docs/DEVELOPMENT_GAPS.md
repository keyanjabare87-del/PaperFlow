# DEVELOPMENT_GAPS.md — 缺失功能、重复功能与设计问题

> 配套：`PROJECT_AUDIT.md`（现状）、`MODULE_MAPPING.md`（映射）、`UPDATED_ROADMAP.md`（顺序）
> **本文仅诊断，不含任何已实施的修改。** 每条均给出：现象 → 根因 → 影响 → 处置建议。

严重度定义：
- **P0 阻断主线**：不解决则主线任一步无法稳定运行。
- **P1 主线质量**：能跑但结果不可信/不可维护。
- **P2 工程健康**：不影响功能，影响长期演进。
- **P3 下游扩展**：非主线必需。

---

## A. 缺失功能（Missing）

### A-1【P0】论文搜索与数据源接入 完全缺失

- **现象**：`app/collectors/` 为空目录；全库检索 `arxiv|openalex|crossref|unpaywall|semantic scholar|httpx|requests.get` 仅命中一处正则字符串（`paper_ingestion_service.py:84`），无任何对外请求代码。
- **根因**：开发顺序从"处理已下载的 PDF"开始，跳过了入口环节。
- **影响**：主线第 1 步即断链，Agent 无法"根据主题找论文"，只能等用户手动给路径。
- **处置建议**：新建 `app/collectors/`，最小实现 `sources/arxiv.py` 与 `sources/openalex.py` 两个客户端，统一输出 `PaperMeta`（建议字段：`paper_id/title/authors/year/venue/doi/arxiv_id/abstract/oa_status/oa_url/license/metadata_source`）。arXiv 提供 Atom API（无需 key），OpenAlex 提供 REST + DOI/引用数/venue。只接 **1~2 个源**，不做多源聚合框架。

### A-2【P0】开放获取 PDF 合法获取链路 缺失

- **现象**：无 OA 判定、无 `Unpaywall`、无许可证字段。
- **影响**：第 4 步无实现；若强行抓 PDF，存在**合规风险**与大量失败下载。
- **处置建议**：`oa_resolver` 只做三件事：① 查 OpenAlex/Unpaywall 的 `is_oa` 与 `oa_url`；② 优先 `arxiv_id` 拼 `pdf` 直链；③ 记录 `license` 与 `oa_status` 字段。**不实现任何绕过付费墙的手段**（与"合法开放获取"目标一致）。

### A-3【P0】下载器与文件管理 缺失

- **现象**：`data/papers/` 仅 2 个手工放入的 PDF；无下载、无校验、无命名规范、无失败重试。
- **影响**：第 5 步缺失；即便拿到 URL 也无法可靠落盘；重复下载与半截文件无法识别。
- **处置建议**：`downloader`：`GET → 校验 Content-Type/大小 → 落临时文件 → PyMuPDF 试开 → 原子改名 → data/papers/{paper_id}.pdf`；失败重试 2 次并记录 `download_status`。

### A-4【P0】"筛选"能力不存在

- **现象**：目标第 3 步要求"去重、筛选"，现有只有 `file_hash` 去重；无相关性、年份、venue、被引、语言、OA 状态的任何过滤。
- **影响**：搜索结果全量入库，文献库迅速被噪声污染，"自动化学术管理"退化为"自动堆积"。
- **处置建议**：定义**可解释的规则集**（非 LLM 打分）：年份区间、是否 OA 且可下载、来源等级（arXiv/顶会/期刊）、主题关键词命中、引用数下限。规则集中写在一个模块，参数进配置。

### A-5【P1】分析结果与解析结果 无持久化载体

- **现象**（【已核验】）：
  - `papers` 表（v1/v2 均）**没有任何 analysis / summary / sections 字段**；
  - `data/parsed/` 为空目录——解析出的 53 个 chunk 从未单独落盘，只进向量库；
  - `data/notes/` 仅 1 个 397 字符的自由格式 md，是概括性笔记而非单篇论文分析。
- **影响**：目标第 9 步"论文及分析结果保存到本地文献库"**无表可存**。所有 LLM 分析产出在进程结束后即丢失（仅存在于 demo 的 `final_report` 字符串里）。
- **处置建议**：新增 `paper_sections`（章节/页码/文本或引用路径）与 `paper_analysis`（结构化字段 + 原文证据引用 + 模型/提示词版本）。**不改动现有 `papers` 表列**，只新增表（符合"不擅自改库结构"约束的最小代价方案）。

### A-6【P1】自动分类与标签体系 基本缺失

- **现象**：`classify_paper_node` 存在但①键名 typo 导致结果丢失（`nodes.py:111`）；②不落库；③无标签体系，`tags` 字段只存在于已弃用的 v1 表；`category` 靠 `run_ingestion.py --category` 人工传入。
- **影响**：第 8 步形同虚设；文献库无法按研究方向组织。
- **处置建议**：分类输出必须**受控词表**（预定义一级/二级领域枚举），而非自由生成；标签走"模型生成 + 规范化 + 落表"。分类枚举与标签规范化规则应可版本化。

### A-7【P2】多论文比较 不存在

- **现象**：全库检索 `compare|对比|比较` 零命中；RAG 输出结构无"论文"维度。
- **影响**：属任务书明确的下游扩展，**当前不构成主线阻塞**。
- **处置建议**：**本阶段不做**。仅做前瞻性约束：未来若要做，依赖 A-5 的结构化分析结果，因此 A-5 的表设计要预留"可比字段"。

---

## B. 重复功能（Duplication）

### B-1【P0】两套论文注册表 + 两个数据库

| 项 | v1 `app/rag/registry.py` | v2 `data/database/paper_registry.py` |
|---|---|---|
| 库文件 | `paper_registry.sqlite` | `paper_registry_v2.sqlite` |
| 实测行数 | **0** | **1** |
| 路径字段 | `source_path` | `file_path` |
| 标签字段 | `tags`(JSON) | 无（仅 `keywords` 文本） |
| 状态字段 | `status` | `index_status`（4 态枚举） |
| ID 规则 | `paper_{hash16}` | `P-{hash12}` |

- **根因**：v2 遇到列冲突时**选择换库文件名规避**（`paper_registry.py:11-13` 注释自陈），而非迁移统一。
- **影响**：① 工具层同时挂载两套 CRUD（`paper_tools.py` 导入 v1 + 调用 v2 service），Agent 可能写 A 库读 B 库；② 任何新功能必须决定"接哪套"，分裂持续复制。
- **处置建议**：**v2 为唯一主表**。v1 库实测 0 行，可保留文件不动、代码层停止引用并标记 deprecated（不删文件，符合审计约束）。

### B-2【P0】三套 PDF 解析 + 三套切块参数

| 实现 | 位置 | chunk | 空页 | `paper_id` |
|---|---|---|---|---|
| A | `paper_ingestion_service._read_pdf` / `_build_chunks` | 800/150 | 保留 | 写入 |
| B | `rag/library_manager.extract_pdf` / `build_documents` | 800/150 | 丢弃 | 写入 |
| C | `rag/pdf_loader.load_pdf` + `rag/splitter` | 1000/200 | 丢弃 | **不写入** |

- **影响**：C 路径产生的 **122 条向量没有 `paper_id`**（实测），成为不可删除、不可按论文过滤的孤儿数据；同时 chunk 参数不一致导致检索分数不可比。
- **处置建议**：合并为 `app/parser/` 单一实现（以 A 为准，因其保留空页与完整元数据）；`paper_id` 改为**必需字段**；为存量 122 条孤儿向量设计一次性清理/回填脚本（**执行前单独确认**）。

### B-3【P1】三处"论文分析"实现

| 位置 | 输入 | 被调用 | 落库 |
|---|---|---|---|
| `analysis/paper_analyzer.py` | title+abstract | **否（孤儿）** | 否 |
| `graph/nodes.analyze_paper_node` | title+abstract | 仅 demo | 否 |
| `prompts/paper_analysis.txt`（模板） | — | 被上两者复用 | — |

- **影响**：同一能力三份代码，改一处不影响另一处；且**都不读全文**（见 D-2）。
- **处置建议**：保留 `prompts/paper_analysis.txt` 作为**唯一提示词资产**（内容质量尚可，已含"不得编造/未说明则标注"约束）；执行层重写为单一类，`paper_analyzer.py` 的孤儿状态在此过程中自然消解。

### B-4【P1】工具层功能重叠（同名能力两份）

| 能力 | v1 工具 | v2 工具 |
|---|---|---|
| 列出论文 | `list_knowledge_papers` | `list_papers` |
| 按条件检索 | `list_knowledge_papers` | `search_papers_by_metadata` |
| 改元数据 | `update_paper_tags` | `update_paper_metadata` |
| 重建索引 | `reindex_knowledge_paper` | `reindex_paper` |
| 删除 | `delete_knowledge_paper` | `delete_paper` |

- **影响**：16 个工具中 10 个属于论文库管理且**成对重复**；模型在工具选择上不稳定，行为不可复现（同一问题可能走不同库）。
- **处置建议**：主线只暴露**最小工具集**（搜索、导入、查询、删除、重建索引），成对合并为一套。

### B-5【P2】三处向量库实例 + 三套 ID 规则

- `library_manager.py:34`（模块级）、`vector_store.py:21`（函数内）、`paper_ingestion_service.py:32`（实例级），写同一 collection `paperflow_papers`。
- ID 规则：`sha256(paper_id+page+idx+text)`、`paper_{hash16}_p{page}_c{idx}`、`sha256(source+page+idx+content)`。
- **影响**：同内容因 ID 不同而**重复入库**（实测 Attention 一文在同一 collection 存在两套 ID 的分块）。
- **处置建议**：单一 `vector_store` 模块 + 单一 ID 规则（建议 `sha256(paper_id|page|chunk_index)`，**不含正文**，这样正文修正后可覆盖）。

---

## C. 设计问题（Design）

### C-1【P0】单一 Chroma collection 混装两套元数据

- **现象**（【已核验】实测 175 条向量）：
  - `{document, chunk_index, file_path, page, source, total_pages}` → **122 条**
  - 上述 + `paper_id` → **53 条**
- **影响**：`delete_paper` / `reindex_paper` 均按 `where={"paper_id": ...}` 删除（`paper_management_service.py:77`、`library_manager.py:252`）→ **122 条永久无法删除**；检索也无法限定到单篇论文。
- **处置建议**：① 短期：`paper_id` 设为写入时硬校验（缺失即抛错）；② 中期：清理/回填存量孤儿向量（需单独确认后执行）；③ 长期：元数据 schema 单一来源定义（TypedDict/dataclass），写入前校验。

### C-2【P0】分析不读全文，与目标步骤 6→7 断裂

- **现象**：三处分析实现的输入均为 `title` + `abstract`（`nodes.py:29-32`、`paper_analyzer.py:24-27`），而 PDF 已解析出 53 个 chunk、11 页。
- **影响**：目标"⑥解析内容 → ⑦用 Qwen 结构化分析"实际上**从未串起来**；基于摘要的分析无法给出方法细节、数据集、实验设置、局限性——这些正是科研阅读的核心。
- **处置建议**：分析输入改为"解析后的结构化全文"（章节切分 + 关键段落选取），并受上下文长度约束：优先 摘要 + 引言 + 方法 + 实验设置 + 结论，对超长论文按章节分段汇总（map-reduce），**而不是简单截断**。

### C-3【P0】长期记忆"检索了但不用"（空转）

- **现象**（【已核验】）：`memory_context` 全库仅 3 处出现——2 处写入（`agent_nodes.py:39,46`）、1 处 State 声明（`agent_workflow.py:23`），**0 处读取**；`agent_node` 直接 `llm_with_tools.invoke(state["messages"])`。
- **影响**：每轮对话付出"1 次 embedding + 全表线性扫描 +（旧记忆）写库"的成本，收益为零；`long_term_memory` 表实测 0 行，说明从未真正沉淀。
- **处置建议**：二选一，**不要维持现状**：① 接通注入（构造 System 消息承载记忆）；② 从默认启动路径摘除，标 `experimental`。**主线优先 → 建议 ②**。

### C-4【P1】LangGraph 用法与主线错位

- **现象**：图 1（分析图）结构合理但输入硬编码；图 2（Agent 图）是聊天循环。**9 个主线步骤无一在图内编排。**
- **影响**：LangGraph 的"检查点/中断/重试"价值未作用于主线；同时 `paperflow_checkpoints.sqlite` 与 `agent_memory.sqlite` 都存 checkpoints，职责重叠。
- **处置建议**：**不追求"全流程一个图"**。仅在"解析→分析→分类→落库"这段（有失败重试与人工复核需求）用一张图，节点数控制在 5~6；采集与下载用普通函数 + 任务记录表，不建图。

### C-5【P1】错误处理与状态机不完整

- **现象**：`index_status` 有 `processing` 态但无超时回收；`ingest_pdf` 失败时回滚向量并置 `failed`（`paper_ingestion_service.py:336-361`，做得不错），但 `reindex_paper` 先删旧向量再重建（`paper_management_service.py:116-143`），**中途失败则新旧皆失**。
- **影响**：进程崩溃后记录永久 `processing`；重建索引失败会导致论文"数据消失"。
- **处置建议**：重建改为"新向量写入成功后再删旧向量"（`library_manager.update_pdf` 已是此思路，应统一）；增加 `started_at`，超时后可重入。

### C-6【P1】配置硬编码，无配置层

- **现象**：`qwen3:4b` ×4（`agent_nodes.py:17`、`llm/client.py:6`、`memory/manager.py:25`、`rag/qa_chain.py:24`）；`nomic-embed-text` ×5；`base_url` 1 处；chunk 参数 3 套；路径常量散落。
- **影响**：切换模型（如改用 Qwen API、换 embedding）需改 9 处；不同 embedding 模型与已有 175 条向量**不兼容且无法察觉**（向量库无模型维度标记）。
- **处置建议**：单一 `config.py`（读 `.env`）；**在 Chroma collection 元数据里记录 embedding 模型名与维度**，不一致时拒绝检索而非静默返回垃圾结果。

### C-7【P2】工具层职责过重

- **现象**：`paper_tools.py` 441 行，同时承担 工具定义 / 业务流程 / 输出字符串格式化 / 路径常量 / 服务调用。
- **影响**：任何业务改动都要改工具层；工具输出格式与业务逻辑耦合，无法复用。
- **处置建议**：工具层只做"参数校验 + 调用 service + 返回结构化结果"，格式化下沉到展示层。

### C-8【P2】包结构不规范

- **现象**：`app/`、`app/graph/`、`app/llm/`、`app/tools/`、`app/analysis/` 缺 `__init__.py`（依赖 PEP 420）；14 个文件用 `sys.path.insert` 自救。
- **影响**：导入行为依赖"从哪个目录启动"，在不同 cwd 下表现不同——这是本机难以复现运行的原因之一。
- **处置建议**：补齐 `__init__.py`，以 `python -m app.graph.run_pipeline` 方式运行，移除全部 `sys.path` hack。

---

## D. 已确认 Bug（Confirmed Defects）

> 与 A/B/C 不同，以下为**确定的代码缺陷**，可在不改变架构的前提下独立修复。
> 因环境缺依赖未能实跑，标注【静态推断】者为语言语义层面的确定性推理。

### D-1【P0】工具名与导入名撞车 → 2 个工具必崩

| 名 | 导入 | 被 `@tool` 重绑定 | 受害者 |
|---|---|---|---|
| `list_papers` | `paper_tools.py:16` | `:279` | `list_knowledge_papers`（`:189` 调用） |
| `update_paper_metadata` | `:15` | `:352` | `update_paper_tags`（`:265` 调用） |

- **机理**：Python 模块全局名在**调用时**解析，此时名字已是 `StructuredTool` 实例；其 `__call__` 签名为 `(tool_input, ...)`，无法接受 `keyword=`/`paper_id=` 等关键字参数 → `TypeError`。（【静态推断】，与 langchain 版本无关）
- **修复方向**：改名（如 `_registry_list_papers` 别名导入）或统一工具实现。

### D-2【P0】状态键 typo → 分类结果永久丢失

- `nodes.py:111` 返回 `{"research_fild": ...}`；`state.py:9` 定义 `research_field`。
- **影响**：报告"研究领域"章节恒空；`human_review` 展示恒空。
- **修复方向**：改为 `research_field`（一字之差）。

### D-3【P1】年份抽取"猜"而非"查" → 元数据错误

- **证据**（数据库实测）：`P-d87d482d5ae7`（Attention is All you Need）`year = 2014`，实际为 **NeurIPS 2017**。
- **根因**：`_extract_metadata` 取 PDF `creationDate`，退化时取正文前 5000 字符中**第一个** 19xx/20xx 数字（`paper_ingestion_service.py:110-127`）——而正文含 "WMT 2014" 数据集名。
- **影响**：年份是文献库最基础的检索维度，错一年即错一片；同类错误会在所有含数据集年份的论文上重现。
- **修复方向**：年份/作者/标题**必须来自权威 API**（arXiv/Crossref/OpenAlex），PDF 内嵌信息仅作交叉校验；不一致时以 API 为准并记录 `metadata_source`。

### D-4【P1】`keywords` 用 `LIKE` 匹配 → 语义误命中

- `paper_registry.py:166-170`：`keywords LIKE '%kw%'`。
- **影响**：`transformer` 命中 `transformers`；`GAN` 命中 `organ`。检索精度不可控。
- **修复方向**：规范化分词存储（多值表或分隔符 + 精确匹配）。

### D-5【P2】工程质量缺陷集合

| 缺陷 | 证据 |
|---|---|
| 文件名拼写错误 `inspect_memoty.py` | 【已核验】 |
| `library_manager.py:2` 与 `:8` 重复 `from pathlib import Path` | 【已核验】 |
| `library_manager.py:340` 用 `__import__("sqlite3")` 绕过 registry 层直写库 | 【已核验】 |
| 模块级副作用：import 即建 embeddings/Chroma 连接（`library_manager.py:34`、`vector_store.py:16`） | 【已核验】，导致测试无法离线导入 |
| 无依赖清单、无 `.env`、无日志、无测试 | 根目录 / `tests/` 空 |
| `test_retrieval.py` 是"手敲输入"的脚本，不是自动化测试 | 【已核验】 |

---

## E. 汇总：优先级矩阵

| 优先级 | 条目 | 数量 |
|---|---|---|
| **P0 阻断主线** | A-1 搜索、A-2 OA 获取、A-3 下载、A-4 筛选、B-1 双注册表、B-2 三套解析、C-1 向量元数据、C-2 分析不读全文、C-3 记忆空转、D-1 工具撞名、D-2 键名 typo | 11 |
| **P1 主线质量** | A-5 分析无载体、A-6 分类标签、B-3 三套分析、B-4 工具重复、C-4 图错位、C-5 状态机、C-6 配置硬编码、D-3 年份、D-4 关键词匹配 | 9 |
| **P2 工程健康** | A-7 多论文比较（本阶段不做）、B-5 向量实例、C-7 工具职责、C-8 包结构、D-5 工程缺陷集 | 5 |

### 一句话收敛

> **先修 C-1/B-1/B-2（数据地基），再补 A-1~A-4（入口），然后做 C-2/A-5/A-6（分析闭环），最后才谈 C-4（编排）与下游扩展。**
> 顺序反了，新功能会直接复制已有的分裂。

---

## F. 明确不做（Out of Scope，避免范围蔓延）

- 不重写 RAG / 引用校验（现有实现质量达标，仅需适配统一 `paper_id`）。
- 不引入新的图数据库、消息队列、Web 框架、前端。
- 不实现付费文献获取、不绕过任何访问控制。
- 不实现多用户/权限/云同步。
- 不微调模型、不做本地训练。
- 不在本阶段实现多论文比较（A-7）。
- 不为"凑满 9 步"而给 LangGraph 加节点。
