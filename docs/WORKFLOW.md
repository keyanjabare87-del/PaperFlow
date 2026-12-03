# 阶段 5：自动化工作流（app/workflow/）

把前四个阶段串成一条可观测、可中断、可续跑的流水线。

一句话概括职责：**只编排，不重写**。搜索/下载/解析/分类的业务逻辑仍在
`app/discovery` / `app/download` / `app/analysis` / `app/classification`，
本包只负责把它们连起来、管状态、管失败隔离、管人工确认。

---

## 1. 图结构

```
START
  └─ parse_query                     Qwen 理解意图 → 结构化检索参数（失败降级为规则）
       └─ search_papers              多源召回 → 去重 → 筛选 → 排序（一次调用完成）
            ├─[无候选 / 只检索模式]────────────────────────────┐
            ├─[需人工确认]─ review_candidates ─┐               │
            │                    ├─[驳回]──────────────────────┤
            │                    └─[通过/挑选]─┐               │
            └─[免确认]─────────────────────────┴─ download_papers
                                                     ├─[只下载模式 / 无可下]──┐
                                                     └─[有可用文件]─ analyze_papers
                                                                  ├─[全失败]───┤
                                                                  └─[有结果]── classify_papers
                                                                                   └─ save_to_library
                                                                                        └─ generate_summary → END
```

### 为什么是 8 个节点，而不是需求示例里的 11 个

需求明确要求「不要为了凑节点而拆分简单操作」。以下三处是**故意合并**的，
并给出可核验的理由：

| 需求示例节点 | 实际落点 | 理由 |
|---|---|---|
| `deduplicate_papers`、`filter_papers` | `search_papers` 内部 | `SearchService.search()` 已把「召回→去重→筛选→排序」做成一次原子调用，并回传 `merges`/`drops` 明细。拆成独立节点只能重新跑一遍去重，或得到一个空转节点。去重与筛除数量完整存入 `search_results`，审计能力没有损失。 |
| `parse_pdfs`、`analyze_papers` | `analyze_papers` | `AnalysisService.analyze()` 内部是「解析→抽取→核验→落库」，且会复用解析结果。拆开会导致同一份 PDF 被解析两次（一次为统计、一次为抽取），或在两个节点间传递中间产物。 |
| `review_candidates` 在只检索模式下 | 直接跳过 | 不下载就没有可确认的下游动作，弹确认框只会白停一次。 |

保留为独立节点的，都是**能独立失败、且失败后仍有意义**的边界：

- `parse_query`：模型挂了也要能降级继续；
- `search_papers`：全源失败是终局，需要单独判定；
- `review_candidates`：唯一的暂停/恢复点；
- `download_papers`：逐篇可失败，且失败不影响其余；
- `analyze_papers`：单篇几十秒，是最需要"跳过坏样本"的阶段；
- `classify_papers`：依赖分析结果，分析失败时必须能跳过；
- `save_to_library`：入库前的一致性闸门（见 §4）；
- `generate_summary`：任何一条提前收尾的边都指向它，保证每次都留下可读结论。

---

## 2. 状态字段

`app/workflow/state.py`，与需求的 9 项一一对应：

| 需求字段 | 实现字段 | 说明 |
|---|---|---|
| `user_query` | `user_query` | 用户原话，报告里原样回显 |
| `search_parameters` | `search_parameters` | `SearchQuery.describe()` + `topic_original`/`focus_terms`/`parsed_by`/`intent_notes` |
| `search_results` | `search_results` | 各源条数、去重/筛除计数、源错误、偏好前置数量、run_id |
| `candidate_papers` | `candidate_papers` | `PaperMetadata.to_dict()`，附加 `focus_hits` 标注 |
| `downloaded_papers` | `downloaded_papers` | `DownloadResult.to_dict()`，含 `duplicate` 状态 |
| `analyzed_papers` | `analyzed_papers` | `AnalysisOutcome.to_dict()` + `pdf_path` |
| `classified_papers` | `classified_papers` | `ClassificationOutcome.to_dict()` + 证据统计 |
| `failed_papers` | `failed_papers` | 跨阶段累积，带 `stage`/`stage_label`/`reason` |
| `execution_summary` | `execution_summary` | 计数、分阶段耗时、失败分组、待确认清单、报告路径 |

另外 3 个**编排必需**字段：

- `options`：运行选项。路由函数靠它决定"检索完是否继续"，所以必须进状态，
  不能只放闭包——否则同一张图无法跑不同模式。
- `stage_status`：`{阶段: {status, label, started_at, finished_at, seconds, detail}}`。
  这是「记录每个阶段执行状态」的落点，也是 `--status` 与报告表格的数据源。
- `current_stage` / `started_at`：一眼看出停在哪、跑了多久。

两个字段带 reducer：`failed_papers` 用 `operator.add`（多节点追加），
`stage_status` 用浅合并（否则后写节点会把前面 7 个阶段记录覆盖掉）。

---

## 3. 执行控制

| 需求 | 实现 | 用法 |
|---|---|---|
| 结果数量可控 | `--limit`（候选上限，硬顶 100）、`--download-limit`、`--analysis-limit` | 逐阶段独立上限 |
| 人工确认候选 | `review_candidates` + `interrupt` | `--auto-approve` / `--no-review` 跳过 |
| 只搜索不下载 | `--mode search` | 检索后直接收尾，候选完整保留 |
| 只下载不解析 | `--mode download` | 下载后直接收尾 |
| 单篇失败不影响其他 | 每个阶段逐篇 `try/except` + 写入 `failed_papers` | 见 §4 |
| 中断后恢复 | `SqliteSaver` 检查点 + `--resume THREAD_ID` | 见 §5 |
| 记录阶段状态 | `stage_status` + `reports/<thread>.md` + `library/runs/<thread>.json` | `--status` / `--list` |

人工确认支持三种决定：`approve`（全部通过）、`reject`（驳回，直接收尾）、
`select`（只保留指定 `paper_id`）。无法识别的决定**按驳回处理并记录原因**——
在"多花钱下载错论文"和"少下一次"之间，选后者。

---

## 4. 失败隔离与入库闸门

**逐阶段的失败语义**（全部写进 `failed_papers`，不抛给图）：

| 阶段 | 失败处理 |
|---|---|
| `parse_query` | 中止并产出总结（没有检索参数无法继续） |
| `search_papers` | 无候选 → 收尾；部分源失败只记录，不影响其余源 |
| `download_papers` | 逐篇独立；`unavailable`/`invalid_pdf`/`failed` 都进失败清单，其余继续 |
| `analyze_papers` | 逐篇独立；异常与"分析未通过"都记录；全失败 → 跳过分类 |
| `classify_papers` | 逐篇独立；全失败 → 跳过入库 |

**`save_to_library` 不是"再写一次库"**，而是入库前的一致性校验。每个阶段
已经各自落库（`papers` / `paper_analysis` / `paper_classification`），这里只核对
四者是否齐全：

1. `papers` 有登记记录；
2. `pdf_path` 指向的文件确实存在；
3. 下载记录与登记表的路径**一致**（不一致说明有一次修复只改了一边，
   下游按登记表读会读空）；
4. `paper_analysis` 有 `analysis_json`。

任一项不满足 → 该篇进 `failed_papers`，**不计入已入库**。通过校验的才写入
`data/library/index.json`（以 `paper_id` 为键合并、原子替换写入）。

> 注意：本阶段**不改 `papers.index_status`**。该字段的语义是"向量索引状态"
> （`pending/processing/indexed/failed`），与分析/入库无关，改它会污染 RAG 侧语义。

---

## 5. 断点续跑

- 整张图挂在 `SqliteSaver`（`data/database/paperflow_checkpoints.sqlite`）上，
  每个节点执行完落一个检查点；
- `--resume THREAD_ID` 会从最后一个完成的节点继续，已完成的节点不会重跑；
- **节点内部的幂等性由各阶段服务自身保证**，图不另存逐篇进度：
  - 下载：`paper_downloads` 里已 `downloaded` 且文件在 → 跳过，零网络请求；
  - 分析：`paper_analysis` 有结果 → 直接读缓存（`from_cache=True`）；
  - 分类：`paper_classification` 有结果 → 直接读缓存。
  所以即便一个节点中途被杀、恢复后整节点重跑，代价也只是查库。

实测（本机）：`--mode download` 在非交互终端停在确认节点 → 进程退出码 3 并打印
`--resume` 提示；`--resume <thread> --auto-approve` 后从确认处继续，未重复检索。

---

## 6. 意图解析（Qwen + 规则）

`app/workflow/intent.py` + `prompts/workflow_intent.txt`

Qwen 只做它比规则更擅长的四件事：

1. **翻译**：`多模态学习` → `multimodal learning`（四个数据源都是英文检索）；
2. **识别偏好**：`优先关注对齐和融合` → `["alignment", "fusion"]`
   （中文词匹配不到英文论文，必须翻译）；
3. **判断质量要求**：`高被引/经典/有影响力` → `min_citation_count`；
4. **识别类型/会议**：`会议论文` → `conference-paper`。

Python 负责校验与兜底：年份合法性（倒置自动对调、越界忽略）、数据源白名单、
`paper_type` 受控词表、`limit` 钳制。**模型给的非法值一律丢弃并留痕**，
而不是把用户的检索条件清空。

模型不可用时降级为规则解析（年份区间/近 N 年/年以来/单一年份、礼貌语与文献类型
词剥离、偏好词提取），并在 `intent_notes` 里写明"未翻译，英文源召回可能偏低"。
**不静默降级**。

### 「优先关注」如何生效

`apply_focus_preference()` 做的是**稳定分组**，不是重新打分：

- 统计每篇论文命中几个偏好词（标题/摘要/关键词/会议名）；
- 按 `(命中数降序, 原顺序)` 重排，命中数相同者保持检索原有顺序。

理由：偏好不是相关性模型的一部分。重新打分要与 `SearchService._rank` 形成两套
口径；稳定分组可解释、可回滚，也不会把弱相关论文抬到强相关论文前面。
`--no-focus` 可关闭。

---

## 7. 工具层（供 Tool Calling Agent）

`app/workflow/tools.py` 暴露两个工具：

| 工具 | 作用 |
|---|---|
| `paperflow_search(query, limit)` | 只检索，返回候选 JSON |
| `paperflow_ingest(query, limit)` | 全流程，返回入库结果 JSON |

两者都以 `require_review=False` 运行（Agent 场景没有人在环）。

**尚未接入现有 agent 图**，原因是 `app/tools/paper_tools.py` 的两个已知缺陷
（Phase 0 审计记录）：

1. `list_papers` 被 `@tool` 重复绑定同名，`list_knowledge_papers` 调用必抛 `TypeError`；
2. 导入该模块会初始化 Chroma 连接，直接触碰生产向量库。

本阶段不修改该文件（会牵动既有 agent 的行为与生产数据）。接入路径：先修这两个
问题，再把 `build_workflow_tools()` 的返回值并入 `TOOLS`。

---

## 8. 运行命令

```bash
# 0) 环境
D:/anaconda3/envs/local-agent/python.exe -m app.workflow.run_workflow --graph

# 1) 需求里的示例查询（全流程，会停在人工确认）
python -m app.workflow.run_workflow "帮我搜索 2023—2026 年多模态学习领域的高质量论文，优先关注对齐和融合。"

# 2) 只检索
python -m app.workflow.run_workflow "graph neural network" --mode search --limit 10

# 3) 检索 + 下载，不解析
python -m app.workflow.run_workflow "retrieval augmented generation" --mode download --auto-approve

# 4) 非交互环境（CI/脚本）：必须显式跳过确认
python -m app.workflow.run_workflow "diffusion models" --auto-approve --limit 5

# 5) 续跑与查询
python -m app.workflow.run_workflow --resume 20261201-233900-2024-2026 --auto-approve
python -m app.workflow.run_workflow --status 20261201-233900-2024-2026
python -m app.workflow.run_workflow --list

# 6) 隔离运行（不改动生产库/目录）
python -m app.workflow.run_workflow "..." \
  --db   /tmp/wf/t.sqlite --papers-dir   /tmp/wf/papers \
  --candidates-dir /tmp/wf/candidates --parsed-dir /tmp/wf/parsed \
  --report-dir /tmp/wf/reports --library-dir /tmp/wf/library \
  --checkpoint-db /tmp/wf/ckpt.sqlite
```

主要参数：

| 参数 | 说明 |
|---|---|
| `--mode search\|download\|full` | 执行范围（默认 full） |
| `--limit N` | 候选上限，默认 20，硬顶 100 |
| `--download-limit` / `--analysis-limit` | 逐阶段上限 |
| `--sources a,b` | 覆盖意图解析出的数据源 |
| `--auto-approve` / `--no-review` | 跳过人工确认 |
| `--no-llm` | 意图解析不调用模型（纯规则） |
| `--no-focus` | 关闭偏好前置 |
| `--json` / `--quiet` | 机器可读输出 / 只打阶段结论 |

---

## 9. 真实运行验证（本机实测）

环境：`D:/anaconda3/envs/local-agent/python.exe`（Python 3.11.18，Ollama 0.40.19 + qwen3:4b）。
全部在 `%TEMP%` 隔离目录与独立 SQLite 中执行，**生产数据零污染**
（验证后 `papers` 仍 1 行、Chroma 仍 175 条、`data/papers` 仍 2 个 PDF）。

| 场景 | 结果 |
|---|---|
| 需求示例查询（只检索） | 意图 `topic=multimodal learning`、`2023–2026`、`focus=[alignment,fusion]`、`parsed_by=llm`；召回 75 → 去重 69 → 筛除 10 → 返回 5；偏好前置 2 篇；S2 429 单源失败不影响其余 |
| 全流程 1 篇（首次） | 下载 1、分析 1（29 页、字段 5、证据 5/5）、分类**失败** → 定位为 Ollama 重复循环（见 §10-2） |
| 全流程 1 篇（修复后） | 下载 1、分析 1（55.2s）、分类 1（conf 0.95，待人工确认）、入库 1、失败 0，总耗时 75.8s |
| 人工确认（非交互） | 停在 `review_candidates`，退出码 3，打印 `--resume` 提示，DB 中无下载记录 |
| 断点续跑 | `--resume --auto-approve` 从确认处继续，下载 1 篇后收尾，**未重复检索** |
| 隔离路径 | `--library-dir` 覆盖后运行记录落在临时目录（此前会漏到 `data/library/runs`，见 §10-1） |

产物示例（`--json` 摘要）：`counts={raw:23, deduped:22, candidates:4, downloaded:1, analyzed:1, classified:1, saved:1, failed:0}`。

---

## 10. 本阶段修掉的 4 个真实缺陷

都不是预设的，来自真实运行：

1. **`runs_dir` 不跟随 `library_dir`**（最严重）。`WorkflowConfig.runs_dir` 写成
   `DEFAULT_LIBRARY_DIR / "runs"` 作为字段默认值，即使传了 `--library-dir`，
   运行快照仍写进 `data/library/runs`——一次隔离验证就把 4 份记录写进了生产树。
   改为 `None` + `__post_init__` 延迟计算，并补了回归测试。
2. **Ollama 重复循环未被处理**。qwen3:4b 在 `temperature=0` 的分类任务上对
   某篇综述稳定触发 `prediction aborted, token repeat limit reached`（HTTP 500），
   该论文 100% 无法入库。实测把 `repeat_penalty` 提到 1.3 后同一请求 6.3s 正常返回。
   修复放在客户端（`OllamaClient`）：识别该错误后**自动用更高重复惩罚重试一次**。
   放这一层而不是各业务模块，是因为分类/抽取/意图解析都会遇到，属服务端采样问题。
3. **单一年份被静默丢弃**。用户说「2024 年的论文」时，`2024` 既不是区间也不是
   "以来"，年份条件直接变成"不限"，检索范围被悄悄放大。补了单一年份规则
   （`2024` → `2024–2024`），并保证模型把年份漏成 `null` 时保留规则结果。
4. **报告小节断号 + 证据列空白**。条件小节缺省时硬编码编号会出现"一、二、六"；
   入库视图只写了 `evidence_valid` 而报告读 `evidence_passed`，证据列恒为 `-`。

另修正一处英文主题被误截断：`graph neural network` 曾被 `works?$` 规则吃成
`graph neural net`（缺词边界），会让召回悄悄变差。

---

## 11. 已知限制

1. **人工确认只有"通过/驳回/挑选"**，不支持在确认环节编辑检索条件重跑。
   要改条件请重开一次任务（检索本身只需十几秒）。
2. **分析阶段串行**。单篇 55~90s，10 篇就是十几分钟。本地单卡并行调用只会互相
   拖慢，因此没有做并发；`--analysis-limit` 是当前的控制手段。
3. **断点恢复的粒度是节点**。节点内被杀会整节点重跑，靠服务缓存把代价压到查库；
   但 `analyze_papers` 重跑时仍会逐篇查一次缓存，10 篇约几十毫秒，可接受。
4. **偏好前置只作用于已返回的候选**（检索 `limit` 之后），不会把更靠后的论文捞上来。
   要更深的偏好召回需要改检索侧，属于下一阶段。
5. **`data/library/index.json` 是投影不是事实来源**。与 SQLite 冲突时以 SQLite 为准；
   删库后需重跑一次流程才会重建索引。
6. **`paper_tools.py` 未修**，因此 Agent 层尚未真正接上（见 §7）。
7. **`data/library` 与 `data/reports` 首次真实运行才会创建**；本阶段验证全部使用隔离路径。
