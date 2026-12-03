# BOTTLENECK_ANALYSIS.md — PaperFlow 瓶颈分析（Phase 1）

按"对 Dify 接入的影响 × 修复收益"排序。每项给：现象 → 证据 → 影响量化 → 根因 → 修复方向。
标注：**[实测]** 本阶段只读测量；**[历史]** 阶段 8 报告；**[静态]** 代码走读。

---

## 总览（影响排序）

| # | 瓶颈 | 类型 | 用户可感知影响 | 修复难度 |
|---|---|---|---|---|
| B-01 | LLM 生成本身（分析/分类/答案） | 算力 | 每篇 52–102s、每问 3–6s | 高（换模型/量化/并行） |
| B-02 | 长任务同步阻塞，无任务模型 | 架构 | API 必超时、并发即堵死 | 中 |
| B-03 | 工作流不产出向量 | 功能缺口 | "入库后问不了" | 低 |
| B-04 | 意图解析无条件调 LLM | 耗时 | 每次工作流 +5.7s | 低 |
| B-05 | 中文问句无条件翻译调用 | 耗时 | 每次 RAG +0.5–3s | 低 |
| B-06 | 深度阅读 5 次串行 LLM 调用 | 耗时 | 45s/篇 | 中 |
| B-07 | 手动管线双解析 PDF | 耗时 | +0.5–2s/篇 | 中 |
| B-08 | 工具/管理层每调用重建重资源对象 | 耗时 | 每请求 +129ms 起 | 低 |
| B-09 | SQLite 无 WAL + 单写者串行 | 并发 | 多用户写互相等锁 | 低（需环境验证） |
| B-10 | 冷启动 import 4–5.5s | 部署 | serverless/子进程模式每请求 5s | 低（部署形态） |
| B-11 | 删除语义双轨，弱版本产生脏数据 | 数据质量 | Agent 删一篇 → 3 张表孤儿 | 低 |
| B-12 | 检索/查询无缓存 | 耗时&成本 | 重复问题重复付费 | 低 |
| B-13 | Ollama 参数未调优（keep_alive 等） | 显存/耗时 | 首调 +4.3s；显存压力不可控 | 低（服务端配置） |

---

## B-01 LLM 生成本身（根本瓶颈）

**现象**：结构化抽取单篇 52.7–102s；分类单篇 19.0s；QA 答案生成 3–6s。

**证据**：工作流阶段计时 [历史]（意图 5.67 / 检索 1.94 / 下载 2.70 / **分析 52.66** / **分类 18.98** / 入库 0.06）；
单次生成 32 tokens 1.8–2.2s [实测]，分析输出 1200–1800 tokens。

**影响量化**：全流程 82s 中 LLM 占 ~71s（87%）；IO 与解析合计 <6s。
**结论：任何"加缓存/改连接"都动不了这 87%，只有三类手段有效**：
更小/量化模型、更短上下文（24k→16k，输出 token 数不变但 prefill 减少）、
把分析+分类合并为一次调用（省一次完整 prefill + 模型调度）。

**修复方向**（Roadmap R4/R5）：A/B 验证字段准确率与证据核验率不回退后启用。

---

## B-02 长任务同步阻塞，无任务模型（接入 Dify 的第一堵墙）

**现象**：`workflow/tools.py::_run` 在 Agent 回合内 `graph.invoke(...)` 同步跑完全流程；
`paper_tools` 每个工具同步执行；无 asyncio、无 job 队列、无取消。

**证据**：[静态] 全项目 0 处 async；`tools.py:95-110` 每次调用重建图并阻塞执行；
LangGraph 本身支持 `interrupt`，但工具路径传了 `checkpointer=None` 主动关闭。

**影响量化**：Dify HTTP 节点有超时上限（默认有限）；一篇论文 82s 起步，
Agent 工具调用大概率被 Dify 判超时；2 个并发用户即占满 uvicorn 默认线程池的可用预算。

**根因**：现有入口全是 CLI，从没考虑过"调用方等不及"的场景。

**修复方向**：API 层加 job 模型（提交 → 202 + job_id → 轮询/SSE），
长任务丢线程池执行；**不需要改业务代码**，`ServiceBundle` 已可注入（见 API_DESIGN）。

---

## B-03 工作流不产出向量（功能缺口，Dify 用户必踩）

**现象**：工作流 8 节点里没有任何向量写入；`papers.index_status` 停在 `pending`。

**证据**：[静态] `app/workflow/nodes.py` 全文无 `ingest/add_chunks/reindex` 调用；
`download_service.py:680` 只 `register_paper`；`save_to_library` 闸门只校验
"登记+文件+分析 JSON"，不校验向量。

**影响量化**：用户经 Dify 跑完入库 → 立刻问"这篇论文用了什么优化器" →
`EvidenceRetriever` 在向量库中找不到该论文任何分块 → 拒答。
用户视角 = "功能坏了"。

**根因**：历史上入库向量化（`run_ingestion`）和工作流（阶段 5）是两条平行开发的线，
阶段 5 的 `save_to_library` 刻意"只做闸门不写库"，但没有补上向量化步骤。

**修复方向**：`save_to_library` 通过后追加调用 `LibraryService.reindex(paper_id)`
（复用现有实现，嵌入 97 块 ≈1s+PyMuPDF 1s，不新增模型调用类型）；
或 API 层提供 `POST /papers/{id}/reindex` 并在 pipeline job 完成时自动触发。
注意：这是**补全**而非删除/修改既有功能，符合约束。

---

## B-04 意图解析无条件调 LLM

**现象**：`parse_intent` 先算规则（`intent.py:451`），只要有 client 就再调一次 LLM（:458）。

**证据**：[静态+实测] 工作流"理解需求"阶段 5.67s [历史]；规则函数 `rule_intent` 纯 Python。

**影响量化**：每次工作流固定 +5.7s，占 82s 的 7%；Dify 场景下大多数查询
（"搜一下 2024 多模态对齐"）规则完全够用。

**修复方向**：规则置信（命中年份/来源词/明确 limit）时跳过 LLM；
或 LLM 只在规则 `notes` 非空（歧义）时调用。5 分钟级改动，收益 5.7s/次。

---

## B-05 中文问句无条件翻译调用

**现象**：`_collect_evidence` 只要 `_has_cjk(question)` 就调一次翻译 LLM（`qa.py:296-310`）。

**证据**：[实测] 翻译 0.52s（本次，稳定输出）；跨问题波动 0.5–3s；6 题均值里它占 ~15%。

**影响量化**：中文用户每次 RAG 多付一次完整往返；翻译结果高度重复
（"优化器"→"optimization algorithm used in training"）。

**修复方向**：进程级 LRU 缓存翻译结果（query→query 键）；命中常见模式
（含英文术语的混合问句）直接单路检索。不改核验逻辑，风险极低。

---

## B-06 深度阅读 5 次串行 LLM 调用

**现象**：`--read` 默认 4 节 × `_read_section`（1 调用/节）+ `_explain_formulas`（1 调用），串行 44.7s [历史]。

**证据**：[静态] `deep_reading.py:157-220` 顺序循环；每次调用独立 prompt，节与节之间无依赖。

**影响量化**：理论并行 4 节 → 45s 降到 ~12–15s（受 Ollama 单请求串行推理限制，
并行只能省"调度间隙"，在单 GPU 下收益打折，需要实测 `OLLAMA_NUM_PARALLEL`）。

**修复方向**：并行化放 Roadmap R12，标"收益不确定、需基准"；优先做 R5 合并调用这类确定性优化。

---

## B-07 手动管线双解析 PDF

**现象**：`PaperIngestionService._read_pdf`（页文本→切块→嵌入）与 `parse_pdf`（章节结构→喂 LLM）
是两个独立 PyMuPDF 入口；"入库 + 分析"会把同一 PDF 读两遍。

**证据**：[静态] 两个入口互不感知；[历史] parse-only 0.3–1.2s/篇。

**影响量化**：每篇多付 0.5–2s + 一份 70MB 峰值内存的重复分配。
注意：**工作流路径没有这个问题**（只走 `parse_pdf`），问题只出现在"手动导入后再分析"。

**修复方向**：B-03 修好后（工作流尾部自动 reindex），工作流路径也会变成双解析——
更彻底的方案是让 `reindex` 复用 `parsed JSON` 的页文本（`ParsedPaper` 已含逐章文本，
但不含原始页级文本，需要解析器顺带导出页级文本，属于中等改动）。
分两步：先接受双解析（便宜），R7 之后再合并。

---

## B-08 工具/管理层每调用重建重资源对象

**现象**：`PaperManagementService()` 构造即开 Chroma 客户端；`paper_tools` 每个工具调用新建一个；
`workflow/tools.py` 每次工具调用重建图。

**证据**：[实测] `PaperManagementService()` 93–129ms；[静态] `paper_management_service.py:15-20`、
`paper_tools.py:297` 等；`tools.py:103`。

**影响量化**：Dify 下"列论文/看详情"这类高频轻操作，每次多付 ~130ms + 一批无主对象；
进程内对象堆积（每次新建的 Chroma/SQLite 客户端靠 GC 回收）。

**修复方向**：API 层按路径单例化（`lru_cache`/模块级缓存 per persist_dir）；
工具函数改为接收注入的 service（工具注册时构造一次）。

---

## B-09 SQLite 无 WAL + 单写者串行

**现象**：所有表在同一个 `paper_registry_v2.sqlite`；写路径全部串行；`busy_timeout=15000`。

**证据**：[静态] 阶段 2 曾移除 WAL（受管文件系统报 readonly）；无任何批量写合并。

**影响量化**：当前单用户无感；Dify 并发下"下载中写下载表"+"分析写分析表"互相等锁，
最坏单事务等 15s。`PaperRegistry` 19 处直接依赖意味着锁竞争点分散。

**修复方向**：在**部署环境**重新验证 WAL（只改 PRAGMA，不改表结构）；
API 层把写操作收敛到单线程队列（应用层串行化），避开 SQLite 并发写本质限制。

---

## B-10 冷启动 import 4–5.5s

**现象**：`python -c "import app.assist.qa"` 5.49s；`run_workflow` 3.95s。

**证据**：[实测] 子进程计时；主因是 `langchain_chroma/chromadb` 的懒 import（约 5s）。

**影响量化**：如果 Dify 工具每次请求都 `subprocess.run(python -m ...)`，**每个请求固定 +4–5.5s**；
常驻 FastAPI 进程只付一次。

**修复方向**：部署形态选常驻服务（API_DESIGN 已定为前提）；不建议为省 import 做 lazy import 改造（收益低、侵入大）。

---

## B-11 删除语义双轨，弱版本产生脏数据

**现象**：同一"删除论文"有三套实现：
`LibraryService.delete`（多键删向量+单事务清 5 表）、`PaperManagementService.delete_paper`（单键+只删 papers 行）、
旧 `library_manager`（v1）。Agent 工具 `delete_paper` 用的是中间那套。

**证据**：[静态] `paper_management_service.py:65-96` + `paper_registry.py:268-277`
（注释自述"只删除注册表记录"）vs `library_service.py:589+`。

**影响量化**：Agent 删 1 篇 → `paper_analysis`/`paper_classification`/`paper_tags` 留孤儿行
（阶段 8 实测一篇论文跨 5 表共 13 行）+ 遗留向量（无 paper_id 的块删不到）。
之后 `--health` 报异常、统计虚高。

**修复方向**：`PaperManagementService.delete_paper` 内部转调 `LibraryService.delete`
（保持工具签名不变），一行改动消除整类不一致。

---

## B-12 检索/查询无缓存

**现象**：搜索无查询缓存；Chroma 检索每次嵌入 query；LLM 无响应缓存。

**证据**：[静态] `SearchService.search` 每次全源请求；`similarity_search_with_relevance_scores` 每次嵌入。

**影响量化**：Dify 的"用户改个词重问"会重复全部成本；
嵌入本身便宜（31ms），LLM 才是大头——所以缓存优先级：**LLM 答案（带证据指纹）> 翻译查询 > 搜索结果 > 嵌入**。

**修复方向**：Roadmap R12/R3，注意缓存失效条件（论文库变化、分析更新）。

---

## B-13 Ollama 参数未调优

**现象**：代码从不传 `keep_alive`/`num_gpu`/`num_thread`/`num_parallel` [静态 grep 0 命中]。

**证据**：[实测] 进程首次 generate 4.3s（模型加载）、首次 embed 1.45s；
两模型交替无换出（本机显存够）。Ollama 默认 keep_alive 5 分钟。

**影响量化**：Dify 间歇使用时，超过 5 分钟空隙后的第一问会 +1.5–4.3s；
显存紧张的机器上可能出现模型换页（未在本机观察到，无法量化）。

**修复方向**：部署时设置 `OLLAMA_KEEP_ALIVE=-1`（或按需）并压测；
这是**服务端配置**，不动代码、不违反任何约束。

---

## 附：各瓶颈的修复收益速查

| 瓶颈 | 修复手段 | 预期收益（依据） | 风险 |
|---|---|---|---|
| B-01 | 分析+分类合并调用 | -19s/篇（=现有分类耗时）[历史] | 中：4B 模型 JSON 变大易截断 |
| B-01 | 上下文 24k→16k | -20~25% 分析时间（prefill 量估算） | 中：证据可能丢失，需 gold 验证 |
| B-03 | 工作流尾部 reindex | 功能补全；+2–3s/篇（嵌入 97 块 1s + PDF 读 1s） | 低 |
| B-04 | 意图规则短路 | -5.7s/次 [历史] | 低 |
| B-05 | 翻译缓存 | -0.5–3s/中文问 [实测] | 低 |
| B-08 | 对象单例化 | -129ms/工具调用 [实测] | 低 |
| B-10 | 常驻进程 | 每请求 -4~5.5s [实测] | 低 |
| B-13 | keep_alive | 空闲后首问 -1.5~4.3s [实测] | 低 |
| B-06 | 深读并行 | 45s→~15s（单 GPU 收益待测） | 中 |
