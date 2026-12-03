# PaperFlow 已知问题清单（阶段 8）

- 更新日期：2026-12-02
- 状态标记：`OPEN` 未处理 / `FIXED` 本阶段已修复 / `EXTERNAL` 外部环境 / `DEFERRED` 有意延后
- 优先级：P0 影响正确性或数据安全；P1 影响主要功能或指标；P2 影响可维护性/体验

---

## P0

### K-01 生产库向量不一致：43 条重复 + 79 条孤儿 `OPEN`

**证据**（`--health` 实测）：

```
论文 1 篇｜向量 175 条
重复分块 43：P-d87d482d5ae7 p1 c0 ×2 … p5 c? ×2
孤儿分块 79：Zhou_UNIALIGN_...pdf（有 PDF、有向量、papers 表无登记）
```

**根因**：历史上有两条写入管线：

1. 旧 `app/rag/library_manager.py`：chunk id = `sha256(source+page+chunk_index+text)`，
   不写 `paper_id`；
2. 新 `PaperIngestionService`：chunk id = `sha256(paper_id+page+chunk_index+text)`。

同一篇 Attention 被两条管线各索引一次 → 43 条内容重复但 ID 不同的分块。
UNIALIGN 的 79 条向量由旧管线写入，但 `papers` 表没有它的登记行 → 无法归属。

**影响**：语义检索可能返回重复证据（同一段文字两次）；按 `paper_id` 删除
对旧向量无效（阶段 6 已用"多键删除"兜底）；健康检查永远不通过。

**为什么不自动修**：`--gc-orphans` 会永久删除 79 条向量，`--repair-vectors`
会把 43 条重复块认领到 Attention 名下（重复从 43 变 96）。两条路都不可逆，
且"UNIALIGN 是补登记还是丢弃"是业务决定，必须先问用户。

**处置方案**（需备份 `data/chroma` + `data/database/*.sqlite`）：

```bash
# 方案 A：保留 UNIALIGN（推荐，PDF 已在库）
#   1. 先补登记 UNIALIGN（会重新解析、切块、写向量）
python -m app.services.run_ingestion "data/papers/Zhou_UNIALIGN_....pdf"
#   2. 回填旧向量 paper_id
python -m app.library.run_library --repair-vectors --apply
#   3. 重建 Attention 索引（清 96 写 53）
python -m app.library.run_library --reindex P-d87d482d5ae7 --apply
#   4. 体检
python -m app.library.run_library --health

# 方案 B：丢弃 UNIALIGN 旧向量
python -m app.library.run_library --gc-orphans --apply
python -m app.library.run_library --reindex P-d87d482d5ae7 --apply
```

**验收标准**：`--health` 五项全 0；语义检索同一段文字只出现一次；
按 `paper_id` 删除后向量数归零。

---

### K-02 旧栈 4 个知识库工具仍指向 v1 库 `OPEN`

**证据**：

| 工具 | 实际读写的库 | 结果 |
|---|---|---|
| `list_knowledge_papers` | `paper_registry.sqlite`（v1，0 行） | 永远返回"没有找到" |
| `delete_knowledge_paper` | `app/rag/library_manager` + v1 | 对 v2 论文无效 |
| `reindex_knowledge_paper` | `app/rag/library_manager` + v1 | 对 v2 论文无效 |
| `update_paper_tags` | `app/rag/registry` + v1 | 对 v2 论文无效 |

而 `list_papers` / `get_paper_details` / `delete_paper` / `reindex_paper`
走 v2（`PaperManagementService` / `LibraryService`），能正常看到论文。
同一套工具里两套库，用户会得到互相矛盾的答案。

**本阶段已修**：`rag_paper_qa` 从旧 `qa_chain` 改到 `app.assist.qa`，
现在能正确回答并拒答（见 TEST_REPORT §4.2）。

**未修原因**：剩下 4 个工具涉及"删除/重建索引/改标签"的语义映射，
需要确认 v2 的 `LibraryService.delete/reindex` 与旧工具的参数、返回格式兼容，
属于接口迁移而非一行修改。

**建议**：给 4 个工具加 deprecated 标记并转调 v2，或在下一个版本直接下线，
只保留 v2 的 5 个工具。迁移时保持工具名不变，避免 Agent 提示词失效。

---

### K-03 arXiv 检索 API 返回 403 `EXTERNAL`

**证据**：

```
GET https://export.arxiv.org/api/query?... → 403 Forbidden
GET https://arxiv.org/abs/1706.03762 → 200（网页正常）
下载 https://arxiv.org/pdf/1706.03762 → 200（PDF 正常）
```

**影响**：arXiv 源检索恒失败，`source_errors` 记录 `HTTP403`；
工作流若只指定 `--sources arxiv` 会零候选、退出码 1。
下载模块不受影响（直链可用）。

**已做的缓解**：

- `SearchService` 单源隔离，arXiv 失败不影响 OpenAlex/Crossref；
- 评测下载改用固定 arXiv ID fixture，`fixture_used=true`；
- 工作流评测在 arXiv 失败后自动回退 `openalex,crossref`，`source_fallback=true`。

**建议**：换网络/出口 IP 或稍后重试；若长期不可用，把 arXiv 降级为
"仅下载源"（通过 OpenAlex 的 arXiv DOI 反查 PDF 直链），检索主源改为
OpenAlex + Crossref。不要在代码里硬编码镜像站。

---

## P1

### K-04 分类体系缺 `Multimodal Learning` 节点 `OPEN`

**证据**：UNIALIGN 模型输出 `Machine Learning / Multimodal Learning`，
`config/taxonomy.yaml` 无该二级节点 → `needs_review=1`，
二级准确率 1/2（50%），需人工修正率 50%。

**根因**：体系 26 个节点里，`Machine Learning` 下只有 `Deep Learning` 等，
没有多模态方向；而项目收录的第一篇 CVPR 论文就是多模态对齐。

**影响**：所有多模态论文都会进待确认队列；分类指标被体系缺口拉低，
不是模型判错。

**建议**：在 `Machine Learning` 下增加 `Multimodal Learning`（可再分
`Vision-Language` / `Omni-modal`），同步更新 `CLASSIFICATION_GOLD`
（`acceptable_l2` 已包含该值，补节点后自动变为正确）。
改完必须重跑 `tests/test_classification.py`（有节点数断言）。

**注意**：这是"补体系"，不是"改 gold 让指标变好"；补完后需重新分类
UNIALIGN 验证，而不是直接改数据库里的 l2。

---

### K-05 证据页码偏差 3/18（off-by-one）`OPEN`

**证据**：Attention 有 3 条证据标注第 1 页、实际在第 2 页，
全部是引言段落；精确率 77.8%，可定位率 94.4%。

**根因**：送入模型的上下文用 `[[PAGE section.page_start]]` 标记**章节起始页**，
一个章节跨多页时，模型只知道章节从哪页开始，不知道某句话在哪页。

**影响**：引用页码可能差 1 页；不影响引文真实性（可定位率 94.4%）。

**建议**（按成本排序）：

1. 在 `build_llm_context` 中按页切分章节文本，每页前插 `[[PAGE n]]`；
   需要解析器保留"章节内每页的文本段"，当前 `Section` 只有 `page_start/page_end`，
   要加 `page_spans` 字段（解析层改动）。
2. 或在 `verify_evidence` 命中后回写 `evidence.page = matched_page`，
   但会覆盖模型原始输出，影响"原始页码准确率"这一指标的测量，需同时保留
   `model_page` 字段。**不建议**在未加字段前做。

**当前取舍**：保留原始页码，报告中同时给"精确率"与"可定位率"，不掩盖偏差。

---

### K-06 RAG 只校验"引文存在"，不校验"引文支持结论" `OPEN`

**证据**：问"作者是如何处理视频输入的？"，模型曾 3/3 输出
"作者计划将 Transformer 扩展到处理视频输入的任务中"并标为 fact，
引文是第 9 页"extend the Transformer to ... modalities other than text"。
引文真实存在，但把"其他模态"具体化成"视频"是过度推断。

**已做的缓解**：

1. 提示词新增"计划/未来工作只能标 inference"；
2. 新增数值硬校验：结论中的数字必须出现在引文中（拦住 28.4→38.4）；
3. 修复后 5 次重复运行均正确拒答（10/10 含 ImageNet 负例）。

**仍未解决**：没有语义蕴含（NLI）校验。引文存在 ≠ 引文支持结论，
"其他模态→视频"这类改写仍可能漏过。

**建议**：对 fact 增加一次轻量 NLI 判定（prompt：给定 claim 与 quote，
判断 quote 是否直接支持 claim，只输出 yes/no），成本约 2–4s/条。
先在评测集上测 precision/recall，确认不会把真事实大量误杀，再上线。
不要用 4B 模型做"自由判断"，要给固定判据和 few-shot。

---

### K-07 日志体系缺失 `OPEN`

**证据**：335 处 `print`，27 个模块；只有 `app/eval/harness.py` 用 `logging`。
核心模块（ingestion / download_service / library_service）也有 print。

**影响**：无法按级别过滤、无法落盘、异常堆栈丢失、跨阶段排障困难。

**建议**：见 QUALITY_REPORT §六。先做 `app/core/logging.py` + 5 个核心模块，
CLI 表格输出保留 print。预计 60–80 处改动，风险低。

---

### K-08 数据库无迁移机制 `OPEN`

**证据**：无 `schema_version` / `user_version`；建表全是
`CREATE TABLE IF NOT EXISTS`；只有 `app/memory/store.py` 一处
`PRAGMA table_info` + `ALTER TABLE` 兜底。

**影响**：加字段/改字段只能靠"换库"（v1/v2 双库就是这么来的）；
旧库升级会缺列，运行时才报错。

**建议**：`schema_meta(version)` + `migrations/NNN_*.sql`，启动时顺序执行；
新字段一律走迁移。v1 库当前 0 行，可直接归档，减少一套 schema。

---

### K-09 数据库存绝对路径，项目不可搬移 `OPEN`

**证据**：`papers.file_path`、`paper_downloads.pdf_path`、Chroma metadata
都是 `D:\学习\PapperFlow\...` 绝对路径。

**影响**：换目录/换机器后，历史记录全部失效；虽然有 `PathIndex` 按文件名兜底，
但同名文件会误认。

**建议**：短期加 `--relocate-root OLD NEW`（dry-run 默认）批量改写；
长期存相对路径 + `PAPERFLOW_DATA_ROOT` 配置。

---

### K-10 受控标签占比低（21.1%）`OPEN`

**证据**：19 个标签中只有 4 个命中受控词表（`Mixture of Experts`、
`Knowledge Distillation`、`Computer Vision`、`Natural Language Processing`）；
其余 15 个是 free。

**影响**：按标签聚合时同义标签分散（`Multimodal Alignment` vs `多模态对齐`），
跨论文检索不稳定。

**建议**：从高频 free 标签中提炼受控词（阶段 4 已记录此计划），
每次只加 5–10 个，避免一次性扩张导致归一化误伤。

---

## P2

### K-11 删除副本论文会删共享解析目录 `OPEN`（操作风险）

**证据**：阶段 8 在 `mgmt/copy.sqlite` 上执行 `--delete P-5e449460ef93`，
DB 是副本，但 `--parsed-dir` 指向共享的 `data/eval/stage8/parsed`，
解析 JSON 被一并删除，导致主评测库该篇解析缺失。

**根因**：`--db` 与 `--parsed-dir` 是独立参数，CLI 不会校验二者是否属于同一套数据。

**影响**：隔离验证时容易误删生产解析产物。

**建议**：`--delete` 前打印"将删除的 DB / 解析目录 / 向量目录"三行摘要并要求确认；
或在 `--db` 非默认值时，若 `--parsed-dir` 是默认值则拒绝执行（防呆）。

---

### K-12 两套 chunk id 公式 `OPEN`

见 QUALITY_REPORT §2.2。旧栈 `source+page+chunk_index+text`，
新栈 `paper_id+page+chunk_index+text`。同一内容两条管线写入无法按 ID 去重。
**处置与 K-01 合并**：旧栈下线时统一，或写一次性迁移重算 ID。

---

### K-13 两个超长函数 `OPEN`

- `app/workflow/nodes.py::build_nodes` **605 行**：8 个节点的工厂函数，
  所有节点闭包写在一个函数里。
- `app/services/paper_ingestion_service.py` 386 行 / 5 个职责
  （解析、元数据、切块、写向量、登记）。

**影响**：修改任一节点/职责都要读整个函数；单元测试只能从外部行为切入。

**建议**：`build_nodes` 拆成 `nodes/parse_query.py`、`nodes/search.py` 等；
ingestion 拆成 `PdfMetadataExtractor` + `ChunkWriter` + `IngestionService`。
两者都有测试兜底（workflow 84%、ingestion 41%），可分步重构。

---

### K-14 搜索结果有效率指标偏弱 `OPEN`

**证据**：`evaluate_search.valid_rate` 用"标题/摘要/关键词是否包含主题词"
判定，8/8 通过；这只证明"没有完全跑题"，不证明排序质量。

**建议**：为固定查询标注 10–20 条"相关/不相关"，计算 Precision@8；
或引入 nDCG（需要相关性等级）。当前人工核对了 8 条标题，均相关。

---

### K-15 评测样本小且 gold 自标注 `OPEN`

**证据**：解析/分类 2 篇、RAG 6 问、去重 14 条。去重 F1=1.0 只说明
"实现符合这 14 条约定"，不能外推。

**建议**：扩到 10 篇不同领域论文、30 个问答；去重用例引入真实跨源重复对
（从 OpenAlex/Crossref 抓同 DOI 记录），减少人工构造偏差。

---

### K-16 扫描版 PDF 不支持 OCR `OPEN`（已知设计）

**证据**：`pdf_parser` 只定义 `OcrEngine` 协议，不内置引擎；
无文本层时 `needs_ocr=True` 并列出空白页，不静默失败。

**影响**：扫描版论文无法分析。当前语料都是有文本层的 PDF。

**建议**：需要时接 PaddleOCR/Tesseract；接入前先测 10 页扫描件的
字符准确率与耗时，再决定是否默认开启。

---

### K-17 长期记忆未接入主链路 `OPEN`

**证据**：`agent_memory.sqlite.long_term_memory` 0 行；
`memory_context` 只在 `app/graph/agent_nodes.py`（旧图）里构造，
`app/workflow/` 主链路不读记忆。

**影响**：跨会话的用户偏好/历史结论不会被复用；记忆模块形同虚设。

**建议**：要么在主链路 `parse_query` 前注入记忆，要么明确下线该模块，
避免"看起来有、实际不用"。

---

### K-18 4B 模型的固有限制 `OPEN`（不可完全消除）

- `limitations` 字段经常留空（Attention 9/10 字段，缺的就是它）；
- 会把"计划"写成"已完成"（已用提示词 + 数值校验缓解，非根治）；
- 表格/公式抽取质量有限，复杂公式可能只保留片段。

**建议**：换更大模型（需重新评估耗时与显存）或对关键字段做二次抽取；
当前用"缺失可见 + 证据核验 + 人工确认"兜底，不假装字段都填满。

---

## 附：本阶段已修复清单

| 编号 | 问题 | 修复位置 | 验证 |
|---|---|---|---|
| F-01 | 中文问句翻译检索被截断丢弃 | `app/assist/retrieval.py::merge_evidence` | Adam 问题召回，RAG recall 75%→100% |
| F-02 | RAG 工具读旧库 | `app/tools/paper_tools.py::rag_paper_qa` | 生产库问答通过，负例拒答 |
| F-03 | 注册表连接不关闭（Windows 句柄泄漏） | `data/database/paper_registry.py::_connect` | 新增"删除库文件"回归用例 |
| F-04 | `--db` 隔离不完整 | `run_analysis.py` / `run_classification.py` | 隔离语料分析/分类，生产零写入 |
| F-05 | 年份被数据集年份污染 | `paper_ingestion_service.infer_publication_year` | Attention 2017；6 条单测 |
| F-06 | JSON 有效率指标口径错误 | `app/eval/harness.py::evaluate_parse` | `json.loads` + Schema 双检查 |
| F-07 | RAG 评测未隔离向量库 | `run_eval --chroma-dir` + `run_all` | 副本库与副本向量配套 |
| F-08 | 下载指标因 arXiv 403 直接 skipped | `evaluate_download` fixture | `fixture_used=true`，成功率可测 |
| F-09 | 工作流因单源失败记 e2e 失败 | `evaluate_workflow` 回退 | `source_fallback=true`，e2e 通过 |
| F-10 | 入库服务路径写死 | `PaperIngestionService(db_path, chroma_dir)` | 隔离语料构建成功 |
| F-11 | 分类 `--show` 人工确认后仍显示"待确认" | `run_classification._render_record` | 显示"历史待确认原因" |
| F-12 | RAG 拒答文案重复 | `paper_tools.rag_paper_qa` | 单行输出 |
| F-13 | arXiv 旧式编号无法推断年份 | `infer_publication_year` | `hep-th/9711200 → 1997` |
