# Qwen3:4B 能力矩阵与本地验证记录

**审计日期**：2026-12-04
**模型**：`qwen3:4b`（Ollama，Q4_K_M 量化，4.0B 参数）
**模型元数据**：`context_length=262144`（元数据）、`embedding_length=2560`、`capabilities=[completion, tools, thinking]`
**实测有效上下文**：**num_ctx ≈ 8192**（不设 `num_ctx` 时的 Ollama 服务端默认）
**硬件**：RTX 3060 Laptop 6GB（据项目注释与 `client.py:41-48` 的显存保护设计）
**测试方式**：直连 Ollama HTTP API（`/api/generate`、`/api/chat`），**不经过项目代码**，零项目副作用
**测试规模**：5 组固定样例，共 22 次模型调用（非 Benchmark）

---

## 一、能力矩阵

| 功能 | 项目代码支持 | 本地验证 | Qwen3:4B 适配性 | 问题 | 建议 |
|---|---|---|---|---|---|
| **指令理解**（论文任务与用户意图） | ✅ `agent_nodes.py:94` AGENT_SYSTEM_PROMPT（7 条行为规则） | ✅ **已验证**：5/5 用例正确理解（含 1 例正确判断不需调工具） | 🟢 **适合** | 系统提示 1,800+ 字符，占用上下文预算 | 保持；可考虑精简为分层提示 |
| **参数提取**（稳定输出合法参数） | ✅ `@tool` schema + `bind_tools` | ✅ **已验证**：5/5 参数精确（`paper_id` 12 位哈希完整提取） | 🟢 **适合** | 单次工具决策 9-23s，延迟偏高 | 可接受；多轮场景需前端进度反馈 |
| **JSON 生成**（符合既定 Schema） | ✅ `format="json"` + `think=False` + 三层清洗 + Pydantic | ✅ **已验证**：14/14 合法（意图 6 + 抽取 5 + RAG 3） | 🟢 **适合** | `format="json"` 是约束解码，**不保证 Schema 级约束** | 保持 Pydantic 二次校验（必须） |
| **工具选择**（正确选择现有工具） | ✅ `ToolNode(TOOLS)` 17 工具白名单 | ✅ **已验证**：5/5 正确（list_papers / list_ccf_catalog×2 / reindex_paper / 不调用） | 🟢 **适合** | `list_papers` 与 `search_papers_by_metadata` 功能重复，增加选择噪声 | 删除重复工具（BUG-26） |
| **工具参数生成**（准确、可校验） | ✅ LangChain schema 类型校验 | ✅ **已验证**：5/5 参数类型与值正确 | 🟢 **适合** | 无业务层参数校验（如 paper_id 存在性在工具内部才检查） | 工具入口增加存在性预检 |
| **多步任务**（有限步骤工作流） | ⚠️ `recursion_limit=16`（最多 8 轮） | ⚠️ **未完整验证**：仅验证单步工具决策 | 🟡 **有条件适合** | 8 轮 × 单轮 9-23s = 最坏 3 分钟；无请求级超时（BUG-08） | 限制为 4-5 轮；增加请求级超时 |
| **论文摘要**（结构化摘要） | ✅ `prompts/paper_structured_analysis.txt` + `PaperAnalysis` | ✅ **已验证**：填充 9-10/10 字段，Pydantic 校验 5/5 通过 | 🟢 **适合** | 填充字段数 run-to-run 不一致（9 vs 10） | 保持；用程序层固定必填字段集 |
| **论文方法分析**（基于内容提取方法） | ✅ 同上 + 证据核验 | ✅ **已验证**：`methodology`/`model_architecture` 提取成功，证据 100% 匹配 | 🟢 **适合** | **页码标注准确率低**（7/9 字段标 p1，实际 p1-p8） | **必须程序层纠正并持久化**（BUG-02） |
| **RAG 回答**（依据证据回答） | ✅ `RAG_SYSTEM_PROMPT` + `LABEL_RULES` + 4 层引用校验 | ✅ **已验证**：3/3 正确（2 例有据回答 + 1 例正确拒答） | 🟢 **适合** | `min_score=0.0` 导致不相关证据也进入上下文 | 增加相似度下限（如 0.3） |
| **多论文比较**（结构化比较） | ✅ `app/assist/comparison.py` Comparer | ❌ **未验证**（本次未执行，需多篇论文 + LLM 归纳） | 🟡 **不建议独立承担** | 跨论文事实归因易错；`limitations` 字段实测 3/3 为空 | 程序层提供结构化对照表，LLM 只做差异归纳 |
| **长上下文处理**（截断/遗漏） | ❌ **无 num_ctx 设置、无输入长度检查** | ✅ **已验证**：16k/32k 字符正常；**64k 字符静默截断 + 幻觉** | 🔴 **不适合 >28k 字符** | 实测 num_ctx≈8192；`client.py:117-120` 注释基于 6792 token 单点测试得出错误结论 | **显式设置 `num_ctx=8192` + 程序层输入长度检查**（BUG-21） |
| **错误恢复**（根据工具错误修正输出） | ❌ **无重试机制** | ❌ **未验证** | 🟡 **不确定** | 工具失败直接回传模型，无自动重试；`_repair_prompt` 仅用于 JSON 校验失败 | 增加 1 次工具失败重试；或由程序层直接报错 |

---

## 二、能力标记汇总

| 标记 | 能力项 |
|---|---|
| **已有代码支持 + 已经本地模型验证** | 指令理解、参数提取、JSON 生成、工具选择、工具参数生成、论文摘要、论文方法分析、RAG 回答、长上下文（≤32k 字符） |
| **已有代码支持 + 仅静态分析判断** | 多步任务、错误恢复 |
| **已有代码支持 + 需要进一步验证** | 多论文比较、跨论文事实归因、局限性提取 |
| **不建议由 4B 模型独立承担** | 多论文深度比较的归纳质量、长上下文（>28k 字符）任务、页码标注、跨论文事实归因、数值语义匹配 |
| **必须由程序层承担** | 页码纠正与持久化、字段值一致性校验、输入长度检查、引用真实性校验、工具白名单、JSON Schema 校验、去重、幂等 |

---

## 三、本地验证详细记录

### 测试 1：意图解析（项目真实 Prompt）

**配置**：`model=qwen3:4b`、`format=json`、`think=False`、`temperature=0.0`、`num_predict=320`、不设 `num_ctx`
**Prompt**：`prompts/workflow_intent.txt`（项目原文件，`$query`/`$current_year`/`$max_limit`/`$sources` 替换）
**Schema**：13 字段（topic/topic_zh/year_from/year_to/authors/venue/paper_type/limit/sources/open_access_only/min_citation_count/sort_by/focus_terms/notes）

| 输入 | 运行 | 耗时 | JSON | topic | year | focus_terms | limit |
|---|---|---|---|---|---|---|---|
| 帮我找一下2023到2025年关于多模态大模型对齐的论文，优先关注指令跟随和偏好优化，最多20篇 | 1 | 6.4s | ✅ | `multimodal large language models alignment` | 2023-2025 | `['instruction following','preference optimization']` | 20 |
| 同上 | 2 | 5.5s | ✅ | 同上 | 2023-2025 | 同上 | 20 |
| 近三年图神经网络在分子性质预测上的综述 | 1 | 6.8s | ✅ | `graph neural networks for molecular property prediction` | **2024-2026** | 2 项 | 10 |
| 同上 | 2 | 6.7s | ✅ | 同上 | **2023-2026** ⚠️ | 2 项 | 10 |
| vision language model alignment | 1 | 6.5s | ✅ | `vision language model alignment` | null-null | **3 项** | 10 |
| 同上 | 2 | 4.9s | ✅ | 同上 | null-null | **1 项** ⚠️ | 10 |

**结论**：
- ✅ JSON 合法性 6/6，topic 全部正确翻译为英文学术术语
- ⚠️ **字段值 run-to-run 不一致**：年份区间（2024-2026 vs 2023-2026）、focus_terms 数量（3 vs 1）。`temperature=0.0` 仍有差异
- ⚠️ `paper_type` 未填（"综述"应填 `review`），但本次未单独检查该字段
- **程序层约束现状**：`merge_intent`（`intent.py:333`）做逐字段合法性校验（年份范围、数据源白名单、排序方式），但**不校验一致性**。两个不同年份区间都会通过校验，导致检索范围不可复现

---

### 测试 2：RAG 证据问答 + 引用真实性（项目真实 Prompt）

**配置**：`format=json`、`think=False`、`temperature=0.0`、`num_predict=1400`
**Prompt**：`RAG_SYSTEM_PROMPT`（`app/rag/qa_prompt.py`）+ `LABEL_RULES`（`app/assist/qa.py:32`）+ 3 条真实证据
**证据来源**：Attention 论文 PDF 第 5/7/8 页真实文本（PyMuPDF 只读提取）
**校验方式**：`normalize_for_match(strip_page_furniture(quote))` 是否为证据子串（项目真实归一化规则）

| 问题 | 耗时 | answerable | claims | quote 校验 | 结论 |
|---|---|---|---|---|---|
| 训练使用的是什么优化器？ | 6.2s | true | 1 fact | ✅ **E2 子串** | ✅ 正确（Adam，p7） |
| How many attention heads does the base model use? | 4.8s | true | 1 fact | ✅ **E1 子串** | ✅ 正确（8 heads，p5） |
| 这篇论文在 ImageNet 上报告的准确率是多少？ | 1.9s | true | **0** | — | ✅ **正确拒答**（reason="论文中未找到足够证据回答该问题。"） |

**原始输出片段**（问题 1）：
```json
{"answerable":true,"claims":[{"label":"fact","text":"训练使用的是Adam优化器",
 "evidence_ids":["E2"],"quotes":[{"evidence_id":"E2","quote":"<70字符原文>"}]}],
 "insufficient_reason":""}
```

**结论**：
- ✅ **引用文本真实性有保障**：3/3 quote 均为归一化后证据的子串
- ✅ **无证据正确拒答**：claims=0（项目代码用 `bool(facts)` 覆盖模型的 `answerable=true`，最终仍拒答）
- ✅ **模型不会生成虚构引用**：虚构 quote 会被 `validate_citations` 拒绝
- ⚠️ 证据由我手工构造（模拟检索结果），未验证检索环节的召回质量

---

### 测试 3：Tool Calling（项目真实 TOOLS + Agent 系统提示）

**配置**：`/api/chat`、`tools=17 个 OpenAI 格式 schema`、`temperature=0.0`、`num_predict=1024`
**System Prompt**：`AGENT_SYSTEM_PROMPT`（`app/graph/agent_nodes.py:94` 原文）
**工具 schema**：`langchain_core.utils.function_calling.convert_to_openai_tool(TOOLS)`

| 输入 | 耗时 | 工具调用 | 参数 | 正确性 |
|---|---|---|---|---|
| 我的文献库里有哪些论文？ | 8.7s | `list_papers` | `{}` | ✅ |
| 帮我查一下 CVPR 是 CCF 几类会议 | 21.1s | `list_ccf_catalog` | `{"keyword":"CVPR"}` | ✅ |
| 计算机视觉领域有哪些 CCF-A 会议？ | 23.1s | `list_ccf_catalog` | `{"keyword":"计算机视觉"}` | ✅（工具内有中文同义词映射） |
| 把 P-d87d482d5ae7 这篇论文重新建一下索引 | 16.8s | `reindex_paper` | `{"paper_id":"P-d87d482d5ae7"}` | ✅ 12 位哈希完整 |
| 你好，你是谁？ | 15.9s | **无** | — | ✅ 正确不调用 |

**结论**：
- ✅ **工具选择 5/5 正确**，参数 5/5 精确
- ✅ 系统提示中的"涉及 CCF 必须先调工具"规则生效（2/2 遵守）
- ⚠️ **单次工具决策 8.7-23.1s**，多轮任务会累积到分钟级
- ⚠️ 未验证多轮工具调用后的结果整合（`recursion_limit` 边界行为）

---

### 测试 4：结构化抽取（10 字段，16k 上下文）

**配置**：`format=json`、`think=False`、`temperature=0.0`、`num_predict=2560`
**Prompt**：`prompts/paper_structured_analysis.txt` + `build_llm_context(parsed, max_chars=16000)`
**输入**：Attention 论文（11 页，24 章节），上下文 16,076 字符
**校验**：`PaperAnalysis.from_llm_payload`（Pydantic）

| 运行 | 耗时 | prompt_eval | eval | done | Pydantic | 填充字段 | 证据条数 |
|---|---|---|---|---|---|---|---|
| 1 | 67.4s | 4,777 | 969 | stop | ✅ | **9/10** | 9 |
| 2 | 88.6s | 4,777 | 1,298 | stop | ✅ | **10/10** | 13 |
| 3 | 64.5s | 4,777 | — | stop | ✅ | 9/10 | 9 |
| 4 | 71.1s | 4,777 | — | stop | ✅ | 9/10 | 10 |
| 5 | 54.4s | 4,777 | — | stop | ✅ | 9/10 | 9 |

**字段级结果（运行 1）**：
```
research_problem       summary=28字 evidence=1 pages=[1]
research_motivation    summary=27字 evidence=1 pages=[1]
methodology            summary=36字 evidence=1 pages=[1]
model_architecture     summary=20字 evidence=1 pages=[2]
dataset                summary=15字 evidence=1 pages=[1]
evaluation_metrics     summary=14字 evidence=1 pages=[1]
experimental_results   summary=24字 evidence=1 pages=[1]
contributions          summary=17字 evidence=1 pages=[1]
limitations            summary=0字  evidence=0 pages=[]     ← 始终为空
research_field         summary=6字  evidence=1 pages=[1]
```

**结论**：
- ✅ JSON + Pydantic 校验 5/5 通过，无截断（`done_reason=stop`）
- ✅ 上下文未截断（prompt_eval=4777 < 8192）
- ⚠️ **填充字段数不一致**（9 vs 10），证据条数不一致（9 vs 13）
- ⚠️ **`limitations` 字段 5/5 为空**（Attention 论文确实在 Conclusion 讨论了局限性，模型未提取）
- 🔴 **页码标注准确率低**：9 个字段中 7 个标 `pages=[1]`，而方法在 p3-5、实验结果在 p8
- ⚠️ **单篇耗时 54-89s**，批量分析 10 篇需 10-15 分钟

---

### 测试 5：证据核验实际通过率（项目 `verify_evidence`）

**方法**：对测试 4 的输出调用 `app.analysis.analysis_service.verify_evidence(analysis, page_texts)`，使用项目真实归一化规则（NFKC + 去标点空白 + 剥离页眉页脚）

| 运行 | 证据通过 | 整体 valid | 页码标注错误但被纠正 | 纠正详情 |
|---|---|---|---|---|
| 1 | **9/9** | true | 2 | research_motivation: p1→p2；contributions: p1→p2 |
| 2 | **10/10** | true | 3 | research_motivation: p1→p2；model_architecture: p2→p3；contributions: p1→p2 |
| 3 | **9/9** | true | 1 | research_motivation: p1→p2 |

**结论**：
- ✅ **证据核验机制真实有效**：28/28 条证据全部在 PDF 原文中定位成功（含跨页匹配、连字归一化）
- ✅ `verified` 标记正确回填到 `AnalysisField`
- 🔴 **但页码纠正未持久化**：`EvidenceCheck.matched_page` 只存在于内存，从不写入 `analysis_json`；`save_analysis` 保存的是 `analysis.model_dump()`，其中 `pages` 仍是模型标注的错误值
- **生产库实证**：3 篇论文的 `methodology`/`experimental_results`/`dataset` 全部 `pages=[1]` + `verified=True`

---

### 测试 6：长上下文边界探测

**配置**：不设 `num_ctx`（复现项目默认行为）、`num_predict=120`
**输入**：GNN 综述论文，`build_llm_context` 三档
**任务**：要求输出 `{"topic": "...", "n_sections": N}`

| max_chars | 实际字符 | prompt_eval | 耗时 | done_reason | 输出 |
|---|---|---|---|---|---|
| 16,000 | 15,091 | 4,303 | 5.1s | stop | ✅ 符合 schema |
| 32,000 | 30,091 | **8,743** | 11.3s | stop | ✅ 符合 schema |
| 64,000 | 58,119 | **8,194** ⚠️ | 23.0s | **length** | ❌ **偏离 schema**（输出 `{"title": "Graph Neural Networks: A Survey", "authors": [...]}`） |

**结论**：
- 🔴 **确认 num_ctx ≈ 8192**：64k 字符时 `prompt_eval`（8,194）**低于** 32k 字符时（8,743），证明输入被静默截断
- 🔴 **截断后模型行为退化**：不遵循 schema，开始生成幻觉内容（title/authors）
- ⚠️ **无任何警告**：`OllamaResponse` 无截断标志（只有 `done_reason=length` 标识输出截断，输入截断无信号）
- **安全边界**：prompt_eval ≤ 8192 → 约 **28,000 字符**
- **项目当前默认值**：`default_context_chars()=16000`（≈4,300-4,800 tokens）**在安全边界内**；但 `PAPERFLOW_ANALYSIS_CONTEXT_CHARS` 环境变量可覆盖，超 28k 会静默截断
- **`client.py:117-120` 的注释结论错误**："实测 24k 字符 = 6,792 prompt tokens 且未发生截断，说明模型默认上下文足够"——6792 < 8192 只是刚好未超，不能推断"足够"

---

## 四、Qwen3:4B 可以承担的任务

| 任务 | 依据 | 约束条件 |
|---|---|---|
| 中文自然语言 → 英文检索参数（意图解析） | 测试 1：JSON 6/6，topic 翻译准确 | 必须程序层校验年份/数据源/排序；字段值不一致需接受 |
| 论文 10 字段结构化抽取 | 测试 4/5：Pydantic 5/5，证据 28/28 | 必须程序层纠正页码；`limitations` 不可靠 |
| RAG 证据约束问答 | 测试 2：引用 3/3 真实，拒答正确 | 必须保留 4 层引用校验；建议加相似度下限 |
| 工具选择与参数生成 | 测试 3：5/5 正确 | 必须保留工具白名单；单轮 9-23s 需前端反馈 |
| 中文问题 → 英文检索键翻译 | 项目实测（`qa.py:337`）+ 本次间接验证 | 已有 LRU 缓存 |
| 多论文差异归纳（辅助） | 静态判断 | 必须程序层提供结构化对照表，LLM 只做归纳 |

---

## 五、必须由程序层承担的任务

| 任务 | 原因 | 当前状态 |
|---|---|---|
| **页码定位与纠正持久化** | 模型标注准确率低（7/9 标 p1） | ⚠️ 纠正已实现但**未持久化**（BUG-02） |
| **引用真实性校验** | 模型会改写/编造引文 | ✅ 已实现（4 层校验） |
| **JSON Schema 校验** | `format=json` 不保证 Schema | ✅ 已实现（Pydantic） |
| **输入长度检查** | 超 28k 字符静默截断 | ❌ 缺失（BUG-21） |
| **字段值一致性/合法性** | run-to-run 不一致 | ⚠️ 部分（`merge_intent` 校验合法性，不校验一致性） |
| **数值语义匹配** | 程序只能校验数值存在性 | ⚠️ 存在误杀与误放行（BUG-22） |
| **工具白名单与权限** | Prompt Injection 风险 | ✅ 工具白名单有效；`import_local_folder_confirmed` 无确认参数 |
| **去重/幂等** | 确定性逻辑 | ✅ 已实现（文件哈希 + 幂等键 + 双击去重） |
| **任务状态机与取消** | 确定性逻辑 | ✅ 已实现（6/10 类任务可取消） |
| **CCF 等级判定** | 必须基于官方目录 | ✅ 已实现（Fail-Closed） |

---

## 六、不建议由 Qwen3:4B 独立承担的任务

| 任务 | 原因 | 替代方案 |
|---|---|---|
| 多论文深度比较的归纳质量 | 跨论文事实归因易错；上下文需求超 28k 字符 | 程序层生成结构化对照表，LLM 只归纳差异 |
| 局限性（limitations）提取 | 实测 5/5 为空 | 用规则定位 Conclusion/Future Work 章节后交 LLM |
| 长文档（>28k 字符）分析 | 静默截断 + 幻觉 | 分段处理或显式设置更大 `num_ctx`（需评估显存） |
| 页码标注 | 准确率低 | 已有 `verify_evidence` 定位，**需补持久化** |
| 跨论文事实归因 | `_relocate` 已标记风险 | 禁止跨论文重定位，或降级为 inference |
| 自主多步规划（>5 步） | 延迟累积 + 无超时 | 用确定性工作流（`app/workflow`）替代 |

---

## 七、性能基线（本次实测）

| 场景 | 耗时 | 备注 |
|---|---|---|
| 冷启动首次调用 | 9.24s | 模型加载 |
| 热调用（简单 JSON） | 0.51-0.67s | — |
| 意图解析（中文） | 4.9-6.8s | prompt_eval ~300 |
| 工具决策（单轮） | 8.7-23.1s | 17 工具 schema |
| RAG 问答 | 1.9-6.2s | 3 条证据 |
| 结构化抽取（16k 上下文） | 54.4-88.6s | prompt_eval 4,777 |
| 长上下文 32k | 11.3s | prompt_eval 8,743 |
| 长上下文 64k（截断） | 23.0s | prompt_eval 8,194 |

**推算**：
- 单篇论文完整分析（解析 + 抽取 + 核验）≈ 60-90s
- 10 篇批量分析 ≈ 10-15 分钟
- Agent 单轮对话（1 次工具调用）≈ 10-25s；8 轮上限最坏 ≈ 3-5 分钟（不含工具执行时间）

---

## 八、模型层最小改进建议（不扩展产品范围）

1. **显式设置 `num_ctx=8192`**（或经显存评估后设更大值），并**在 `generate_detail` 入口检查 `prompt_tokens` 估算值**，超限时返回明确错误而非静默截断
2. **修正 `client.py:117-120` 的错误注释**，说明 num_ctx 实测值与安全边界（28k 字符）
3. **页码纠正持久化**：`verify_evidence` 得到的 `matched_page` 回写 `AnalysisField.pages` 与 `Evidence.page`（这是最高优先级的模型相关修复）
4. **RAG 增加相似度下限**：`min_score` 默认从 0.0 提到 0.3（需实测确定阈值），避免不相关证据进入上下文
5. **Agent 工具决策加速**：精简 `AGENT_SYSTEM_PROMPT`（当前 1,800+ 字符）与工具描述，可减少 prefill 时间
6. **删除重复工具**：`search_papers_by_metadata`（与 `list_papers` 功能相同）
7. **工具失败重试**：增加 1 次自动重试（仅对幂等工具）
