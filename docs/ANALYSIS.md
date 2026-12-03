# ANALYSIS.md — 论文解析与结构化分析（阶段 3）

把已下载的 PDF 变成**结构化的、可核查的**研究信息：章节与页码、10 个结构化字段、
每条结论的原文证据。**不做问答**（问答属 `app/rag/`，不在本阶段）。

---

## 1. 模块与职责

```
app/analysis/
├── schemas.py          Pydantic 数据契约（ParsedPaper / PaperAnalysis / AnalysisField）
├── pdf_parser.py       PyMuPDF 解析：标题/作者/摘要/章节/参考文献/页码 + OCR 扩展接口
├── paper_analyzer.py   LLM 交互：JSON 约束解码、输出清洗、Schema 校验、失败重试
├── analysis_service.py 编排：解析 → 抽取 → 证据核验 → 落库；批量与状态查询
├── store.py            持久化：data/parsed/*.json + paper_analysis 表
└── run_analysis.py     CLI
prompts/paper_structured_analysis.txt   抽取提示词（版本化：structured-v1）
```

### 复用了什么（不重复造轮子）

| 已有的 | 复用方式 |
|---|---|
| `app/rag/pdf_loader.load_pdf` | **页级文本提取唯一入口**，`pdf_parser.load_page_texts` 直接调用它 |
| `PaperIngestionService._extract_metadata` | 标题/作者/摘要的既有启发式，作为基础值再叠加结构解析 |
| `app/llm/client.OllamaClient` | 扩展了 `format` / `think` / `num_predict` 参数，原 `generate(prompt)` 行为不变 |
| `app/analysis/paper_analyzer.PaperAnalyzer` | 保留原 `analyze(title, abstract)`；新增 `analyze_structured(parsed)` |
| `data/database/paper_registry.PaperRegistry` | 论文元数据仍由它管理，本模块只读 |

---

## 2. PDF 解析

### 输出（`ParsedPaper`）

| 字段 | 说明 |
|---|---|
| `title` / `authors` | 标题、作者列表（PDF 元数据优先，缺失时回退首页文本，并记 warning） |
| `abstract` / `abstract_pages` | 摘要及其页码 |
| `sections` | 章节：`heading` / `level` / `page_start` / `page_end` / `text` / `truncated` |
| `references` | 参考文献条目（按 `[n]` 或空行切分） |
| `page_count` / `empty_pages` / `needs_ocr` | 页数、无文本层页码、是否需要 OCR |
| `warnings` | 所有降级与异常都记录在此，不静默 |

### 章节识别：三条规则 + 一条后置校验

1. **编号标题**：`1 Introduction` / `2.1 Method` / `3.2.1 Details`；
   编号首段 ≤ 30（排除表格里的 `96.5. ConvNeXt`）。
2. **强标题词**：`Abstract` / `Introduction` / `References` 等几乎不可能作他用的词。
   弱标题词（`Model`、`Results`）**不单独成立**——CVPR 论文里满页图注都叫 "Model"。
3. **字号规则**：显著大于正文中位数、2 词以上、Title Case、无数字、不像作者行。

**后置校验**：一级章节编号必须递增（差值 1~3），二级章节的父编号必须与当前一级一致。
据此剔除「图注里的 `1. Expert Grouping`」「表格里的 `2. CLIP`」。

> 被剔除的伪章节不会丢正文：其文本**并入上一个保留章节**。
> 伪章节的边界是错的，但它圈住的（表格/图注）文字仍是论文内容。

### 实测效果（真实论文）

| 论文 | 页数 | 章节 | 参考文献 | 结果 |
|---|---|---|---|---|
| Attention is All You Need | 11 | 24 | 32 | Abstract → 1~7 及 3.1/3.2.1/5.1… 全部正确，含 Acknowledgements |
| UNIALIGN (CVPR 2025) | 12 | 18 | 106 | 1~5 及 3.1-3.3 / 4.1-4.8 正确；过滤掉 5 个表格伪章节 |

### OCR 扩展接口（仅接口，不内置 OCR）

```python
class OcrEngine(Protocol):
    name: str
    def available(self) -> bool: ...
    def extract_page_text(self, pdf_path, page_number, *, dpi=200) -> str: ...

parsed = parse_pdf(path, ocr_engine=MyPaddleOcr())   # 不传则标记 needs_ocr
```

无文本层的页会被记录在 `empty_pages`；整篇无文本时 `needs_ocr=True`，**不调用模型**，
状态记为 `skipped`，等 OCR 能力接入后再处理。当前阶段不引入 OCR 依赖。

---

## 3. 结构化抽取（10 个字段）

字段：`research_problem` / `research_motivation` / `methodology` / `model_architecture` /
`dataset` / `evaluation_metrics` / `experimental_results` / `contributions` /
`limitations` / `research_field`。

统一形状（Pydantic `AnalysisField`）：

```json
{
  "summary": "一句话概括或 null",
  "items": ["条目1", "条目2"],
  "pages": [1, 2],
  "evidence": [{"quote": "原文连续片段", "page": 1}],
  "verified": true
}
```

- **缺失即空**：`summary=null`、`items=[]`、`pages=[]`、`evidence=[]`；禁止"可能/推测"填充。
- **`verified` 由核验阶段写**，模型不输出；`null` 表示无可核验证据（不是"错误"）。

### 稳定性措施

| 措施 | 解决的问题 |
|---|---|
| `format="json"` | 让 Ollama 做约束解码，避免模型输出散文 |
| `think=False` | Qwen3 的思维链会污染 JSON，必须关闭 |
| 去思维链 → 去代码围栏 → 截首尾花括号 | 模型仍可能输出 ```json 包裹或前后缀说明 |
| Pydantic 校验 + **带错误信息重试** | JSON 非法/字段结构错时重试（默认 1 次） |
| `done_reason == "length"` 检查 | 输出被截断时写入 warning，不把半截 JSON 当结果 |
| 缺失字段记 warning | 4B 模型偶尔漏字段，按空值处理但**让缺失可见** |

### 上下文构造（`build_llm_context`）

不是"整篇塞进去"，而是：**摘要 + 章节按重要性排序后分配字符预算**（默认 24000 字符），
每段前插入 `[[PAGE n]]` 标记，模型据此填 `pages`。
Related Work / Appendix 等低优先章节先被截断。

---

## 4. 证据核验（"不许把推测当事实"的可验证手段）

提示词只能**请求**模型别编，核验才能**发现**它编。所以每条 `evidence.quote` 都会回查原文：

1. 引文 < 15 字符 → 不通过（短句在哪儿都能匹配，核验无意义）；
2. 在模型标注页匹配；
3. 其余单页匹配（命中则注明"实际位于第 N 页"）；
4. **跨页拼接**匹配：先原文拼接，再剥离页码/图注行后拼接；
5. 都不中 → 不通过，注明"可能被改写、翻译或拼接了不相邻段落"。

匹配前做 NFKC 归一 + 只保留字母数字。三个实测过的干扰源：

| 干扰 | 例子 | 处理 |
|---|---|---|
| 连字 | PDF 里是 `ﬁrst`（U+FB01） | NFKC → `first` |
| 跨页断词 | 第 2 页末 `position-`，第 3 页首 `wise` | 跨页拼接 |
| 页眉页脚插在句中 | 页码 `2` + `Figure 1: ...` 插在两句之间 | 剥离噪声行后拼接 |

**代价（须明确）**：核验通过只代表"这段文字确实出现在论文中"，
不代表逐字符无误——`2014` 与 `2.014` 会被判为同一段（标点差异被归一）。
这是为保证"真证据不被误杀"所做的取舍。

### 为什么要有 `--reverify`

`verified` 标记是分析时写死的，而核验规则会持续改进（上面三个干扰源就是改进出来的）。
没有独立入口，改一次规则就要重跑一次大模型（每篇 1~3 分钟）。
`--reverify` 只重跑核验（实测 0.3 秒/篇），不调用模型。

---

## 5. 持久化

| 内容 | 位置 | 理由 |
|---|---|---|
| 解析产物（章节正文全文） | `data/parsed/{paper_id}.json` | 体积大、变动少；库只存路径，避免几万字正文进 SQLite |
| 结构化分析 | SQLite `paper_analysis` 表 | 需按 paper_id 查询/统计/join |

`paper_analysis` 关键字段：`parse_status`、`analysis_status`、`model`、`prompt_version`、
`page_count`、`filled_fields`、`evidence_valid`、`parsed_path`、`analysis_json`、`error_message`。

- 与 `papers` 表**同库**，通过 `paper_id` 关联；**不新建论文登记系统**。
- **不改 `papers.index_status`**：那是"向量索引状态"，与"文本解析状态"语义不同，
  混用会让下游对 `indexed` 产生歧义。

状态值：

```
parse_status    : pending / parsed / needs_ocr / failed
analysis_status : pending / ok / skipped / failed
```

---

## 6. 使用

```bash
# 只解析（先确认章节切分是否正确，不调模型）
python -m app.analysis.run_analysis --paper-id P-9c7de4a7b12a --parse-only

# 完整分析（约 1~2 分钟/篇，取决于页数与机器）
python -m app.analysis.run_analysis --paper-id P-9c7de4a7b12a

# 批量处理库里尚未分析的论文
python -m app.analysis.run_analysis --pending --limit 5

# 核验规则更新后，只重跑核验（秒级）
python -m app.analysis.run_analysis --paper-id P-9c7de4a7b12a --reverify

# 查看结果与状态
python -m app.analysis.run_analysis --show P-9c7de4a7b12a
python -m app.analysis.run_analysis --status
```

编程接口：

```python
from app.analysis.analysis_service import AnalysisService
service = AnalysisService()
outcome = service.analyze("P-9c7de4a7b12a")        # 返回状态摘要，不抛异常
analysis = service.load_analysis("P-9c7de4a7b12a")  # 完整结构化结果
```

前置条件：本地 Ollama 运行中且已拉取 `qwen3:4b`。

---

## 7. 实测记录（真实执行）

环境：`D:\anaconda3\envs\local-agent\python.exe`（PyMuPDF 2.2 / Ollama 0.40.19 / qwen3:4b）

以 *Attention Is All You Need*（11 页）为样本，隔离目录/库执行：

| 项 | 结果 |
|---|---|
| 解析 | 24 章节、32 条参考文献、正文 31753 字符、摘要 975 字符（p1） |
| 结构化抽取 | **9/10 字段非空**；`limitations` 正确留空（原文确实未讨论局限） |
| 耗时 | 首次 75.5s（含模型加载）；核验重跑 0.3s |
| 证据核验 | **9/9 通过**，其中 2 条自动纠正页码偏差（标注 p1 → 实际 p2）、1 条跨页（p2–p3） |
| 输出示例 | `dataset`: WMT 2014 English-German（p7）；`evaluation_metrics`: BLEU（p1）；`experimental_results`: 28.4 BLEU（p1） |

值得注意的一点：模型把 `WMT 2014` 抄成了 `WMT 2.014`。
核验将其判为通过（标点归一），但字段摘要中的年份是正确的 —— 这正是第 4 节所述取舍的具体例子。

---

## 8. 已知限制

1. **双栏排版**：PyMuPDF 的阅读顺序在多栏论文上偶有交错，导致句子被别的栏打断。
   跨页/跨栏证据核验已部分缓解，但章节正文顺序不保证与阅读顺序完全一致。
2. **公式与表格**：公式被抽成零散符号，表格被抽成逐行文本；
   表格数字可能被误当章节标题（已通过编号上限与递增性过滤大量排除）。
3. **参考文献切分**：按 `[n]`/编号/空行切分，格式特殊的期刊（如 author-year）可能切得不准。
4. **单章节截断**：单节超过 20000 字符会截断并标记 `truncated`；参考文献超长亦然。
5. **4B 模型的抽取质量**：字段可能过于简略或漏字段；已用「缺失可见 + 证据核验」兜底，
   但不等于达到人工阅读质量。换更大模型只需改 `OllamaClient(model=...)`。
6. **不做跨文献比较/问答**：本阶段只产出单篇结构化结果。
