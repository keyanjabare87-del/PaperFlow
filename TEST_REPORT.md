# PaperFlow 全项目测试报告（阶段 8）

- 测试日期：2026-12-02
- 被测版本：工作区当前代码（无 Git 仓库，以本文档记录的文件状态为准）
- 解释器：`D:\anaconda3\envs\local-agent\python.exe`（Python 3.11.18）
- 模型服务：本地 Ollama，`qwen3:4b`（生成）+ `nomic-embed-text`（嵌入）
- 评测数据：隔离副本 `data/eval/stage8/`（2 篇真实论文、独立 SQLite、独立 Chroma）
- 生产数据：只读检查；唯一写入是修正 `P-d87d482d5ae7` 的错误年份（2014 → 2017）

> 结论先行：13 项功能全部可运行，核心指标达到可用水平；发现并修复了 13 处缺陷
> （按根因归为 7 类，含 1 个 Windows 句柄泄漏、1 个测试隔离缺陷、1 个 RAG 工具读错库）。
> 仍有 3 个高优先级问题未在生产环境处理：arXiv API 403（外部）、生产库 43 条重复向量
> + 79 条孤儿向量（需用户决定处置方式）、分类体系缺 `Multimodal Learning` 节点。

---

## 一、测试方法与可复现性

### 1.1 测试分层

| 层次 | 内容 | 规模 | 是否联网/调模型 |
|---|---|---|---|
| 单元测试 | `tests/` 下 9 个文件 | **374 个用例，全部通过** | 否 |
| 指标评测 | `app/eval/`（去重/搜索/下载/解析/分类/RAG/工作流/静态/内存） | 9 个评测项 | 部分 |
| 端到端功能 | 13 项功能逐项真实运行 | 见 §二 | 是 |
| 工程审计 | AST 静态分析 + SQL 一致性检查 + 覆盖率 | 101 个模块 / 26,651 行 | 否 |

### 1.2 评测语料（隔离，不污染生产）

```
data/eval/stage8/
├── papers/            2 篇 PDF 副本（Attention 11 页、UNIALIGN 12 页）
├── corpus.sqlite      独立库：papers / paper_analysis / paper_classification / paper_tags
├── parsed/            解析产物 JSON
├── chroma/            独立向量库（150 条分块）
└── eval_results_final.json   最终指标
```

选择这 2 篇的原因：一篇是 Transformer 原始论文（结构清晰、指标明确），
一篇是 CVPR 2025 多模态论文（跨领域、含表格与公式），能覆盖两类版式。
两篇的 `paper_id` 由文件 SHA256 派生（`P-d87d482d5ae7` / `P-5e449460ef93`），
与 `app/eval/gold.py` 中的标注一致，重复构建结果稳定。

### 1.3 复现命令

```bash
# 1) 单元测试
python -m unittest discover -s tests -v

# 2) 构建隔离语料（约 3 分钟，含嵌入）
python -m app.services.run_ingestion data/eval/stage8/papers \
    --db data/eval/stage8/corpus.sqlite --chroma-dir data/eval/stage8/chroma
python -m app.analysis.run_analysis --pending \
    --db data/eval/stage8/corpus.sqlite --parsed-dir data/eval/stage8/parsed
python -m app.classification.run_classification --pending \
    --db data/eval/stage8/corpus.sqlite --parsed-dir data/eval/stage8/parsed

# 3) 全量指标（约 4 分钟；arXiv 不可用时会自动回退数据源）
python -m app.eval.run_eval \
    --db data/eval/stage8/corpus.sqlite \
    --parsed-dir data/eval/stage8/parsed \
    --chroma-dir data/eval/stage8/chroma \
    --workdir data/eval/stage8/final \
    --out data/eval/stage8/eval_results_final.json
```

### 1.4 样本量声明

| 指标 | 样本量 | 说明 |
|---|---|---|
| 去重 | 14 条标注用例（7 正 / 7 负） | 覆盖 DOI / arXiv ID / 标题 / 冲突四类 |
| 搜索 | 1 次查询、8 条结果 | 多源（OpenAlex + Crossref；arXiv 403） |
| 下载 | 2 篇（固定 arXiv ID） | 第二轮重复下载用于测"重复率" |
| 解析/分类 | 2 篇论文 | 7 个字段标注、2 条分类标注 |
| RAG | 6 个问题（4 正 / 2 负） | 另有 2 个负例各重复 5 次测稳定性 |
| 工作流 | 1 次全流程 + 1 次中断恢复 | 单篇处理 |

**这些是小样本工程回归，不是统计显著性检验。** 比例类指标（如 1/2 = 50%）
的置信区间很宽，报告中同时给出分子/分母，避免只看百分比误判。

---

## 二、13 项功能测试结果

| # | 功能 | 结果 | 关键证据 |
|---|---|---|---|
| 1 | 学术论文搜索 | ✅ 通过 | 8 条结果、32 原始 → 30 去重 → 8 返回；耗时 17.3s（含 arXiv 403 处理与两源请求） |
| 2 | 元数据统一 | ✅ 通过 | 8 字段完整率 98.4%（63/64）；DOI 合并 2 组；契约见 `PaperMetadata` |
| 3 | 论文去重 | ✅ 通过 | 14 条用例 Precision/Recall/F1 = 1.0/1.0/1.0 |
| 4 | PDF 下载 | ✅ 通过 | 2/2 成功，平均 1.43MB，3.8s；第二轮 0 请求全跳过 |
| 5 | PDF 文件校验 | ✅ 通过 | 2/2 深检有效（15/16 页）；HTML 伪装文件被识别为无效 |
| 6 | PDF 内容解析 | ✅ 通过 | Attention 11 页/24 章节/32 参考文献；UNIALIGN 12 页/18 章节 |
| 7 | LLM 结构化提取 | ✅ 通过 | 9/10 与 10/10 字段；JSON 解析 2/2、Schema 2/2 |
| 8 | 自动分类 | ✅ 通过 | L1 2/2；L2 1/2；待确认 1 篇（体系缺节点） |
| 9 | 数据库持久化 | ✅ 通过 | `integrity_check=ok`；核心 4 表 + 下载表按需建；跨表孤儿 0 |
| 10 | LangGraph 工作流 | ✅ 通过 | 端到端成功，77.5s/篇；中断退出码 3，恢复成功 |
| 11 | 论文管理 | ✅ 通过 | 统计/体检/语义检索/更新/重建索引/删除/删除保护全部验证 |
| 12 | RAG 问答 | ✅ 通过 | 6 问全对；检索召回 100%；拒答 100%；引用可核验 100% |
| 13 | 多论文比较 | ✅ 通过 | 6 维度对照 + 证据对照 + 6 条差异 + 4 条研究空白；未核验引文有标注 |

### 2.1 逐项说明（只写需要解释的部分）

**1) 搜索**：本次 arXiv 检索 API 返回 **HTTP 403**（`export.arxiv.org`，非重试型），
OpenAlex 与 Crossref 正常，故 8 条结果全部来自这两个源。搜索结果有效率 100%
是按"标题/摘要命中主题词"计算的（8/8），并人工核对了 8 条标题，均与
"multimodal alignment" 相关。

**2) 元数据统一**：8 个必填字段中仅 1 条缺摘要（98.4%）。字段缺失不被填成空串，
`None` 表示"源未提供"，这是 `PaperMetadata` 的契约。DOI 合并 2 组，
`fields_filled` 合计补全 1 个字段。

**4) 下载**：由于 arXiv 检索不可用，评测自动使用固定 arXiv ID（1706.03762、
1810.04805）做受控下载，结果中 `fixture_used=true`。下载的 Attention 是 arXiv v5
（15 页），与本地 NeurIPS 版（11 页）页数不同，属版本差异，不是校验错误。

**5) 校验**：除真实 PDF 外，还把一个 HTML 文件伪装成 `.pdf` 交给校验器，
被正确判为无效（`broken_file_detected=true`）。

**6) 解析**：Attention 解析出 24 个章节、32 条参考文献；UNIALIGN 18 章节。
两者均未触发 OCR（有文本层）。解析耗时包含在分析耗时内。

**8) 分类**：Attention → `Natural Language Processing / Language Modeling`
（conf 0.95，无待确认）；UNIALIGN → `Machine Learning`（conf 0.92），
二级 `Multimodal Learning` 不在 `config/taxonomy.yaml` 中，按设计进入待确认，
保留一级分类而不是整条丢弃。

**9) 持久化**：`PRAGMA integrity_check` 返回 `ok`；`paper_analysis`、
`paper_classification`、`paper_tags` 均无跨表孤儿；`paper_downloads` 在需要时
由 `DownloadService` 自动建表（本次语料未走下载路径，故不存在该表）。

**11) 管理**：在副本上验证了破坏性操作：重建索引"清理 53 → 写入 53，重复 0"；
删除"97 条向量 + 13 行数据，PDF 保留"；体检通过。非交互环境不带 `--yes`
时删除被拒绝，数据未变。

**12) RAG**：6 个问题中 4 个可答、2 个应拒答，全部判断正确。
引用有效性按"每条事实的引文都能在原文定位"计算，6/6 通过。
另外对 2 个负例各重复 5 次，拒答 10/10（修复前视频问题曾 3/3 误答，见 §四）。

**13) 比较**：输出 6 维度对照表（研究问题/方法/数据集/指标/创新点/局限），
每个格子标 `〔无引文〕` 或 `〔引文未通过核验〕`；差异与空白判断均为推断，
带"依据 + 风险"两段说明，未出现"首次/尚无人研究"这类断言。

---

## 三、重点指标结果

> 全部数字来自 `data/eval/stage8/eval_results_final.json`，可用 §1.3 命令复算。

### 3.1 搜索模块

| 指标 | 结果 | 分子/分母 | 口径 |
|---|---|---|---|
| 搜索结果有效率 | **100%** | 8/8 | 标题/摘要/关键词命中主题词；另人工核对 8 条 |
| 元数据完整率 | **98.4%** | 63/64 | 8 条结果 × 8 个必填字段 |
| 去重准确率（F1） | **1.000** | TP 7 / FP 0 / FN 0 / TN 7 | 14 条标注用例 |
| 年份合规率 | 100% | 8/8 | 缺失年份或 ≥2023 |
| 跨源合并 | 2 组（DOI） | — | 本次 top-8 无跨源重复，多源率 0% |

字段级完整率：`title/authors/year/sources/publication/paper_url/identifiers` 均 100%，
`abstract` 87.5%（1 条缺失）。

### 3.2 下载模块

| 指标 | 结果 | 分子/分母 | 口径 |
|---|---|---|---|
| 下载成功率 | **100%** | 2/2 | 固定 arXiv ID，受控 fixture |
| PDF 有效率 | **100%** | 2/2 | magic + EOF + 页数 + 文本层深检 |
| 重复下载率 | **0%** | 0 新增文件 / 2 | 第二轮全部 `skipped`，0 请求 |
| 平均大小 | 1.43 MB | — | 2.21MB + 0.78MB |
| 下载耗时 | 3.8s | — | 串行、遵守 3s/域名间隔 |

### 3.3 解析模块

| 指标 | 结果 | 分子/分母 | 口径 |
|---|---|---|---|
| 字段提取准确率 | **100%** | 7/7 | 标注关键词命中即算对（5 个 Attention 字段 + 2 个 UNIALIGN 字段） |
| JSON 结构有效率 | **100%** | 2/2 | `json.loads` 成功且 `PaperAnalysis.model_validate` 通过 |
| 证据页码精确率 | **77.8%** | 14/18 | 模型标注页 == 原文实际命中页 |
| 证据可定位率 | **94.4%** | 17/18 | 引文能在 PDF 中定位（允许页码偏差） |
| 标题/作者/页数准确率 | 100% | 2/2 | 与 gold 一致 |
| 章节/参考文献达标率 | 100% | 2/2 | ≥20/≥25（Attention）、≥8/≥20（UNIALIGN） |

页码偏差的 3 条全部是"标注第 1 页、实际第 2 页"，集中在引言段落。
根因是送入模型的上下文只标了**章节起始页**（`[[PAGE section.page_start]]`），
跨页章节内的句子无法定位到具体页。这是提示词上下文的结构性限制，不是模型乱写。
UNIALIGN 有 1 条引文未定位到：PDF 原文是跨行断词 `arbi-\ntrary`，
模型抄成了 `arbi-try`（漏了 `trary`），按规则标为"未通过核验"，不计入事实。

### 3.4 分类模块

| 指标 | 结果 | 分子/分母 | 口径 |
|---|---|---|---|
| 一级分类准确率 | **100%** | 2/2 | 与 gold 一级一致 |
| 二级分类准确率 | **50%** | 1/2 | UNIALIGN 的 `Multimodal Learning` 不在体系内 |
| 联合准确率 | 50% | 1/2 | 一级且二级都对 |
| 需人工修正率 | **50%** | 1/2 | 一级错或二级不可接受即算"需改" |
| 多标签合理率 | **100%** | 2/2 | 非空、同类型无重复、无路径名标签、每类 ≤10 |
| 受控标签占比 | **21.1%** | 4/19 | 受控词表命中的标签 / 全部标签 |
| 平均标签数 | 9.5 | 19/2 | 关键词 5/3、方法 3/4、应用 1/3 |

`Multimodal Learning` 缺失是**分类体系**的问题，不是模型把类别判错：
模型给出的路径是 `Machine Learning / Multimodal Learning`，一级正确，
二级因体系没有该节点而进入待确认。补节点后该篇可自动通过（需同步更新 gold）。

### 3.5 自动化工作流

| 指标 | 结果 | 说明 |
|---|---|---|
| 端到端成功率 | **100%**（1/1） | 候选 4 → 下载 1 → 分析 1 → 分类 1 → 入库 1 |
| 单篇处理时间 | **77.5s** | 另一次手工运行为 82.0s，区间 77.5–82.0s |
| 阶段耗时（82s 那次） | 意图 5.7s / 检索 1.9s / 下载 2.7s / 分析 52.7s / 分类 19.0s / 入库 0.1s | 分析占 64%，分类占 23% |
| 失败恢复 | **通过** | 非交互运行停在人工确认，退出码 3；`--resume` 续跑退出码 0，未重复检索 |
| 数据源降级 | **通过** | arXiv 403 时自动回退 OpenAlex + Crossref，结果标 `source_fallback=true` |
| 单篇失败隔离 | 通过（单测） | 下载/分析失败不阻断其余论文，报告仍生成 |

工作流 8 节点：`parse_query → search_papers → review_candidates → download_papers
→ analyze_papers → classify_papers → save_to_library → generate_summary`。
`save_to_library` 是入库闸门（登记 + 文件 + 路径一致 + 有分析结果），不是再写一次库。

### 3.6 RAG

| 指标 | 结果 | 分子/分母 | 口径 |
|---|---|---|---|
| 检索召回率 | **100%** | 4/4 | 证据页码与标注页有交集 |
| 引用准确率（可核验） | **100%** | 6/6 条事实 | 每条事实至少 1 条引文，且引文能在原文定位 |
| 拒答准确率 | **100%** | 2/2 | 负例必须 `answerable=false` |
| 拒答稳定性 | **10/10** | 2 负例 × 5 次 | 修复后重复运行 |
| 内容命中率 | 100% | 4/4 | 答案含预期关键词（6/28.4/Adam/8） |
| 平均响应时间 | 8.1s | 6 问 | 含中文→英文检索翻译的一次模型调用 |

引用"可核验"只证明引文真实存在，不证明引文支持结论。为避免把这个指标
说成"语义正确率"，报告单独标注：**引文存在性校验** ≠ **语义蕴含校验**。
本阶段新增的数值校验（结论里的数字必须出现在引文中）拦住了"28.4 写成 38.4"
这类最危险的错误，但"把'其他模态'说成'视频'"仍无法自动识别（见 KNOWN_ISSUES）。

---

## 四、测试中发现并修复的缺陷

> 原则：先复现、再定位根因、最小化修改、跑回归。下面每条都有"修复前现象"与"修复后验证"。

### 4.1 中文问句的翻译检索被整段丢弃（高）

- **现象**：问"训练使用的是什么优化器？"，检索证据页为 `[2,11,1,6,10,5]`，
  第 7 页的 Adam 段落完全缺失，问答拒答。
- **定位**：`app/assist/qa.py` 先检索中文（分数约 0.18），再翻译成英文检索
  （`optimizer used for training`，第 7 页排第 1，分数 0.52），
  但 `merge_evidence` 按"第一组优先、跨组追加"截断到 k=6，第二组高分证据全被截掉。
- **修复**：`merge_evidence` 改为按 `score` 降序稳定排序后再截断。
- **验证**：同一问题现在答"Adam"并引用第 7 页；RAG 检索召回 75% → 100%。

### 4.2 RAG 工具读的是旧库（高）

- **现象**：`rag_paper_qa` 对生产库中确实存在的论文回答"论文中未找到依据"。
- **定位**：工具调用 `app.rag.qa_chain`（旧栈，读 `paper_registry.sqlite` +
  旧向量写入方式），而论文实际登记在 `paper_registry_v2.sqlite`；旧登记表 0 行。
- **修复**：`app/tools/paper_tools.py::rag_paper_qa` 改走 `app.assist.qa.QAService`
  （v2 库 + 带 `paper_id` 的向量 + 逐条引用校验），输出格式保持"结论/引用/原文"。
- **验证**：同一问题返回"编码器由 6 层堆叠而成，第 2 页"，引用校验通过；
  负例仍正确拒答。

### 4.3 论文注册表连接不关闭（高，Windows）

- **现象**：临时目录清理时报 `PermissionError: [WinError 32] ... corpus.sqlite`。
- **定位**：`data/database/paper_registry.py::_connect` 返回裸连接，9 处调用都用
  `with self._connect() as conn`；`sqlite3.Connection` 的上下文管理器只提交事务，
  **不关闭连接**，文件句柄留到 GC。
- **修复**：改为 `@contextmanager`，`finally: connection.close()`，与各 store 一致。
- **验证**：新增回归用例"用完立即删除库文件"，通过；全量 374 用例通过。

### 4.4 `--db` 隔离不完整（中）

- **现象**：`run_analysis --db 副本.sqlite` 时，分析结果写副本，但论文元数据仍从
  生产库读；副本里的论文会被判"不存在"或读到同 ID 的另一篇。
- **定位**：`run_analysis` 只把 `--db` 传给 `AnalysisStore`，`AnalysisService`
  的 `registry` 仍是默认 `PaperRegistry()`；`run_classification` 同样问题。
- **修复**：两个 CLI 都用 `PaperRegistry(args.db)` 构造并注入 service。
- **验证**：隔离语料（2 篇、独立库）完成分析/分类，生产库零写入。

### 4.5 年份被数据集年份污染（中）

- **现象**：Attention（NeurIPS 2017）在库中记为 `year=2014`。
- **定位**：PDF `creationDate` 为空，回退到"正文前 5000 字第一个年份"，
  命中摘要里的 "WMT 2014"。
- **修复**：新增 `infer_publication_year()`，按 `creationDate → arXiv 编号 →
  会议/版权年份` 顺序推断；拿不准返回 `None`，不再猜。
- **验证**：Attention → 2017，UNIALIGN → `None`（PDF 内无年份线索）；
  生产库该行已修正为 2017。新增 6 条单元测试。

### 4.6 评测指标本身的口径错误（中）

- **JSON 结构有效率**：原实现统计"章节数 > 0"，与 JSON 无关。改为
  `json.loads` + `PaperAnalysis.model_validate` 双检查，输出解析率/Schema 率。
- **RAG 隔离**：`run_all` 把 `chroma_dir` 固定传 `None`，评测副本的库配生产向量库，
  会得到"库里 A 论文、检索到 B 论文"的假指标。CLI 新增 `--chroma-dir` 并透传。
- **分类人工修正率**：原报告只有 `needs_review_rate`。新增"金标准口径需修正率"
  与"实际 edited 比例"两个字段，并区分同类型/跨类型重复标签。
- **下载指标**：arXiv 检索不可用时原实现直接 `skipped`。改为固定 arXiv ID
  fixture，并标 `fixture_used=true`，让"下载能力"与"检索可用性"分开评估。

### 4.7 其他小修

| 问题 | 修复 |
|---|---|
| 入库服务把 DB/Chroma 路径写死，无法构建隔离语料 | `PaperIngestionService(db_path, chroma_dir)` + CLI `--db/--chroma-dir`，默认行为不变 |
| 分类 `--show` 在人工确认后仍显示"待确认原因" | 改为"历史待确认原因"（`needs_review=0` 时） |
| RAG 拒答文案重复两行 | 原因已以"论文中未找到依据"开头时不再加前缀 |
| arXiv 旧式编号（`hep-th/9711200`）无法推断年份 | 增加旧式编号正则 |

---

## 五、测试结论

1. **功能完整性**：13 项功能全部可运行，无阻塞性缺陷。核心链路
   （搜索 → 下载 → 解析 → 分析 → 分类 → 入库 → 检索/问答/比较）已打通。
2. **指标水平**：搜索/下载/解析/工作流/RAG 的主指标在 77%–100% 区间；
   分类二级准确率 50% 是分类体系缺节点导致，不是模型失效。
3. **工程质量**：0 循环依赖、0 裸 `except`、0 工具重名；主要短板是日志
   （335 处 `print` vs 1 个 logging 模块）与数据库迁移（无版本化机制）。
4. **未完成项**：生产库的 43 条重复向量 + 79 条孤儿向量仍未处理（破坏性操作，
   需用户确认）；旧栈的 4 个知识库工具仍指向 v1 库（见 KNOWN_ISSUES）。

### 遗留风险（必须与结论一起读）

- 样本量小（2 篇论文、6 个问答），比例指标不能外推为总体性能。
- 评测 gold 由项目内编写，存在标注者偏差；去重用例尤其明显（F1=1.0 只说明
  "实现符合这 14 条约定"）。
- arXiv API 403 是外部环境问题，换网络/时间可能恢复；恢复后应重跑搜索与
  工作流的 arXiv 路径。
- RAG 的"引用准确率"是引文存在性，不是语义蕴含；后者仍依赖人工抽查。

---

## 附录 A：单元测试分布

| 文件 | 用例数 | 覆盖模块 |
|---|---|---|
| `test_discovery.py` | 53 | 元数据契约、四源客户端、去重、搜索编排 |
| `test_download.py` | 66 | 下载状态机、校验、路径布局、并发、重试 |
| `test_analysis.py` | 43 | 解析、章节切分、证据核验、Schema |
| `test_classification.py` | 55 | 分类体系、路径解析、标签归一、人工修改 |
| `test_library.py` | 49 | 检索、删除一致性、向量修复、健康检查 |
| `test_workflow.py` | 42 | 图路由、状态合并、失败隔离、断点 |
| `test_assist.py` | 52 | 引用校验、问答、比较、深度阅读 |
| `test_llm_client.py` | 5 | JSON 清洗、重复循环重试 |
| `test_services.py` | 9 | 年份推断、路径注入、连接关闭 |
| **合计** | **374** | 全部通过（30.7s） |

## 附录 B：最终评测产物

| 文件 | 内容 |
|---|---|
| `data/eval/stage8/eval_results_final.json` | 全部指标原始数据（含逐条明细） |
| `data/eval/stage8/final_eval.log` | 评测运行日志 |
| `data/eval/stage8/analysis.log` | 2 篇论文的分析日志（93s / 102s） |
| `data/eval/stage8/classification.log` | 分类日志 |
| `data/eval/stage8/compare.md` | 多论文比较产物 |
| `data/eval/coverage_final.txt` | 覆盖率明细 |
| `data/eval/full_test_run3.log` | 374 用例回归日志 |
