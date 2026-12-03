# PaperFlow 最终架构（阶段 8）

- 版本：阶段 8 交付版
- 日期：2026-12-02
- 范围：`app/` 全部 13 个业务包 + `data/database/` + 配置文件 + 运行入口
- 说明：本文描述**代码实际结构**，不是理想设计。遗留栈、双库、双工具族都如实标注。

---

## 一、系统定位

PaperFlow 是一个**本地优先的论文工作流系统**：

```
检索候选 → 去重/筛选 → 下载 PDF → 解析结构 → LLM 结构化抽取
        → 自动分类/打标 → 入库 → 语义检索 / 证据问答 / 多论文比较
```

设计约束（决定了架构形态）：

1. **本地模型**：Ollama + qwen3:4b，不依赖云端 API；所有提示词与模型版本可追溯。
2. **证据可核验**：每条"事实"必须带原文引文与页码，能回到 PDF 比对。
3. **单机单库**：SQLite + 本地 Chroma，不引入服务端组件；便于个人使用与复现。
4. **失败隔离**：单篇论文/单个数据源失败不阻断整批，结果里如实记录失败原因。
5. **不猜**：元数据缺失记 `None`，分类不在体系内进待确认，链接不明确不下载。

非目标：多人协作、高并发服务、云端多租户、自动投稿/爬取付费墙。

---

## 二、架构总览

```
┌──────────────────────────────────────────────────────────────────────────┐
│ 入口层  app/*/run_*.py（argparse CLI）                                     │
│  search / download / analysis / classification / library / assist /       │
│  workflow / eval / ingestion                                              │
└───────────────┬──────────────────────────────────────────────────────────┘
                │ 只做参数解析、调用 service、渲染输出
┌───────────────▼──────────────────────────────────────────────────────────┐
│ 编排层                                                                    │
│  app/workflow/   LangGraph 8 节点（主链路，带断点/人工确认/入库闸门）       │
│  app/assist/     深度阅读、证据问答、多论文比较、研究方向（读库为主）       │
│  app/eval/       指标评测（gold + harness，隔离运行）                      │
└───────────────┬──────────────────────────────────────────────────────────┘
                │
┌───────────────▼──────────────────────────────────────────────────────────┐
│ 业务服务层                                                                │
│  discovery（检索/去重）  download（下载/校验）  analysis（解析/抽取/核验）  │
│  classification（分类/标签）  library（检索/管理/一致性）                   │
│  services（入库编排/论文管理）                                             │
└───────────────┬──────────────────────────────────────────────────────────┘
                │
┌───────────────▼──────────────────────────────────────────────────────────┐
│ 基础设施层                                                                │
│  app/llm/client.py（Ollama 唯一出口）                                     │
│  data/database/paper_registry.py（papers 表 + 连接管理）                   │
│  SQLite（5 张表）  Chroma（paperflow_papers）  PyMuPDF  requests/urllib    │
└──────────────────────────────────────────────────────────────────────────┘

遗留栈（仍可运行，不在主链路）：
  app/graph/   早期单篇分析图（analyze→quality→classify→report）
  app/rag/     早期 RAG（v1 registry + qa_chain + library_manager）
  app/memory/  长期记忆（0 行，主链路未接）
```

---

## 三、包结构与职责

| 包 | 职责 | 关键类/函数 | 依赖 |
|---|---|---|---|
| `app/discovery` | 四源检索、元数据统一、去重、候选保存 | `SearchService`、`Deduplicator`、`PaperMetadata`、`HttpClient` | requests/urllib |
| `app/download` | PDF 下载状态机、校验、目录布局、并发 | `DownloadService`、`PdfDownloader`、`validate_pdf`、`DownloadManager` | registry |
| `app/analysis` | PDF 解析（章节/参考文献/OCR 标记）、LLM 结构化抽取、证据核验 | `parse_pdf`、`PaperAnalyzer`、`AnalysisService`、`verify_evidence` | llm、rag.pdf_loader |
| `app/classification` | 体系约束分类、受控标签、人工修正、待审队列 | `Taxonomy`、`PaperClassifier`、`TagGenerator`、`ClassificationStore` | analysis.store |
| `app/library` | 12 类筛选、语义/混合检索、增删改查、一致性体检 | `LibraryService`、`LibraryQuery`、`ChromaVectorIndex`、`PathIndex` | registry、stores、chroma |
| `app/assist` | 深度阅读、证据问答、多论文比较、研究空白 | `QAService`、`DeepReader`、`Comparer`、`ResearchAssistant`、`validate_claims` | analysis、rag |
| `app/workflow` | 8 节点 LangGraph 主链路、意图解析、断点恢复 | `build_workflow_graph`、`build_nodes`、`WorkflowConfig` | 上述全部 |
| `app/services` | 单篇入库编排、论文管理门面 | `PaperIngestionService`、`PaperManagementService` | registry、chroma |
| `app/tools` | Agent 工具注册（15 个） | `@tool` 函数 | 新旧两套栈（见 §九） |
| `app/eval` | 指标评测、gold 数据 | `run_all`、`evaluate_*`、`gold.py` | 全部模块（只读） |
| `app/graph` | **遗留**：早期单篇分析图 | `build_paper_graph`、`PaperState` | llm、rag |
| `app/rag` | **遗留**：早期 RAG 管线 | `qa_chain`、`library_manager`、`registry` | chroma、llm |
| `app/memory` | **遗留**：长期记忆 | `manager`、`store`、`embedding` | llm、sqlite |

---

## 四、主链路数据流

### 4.1 检索（discovery）

```
SearchQuery(topic, year_from, limit, sources)
  → 每个源一个 client（arxiv/openalex/crossref/semantic_scholar）
  → 各自归一化为 PaperMetadata（None 表示未知，不填空串）
  → Deduplicator：
       DOI 相同 → 合并
       arXiv ID 相同（忽略版本）→ 合并
       标准化标题相同 → 合并（强标识冲突则否决）
       副标题扩展/高相似度 → 合并
       合并时保留 sources/source_ids，补齐缺失字段
  → 过滤（年份/类型/OA/引用数）→ 排序 → 截断 limit
  → SearchResult(papers, merges, drops, errors, source_stats)
```

关键不变量：

- **强标识冲突否决标题合并**：DOI 或 arXiv ID 都有值且不同，绝不合并。
- **单源失败隔离**：一个源 403/超时，其他源照常返回，错误进 `source_errors`。
- **候选 ID `C-`**：由 DOI 或"标题+年份"派生，跨次检索稳定；与库内 `P-` 区分。

### 4.2 下载（download）

```
PaperMetadata(pdf_url | arxiv_id)
  → DownloadService：查 paper_downloads 记录
       已 downloaded 且文件存在 → skipped
       已 downloaded 但文件丢失 → 自愈（把新文件放回原路径）
       attempts ≥ max_attempts → 不再重试（除非 --force）
  → PdfDownloader：
       URL 合规检查（禁私网/环回/非 http(s)/sci-hub）
       域名节流（arxiv 3s）→ 请求 → 429/5xx 退避 → TLS 错误不重试
       流式写临时文件 → 大小上限 → 校验 → 原子改名
  → PdfValidator：%PDF- / %%EOF / startxref / 页对象；PyMuPDF 深检页数/加密/文本层
  → 内容 hash 比对：与"另一篇"已入库论文相同 → duplicate
  → PaperRegistry.register_paper() → 生成 P-{hash12}
  → paper_downloads 记录状态（pending/downloading/downloaded/failed/unavailable/invalid_pdf/duplicate）
```

**权威索引是 SQLite 的 `paper_downloads`**，目录布局（year/flat/type/publication）
只是物理组织，不影响查找。

### 4.3 解析与分析（analysis）

```
PDF
  → parse_pdf：
       PyMuPDF 逐页取文本（保留页码）
       章节识别（编号/字号/Title Case/父子关系/伪章节剔除）
       参考文献切分
       无文本层 → needs_ocr=True + 空白页列表（不静默失败）
  → build_llm_context：
       按"摘要→引言→方法→实验→结论"优先级分配 24k 字符预算
       每节前插 [[PAGE section.page_start]]
  → PaperAnalyzer.analyze_structured：
       Ollama format=json + think=False + num_predict=2560
       清洗思维链/代码围栏 → 截取 JSON → Pydantic 校验 → 失败重试 1 次
  → verify_evidence：
       每条 evidence.quote 在标注页找 → 其他单页找 → 跨页拼接找
       命中则 valid=True，记录 matched_page；不中则 valid=False
       回填每个字段的 verified（全部证据通过才 True）
  → 持久化：
       data/parsed/{paper_id}.json（完整解析产物）
       paper_analysis.analysis_json（10 字段 + 证据 + verified）
```

**为什么不把解析全文塞进 SQLite**：单篇 JSON 40–90KB，DB 只存索引与结构化结果，
大文本放文件，便于人工查看与重新核验。

### 4.4 分类（classification）

```
paper_analysis（10 字段） + taxonomy.yaml（26 节点）
  → PaperClassifier：
       模型输出 path（名称或 id）+ 置信度 + 理由 + 标签
  → resolve_path：
       逐段反查 taxonomy；父节点必须匹配
       一级对、二级不在体系 → 保留一级 + unresolved 标记 → needs_review
       完全无法解析 → needs_review，不写自创分类
  → TagGenerator：
       关键词/方法/应用三类；受控词表命中 → source=controlled
       去掉与分类路径同名、与方法标签重复的关键词
  → paper_classification（含 auto_* 快照） + paper_tags
  → 人工 --edit：status=edited，auto_* 保留机器原始判断，needs_review=0
```

`auto_*` 快照是评估分类器的前提：人工改过之后仍能查到"机器原来判了什么、置信度多少"。

### 4.5 文献库（library）

```
LibraryQuery（12 类筛选）
  → build_sql：标签用 EXISTS（避免 JOIN 导致多标签论文重复）
  → 语义检索：ChromaVectorIndex.search → PathIndex 认领 paper_id
      归属顺序：metadata.paper_id → 规范化 file_path → source（唯一文件名）
  → 混合检索：元数据命中 + 语义命中，按 paper_id 合并
  → 单篇操作：detail / update / delete / reparse / reclassify / reindex
  → 一致性：health / repair_vectors / gc_orphans（默认 dry-run）
```

删除顺序是**先删向量、后删库**：向量删除失败则数据库一行不动，避免"记录没了、
向量还在、又找不到 file_path 去修"的不可修复状态。跨 5 表删除用单连接单事务。

### 4.6 科研辅助（assist）

```
问题/论文 ID
  → EvidenceRetriever：
       Chroma 检索（k*4 深度）→ PathIndex 归属 → 按 (paper,page,chunk) 去重
       中文问句额外翻译成英文再检索 → merge_evidence 按 score 合并
  → QAService：
       无证据 → 直接拒答，不调模型
       有证据 → 模型输出 claims（label/evidence_ids/quotes）
       validate_claims：
           非 fact 不允许带 quote（带了就移除）
           fact 必须有 evidence_ids + quote
           quote 必须在证据中（归一化后子串）
           数值必须出现在 quote 中（防 28.4→38.4）
           复述问题的内容剔除
       answerable = 至少 1 条 fact
  → 深度阅读：优先复用阶段 3 的字段（verified=True 才是事实），章节才调模型
  → 比较：每维度只出一侧；空格子写（无）不补；差异强制 inference + 参照校验
```

**标签语义**（贯穿 assist 与报告）：

| 标签 | 含义 | 约束 |
|---|---|---|
| `fact` | 能在证据中找到原文 | 必须有 quote，且通过校验 |
| `inference` | 基于事实的解读/归纳 | 不允许带 quote；用 refs 指向事实编号 |
| `suggestion` | 建议/研究空白 | 必须写 why + risk；禁止"首次/尚无人研究" |

### 4.7 工作流（workflow）

```
parse_query → search_papers → review_candidates → download_papers
           → analyze_papers → classify_papers → save_to_library → generate_summary
```

- 条件边：任一阶段"无可处理对象/全部失败"→ 直接 summary，保证每次都有可读结论。
- 状态：需求 9 字段 + options + stage_status（浅合并）+ current_stage + failed_papers。
- 断点：`SqliteSaver` + `thread_id`；非交互默认停在 review（退出码 3），
  `--resume <thread_id> --auto-approve` 续跑，不重复检索。
- `save_to_library` 是**入库闸门**，不是再写一次库：
  papers 有登记 + PDF 存在 + 下载记录路径与登记表一致 + 有 analysis_json，
  通过才写 `data/library/index.json`；不改 `papers.index_status`（那是向量语义）。

---

## 五、数据模型

### 5.1 SQLite（`data/database/paper_registry_v2.sqlite`）

| 表 | 主键 | 作用 | 关键列 |
|---|---|---|---|
| `papers` | `paper_id` | 论文登记（权威） | `file_path`、`file_hash`(UNIQUE)、`total_pages`、`index_status` |
| `paper_analysis` | `paper_id` | 解析/分析状态与结果 | `parse_status`、`analysis_status`、`analysis_json`、`evidence_valid`、`parsed_path` |
| `paper_classification` | `paper_id` | 分类结果 + 机器快照 | `l1/l2/l3`、`path_ids/path_names`、`confidence`、`needs_review`、`auto_*` |
| `paper_tags` | `id` | 标签（独立表，可索引） | `paper_id`、`tag`、`tag_type`、`source` |
| `paper_downloads` | `candidate_id` | 下载状态机 | `paper_id`、`pdf_url`、`pdf_path`、`download_status`、`duplicate_of`、`attempts` |

关系：`papers 1—1 paper_analysis 1—1 paper_classification 1—N paper_tags`；
`paper_downloads` 通过 `paper_id` 关联 `papers`（下载成功才生成 `P-`）。

### 5.2 文件与向量

| 路径 | 内容 | 是否权威 |
|---|---|---|
| `data/papers/{year}/{slug}.pdf` | PDF 文件 | 文件本身权威 |
| `data/parsed/{paper_id}.json` | 解析产物（章节/参考文献/页码） | 是（DB 只存路径） |
| `data/candidates/*.json` | 检索候选快照 | 否（可重跑） |
| `data/chroma/` | 向量库 `paperflow_papers` | 是（与 SQLite 需保持一致） |
| `data/library/index.json` | 工作流入库视图 | 否（派生） |
| `data/database/*.sqlite` | 5 张表 + 断点 | 是 |

### 5.3 两套 ID

| 前缀 | 含义 | 生成方式 | 稳定性 |
|---|---|---|---|
| `C-{hash12}` | 检索候选 | DOI 或"标准化标题+年份" | 跨次检索稳定 |
| `P-{hash12}` | 库内论文 | 文件 SHA256 前 12 位 | 文件不变则稳定 |

---

## 六、关键契约

### 6.1 `PaperMetadata`（全项目元数据契约）

- 所有字段允许为空，`None` 表示"源未提供"，**不填空串**。
- `sources` 记录全部命中来源，`source_ids` 保留各源原始 ID。
- 合并时保留最长标题/摘要，强标识冲突记 `field_conflicts`。
- `pdf_url` 与 `pdf_url_source` 成对保留，避免"链接来自哪"丢失。

### 6.2 `PaperAnalysis`（10 字段）

```
research_problem / research_motivation / methodology / model_architecture /
dataset / evaluation_metrics / experimental_results / contributions /
limitations / research_field
```

每个字段统一形状：`summary` + `items` + `pages` + `evidence` + `verified`。
缺失即空（`None`/`[]`），不允许"可能/推测"类填充。

### 6.3 状态枚举

| 字段 | 取值 |
|---|---|
| `papers.index_status` | pending / processing / indexed / failed |
| `paper_analysis.parse_status` | pending / parsed / needs_ocr / failed |
| `paper_analysis.analysis_status` | pending / ok / failed |
| `paper_downloads.download_status` | pending / downloading / downloaded / failed / unavailable / invalid_pdf / duplicate |
| `paper_classification.status` | auto / edited / confirmed |

---

## 七、运行时与配置

### 7.1 依赖

| 组件 | 版本/说明 |
|---|---|
| Python | 3.11.18（conda `local-agent`） |
| LLM | Ollama `qwen3:4b`（生成）、`nomic-embed-text`（嵌入） |
| 关键库 | langgraph 1.2.x、langchain-core 1.8.x、chromadb 1.5.x、pymupdf 2.2、pydantic 2.x、requests 2.34 |
| 可选 | requests 缺失时回退 urllib；PyMuPDF 缺失时校验降级为结构校验 |

### 7.2 配置优先级

```
显式参数 > 环境变量 > .env > dataclass 默认值
```

主要环境变量：`S2_API_KEY`、`OPENALEX_API_KEY`、`OPENALEX_MAILTO`、
`CROSSREF_MAILTO`、`PAPERFLOW_HTTP_TIMEOUT/RETRIES`、`PAPERFLOW_CANDIDATES_DIR`、
`PAPERFLOW_PAPERS_DIR`、`PAPERFLOW_PAPER_LAYOUT`、`PAPERFLOW_DOWNLOAD_*`。

### 7.3 典型运行

```bash
# 检索
python -m app.discovery.run_search "multimodal alignment" --year-from 2023 --limit 10

# 下载
python -m app.download.run_download --candidates data/candidates/xxx.json --limit 3

# 解析 + 分析
python -m app.analysis.run_analysis --pending --limit 5

# 分类
python -m app.classification.run_classification --pending

# 文献库
python -m app.library.run_library --list
python -m app.library.run_library --search "multi head attention"
python -m app.library.run_library --health

# 问答 / 比较
python -m app.assist.run_assist --ask "训练使用什么优化器？" --paper P-xxx
python -m app.assist.run_assist --compare P-xxx P-yyy --gaps

# 全流程
python -m app.workflow.run_workflow "多模态对齐" --mode full --limit 5 --auto-approve
```

---

## 八、分层与依赖规则

### 8.1 规则

1. **CLI 不写业务逻辑**：只解析参数、构造 service、渲染输出。
2. **Service 不直接连 HTTP/SQLite**：通过 client/store 注入，便于测试。
3. **Store 不反向依赖 Service**：`analysis.store` 不知道 `AnalysisService` 存在。
4. **LLM 只有一个出口**：`app/llm/client.py`；其他模块不得直接 `ChatOllama`。
   （例外：遗留 `app/memory/manager.py` 仍直接构造 `ChatOllama`。）
5. **契约在 schemas.py**：跨模块传递用 dataclass/Pydantic，不传裸 dict。

### 8.2 实测

- 循环依赖：**0**（Tarjan SCC，101 个模块）。
- 扇入最高：`data.database.paper_registry`（19）、`app.llm.client`（10）。
- 扇出最高（业务）：`app.library.library_service`（6）。
- 违规点：`paper_ingestion_service` 同时做解析/元数据/切块/写向量/登记（5 职责）；
  `app/memory/manager.py` 直接构造 `ChatOllama`（绕过统一客户端）。

---

## 九、遗留栈与迁移路线

### 9.1 现状

| 遗留模块 | 用途 | 是否在主链路 | 数据 |
|---|---|---|---|
| `app/graph/` | 单篇分析图（title+abstract → 分析 → 质量检查 → 分类 → 报告） | 否 | 读 v1/LLM |
| `app/rag/` | 旧 RAG（registry v1 + qa_chain + library_manager） | 否（`rag_paper_qa` 已改走新栈） | v1 库 0 行；旧向量 122 条 |
| `app/memory/` | 长期记忆（embedding + 相似度） | 否 | `long_term_memory` 0 行 |
| `app/tools/` 4 个知识库工具 | list/delete/reindex/update_tags | 是（Agent 可调用） | **v1 库**，与 v2 不一致 |

### 9.2 迁移顺序（建议）

```
第 1 步：处置生产向量（K-01）——补登记 UNIALIGN 或清孤儿，重建 Attention
第 2 步：4 个旧工具转 v2（K-02）——保持工具名，内部改调 LibraryService
第 3 步：旧栈标记 legacy——app/graph、app/rag、app/memory 加 deprecation 注释
第 4 步：删除或归档——确认无入口引用后移除，减少一套 schema 与约 2,800 行无测试代码
第 5 步：补基础设施——logging（K-07）、schema 版本（K-08）、路径重定位（K-09）
```

### 9.3 为什么不在阶段 8 直接删

- 旧栈仍有 CLI 入口（`run_graph.py`、`run_qa.py`、`run_library.py`），
  删除会改变用户可用的命令；
- 旧向量与新向量 ID 公式不同，删旧栈前必须先做数据迁移；
- 用户明确要求"不要为了通过测试而删除功能"。

---

## 十、扩展点

| 需求 | 扩展方式 | 注意 |
|---|---|---|
| 新增检索源 | 实现 `BaseClient.search() -> SourceResult`，注册到 `SearchService` | 归一化到 `PaperMetadata`；设置 `min_interval` |
| 新增分析字段 | 改 `ANALYSIS_FIELDS` + `prompts/paper_structured_analysis.txt` + `PROMPT_VERSION` | 旧结果需 `--force` 重跑；gold 同步 |
| 新增分类节点 | 改 `config/taxonomy.yaml` | 同步 `tests/test_classification.py` 的节点数断言；重跑分类 |
| 换向量库 | 实现 `ChromaVectorIndex` 同接口（search/add/delete/get） | 必须保留 `paper_id/page/chunk_index` 元数据 |
| 换模型 | 改 `OllamaClient(model=...)` 或环境变量 | 必须验证 `format=json`、`think=False`、`num_predict` |
| 新增工具 | 在 `app/tools/paper_tools.py` 加 `@tool` | 避免与导入函数重名；返回字符串 |
| 新增评测项 | 在 `app/eval/harness.py` 加 `evaluate_*` + `run_all` 注册 | gold 与口径写进 TEST_REPORT |

---

## 十一、质量属性

| 属性 | 现状 | 机制 |
|---|---|---|
| 幂等性 | 好 | 稳定 chunk id；下载 skip；reindex 先清后写；候选 ID 稳定 |
| 失败隔离 | 好 | 单篇 try/except；单源隔离；工作流条件边 |
| 可追溯 | 好 | 每条事实带 quote+page；分类保留 auto_*；下载保留 attempts/error |
| 可复现 | 中 | 依赖版本锁定；模型/提示词版本记录；但 LLM 输出有随机性（temperature=0 仍非完全确定） |
| 可观测 | **弱** | 335 处 print，1 个 logging 模块；无请求 ID |
| 可移植 | **弱** | DB 存绝对路径；Chroma 目录无环境变量 |
| 可扩展 | 中 | 契约清晰；但 ingestion 是上帝类，build_nodes 605 行 |
| 安全 | 中 | 禁私网/环回/非 http(s)；不爬 sci-hub；API Key 只从环境变量读 |

---

## 十二、架构决策记录（ADR 摘要）

| # | 决策 | 理由 | 代价 |
|---|---|---|---|
| ADR-1 | 分析/分类/下载与 papers **同库不同表** | 按 paper_id 可直接 JOIN；删除可单事务 | 单库写竞争；需 busy_timeout |
| ADR-2 | 解析全文放 JSON 文件，DB 只存路径 | 单篇 40–90KB，DB 不宜存大文本；便于人工核验 | 文件与 DB 可能不同步（需 health 检查） |
| ADR-3 | 候选 `C-` 与库内 `P-` 分离 | 候选可重跑、可丢弃；库内 ID 由文件 hash 决定 | 两套 ID 转换需小心 |
| ADR-4 | fact/inference/suggestion 三标签 | 反幻觉：事实必须可核验，推断不得冒充原文 | 模型需按标签输出，4B 偶尔不遵守 |
| ADR-5 | 分类必须落在 taxonomy，解析失败进待确认 | 不让模型自创分类污染统计 | 体系缺节点时准确率被拉低（K-04） |
| ADR-6 | 下载状态机含 duplicate | 内容相同但来源不同的 PDF 不应重复入库 | 需计算 hash 并查"另一篇" |
| ADR-7 | 工作流 `save_to_library` 只做闸门 | 避免二次写库导致状态分裂 | 入库视图是派生文件，不是权威 |
| ADR-8 | 评测 gold 独立于生产数据 | 指标可复算；不碰生产库 | gold 自标注有偏差（K-15） |
| ADR-9 | 本地 Ollama 而非云 API | 隐私、离线、成本可控 | 4B 模型能力有限（K-18）；无并发扩展 |
| ADR-10 | 单机 SQLite + 本地 Chroma | 零运维、易复现 | 不适合多人并发；向量一致性需手工维护 |

---

## 十三、目录速查

```
PapperFlow/
├── app/
│   ├── discovery/     检索 + 去重 + 元数据契约
│   ├── download/      下载 + 校验 + 状态机
│   ├── analysis/      解析 + 结构化抽取 + 证据核验
│   ├── classification/ 体系约束分类 + 标签
│   ├── library/       检索 + 管理 + 一致性
│   ├── assist/        问答 + 深读 + 比较 + 研究空白
│   ├── workflow/      LangGraph 主链路
│   ├── services/      入库/管理门面
│   ├── tools/         Agent 工具（15 个）
│   ├── eval/          指标评测 + gold
│   ├── graph/         [legacy] 早期单篇图
│   ├── rag/           [legacy] 早期 RAG
│   ├── memory/        [legacy] 长期记忆
│   └── llm/           Ollama 客户端
├── data/
│   ├── database/      SQLite（v2 主库 + v1 遗留 + 断点 + 记忆）
│   ├── papers/        PDF
│   ├── parsed/        解析 JSON
│   ├── candidates/    候选快照
│   ├── chroma/        向量库
│   ├── library/       工作流入库视图
│   └── eval/          评测产物（stage8 隔离语料）
├── config/taxonomy.yaml
├── prompts/           7 个提示词（分析/分类/意图/比较/空白/章节/旧版分析）
├── tests/             374 个用例
├── docs/              11 份阶段文档
└── requirements.txt
```

---

## 十四、一句话总结

PaperFlow 是一个**以"证据可核验"为核心约束的本地论文流水线**：
检索与下载保证"拿得到"，解析与抽取保证"读得懂"，分类与入库保证"找得回"，
问答与比较保证"说得清"，评测与健康检查保证"错得了能发现"。
当前架构的主要债务不是功能缺失，而是**双栈并存、日志缺失、迁移无版本**；
这三项已在 KNOWN_ISSUES 中给出可执行的处置顺序。
