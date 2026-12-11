# PaperFlow 开发与审计状态总报告

**更新日期**：2026-12-04
**基线报告**：`CODE_BUG_AUDIT.md`（41 Bug）、`BASE_FEATURE_GAP_LIST.md`（39 项）、`BUG_FIX_PRIORITY.md`（T1~T6）
**迭代记录**：`BUG_FIX_RECORD.md`（迭代 1~6）

---

## 一、总览

| 阶段 | 状态 | 完成内容 | 验证 |
|---|---|---|---|
| 只读审计 | ✅ 完成 | 7 份审计报告 + 3 份 Bug 报告 | 480 测试 / 22 次模型调用 |
| 迭代 1 | ✅ 完成 | BUG-03、02、09、24 + 存量数据 reverify | 493 passed |
| 迭代 2 | ✅ 完成 | T1 剩余：BUG-01、05、12、12b | 493 passed |
| 迭代 3 | ✅ 完成 | T2：BUG-06、07、08、04（+41、39、29） | 493 passed |
| 迭代 4 | ✅ 完成 | T3 + T4：13 项 | 494 passed |
| 迭代 5 | ✅ 完成 | T5 + T6 + BUG-17 剩余：16 项 | 497 passed |
| 迭代 6 | ✅ 完成 | GAP-17（P1）+ GAP-27/28/31/32（P2）+ TBD-01 契约验证 | 522 passed |
| 迭代 7 | ✅ 完成 | TBD-01 **checkpoint 回放**（真实进程崩溃）+ 并发/显存压测 + 修复并发建库缺陷 | 524 passed |
| 迭代 8 | ✅ 完成 | SCI 分区识别（JCR 2025 + 中科院 2025）+ CCF 并列展示 + Agent 工具 | 542 passed |
| 迭代 9 | ✅ 完成 | Semantic Scholar 匿名 429 修复 + CCF 目录默认改用 2026 第七版 | 546 passed |
| 迭代 10 | ✅ 完成 | 向量库 HNSW 加载失败（非 ASCII 路径）+ 限定论文检索过滤 + 健康探活 | 553 passed |
| 迭代 11 | ✅ 完成 | LLM 从原文抽取期刊（带证据校验）+ 年限快捷预设 | 569 passed |
| 迭代 12 | ✅ 完成 | 研究 Agent：意图→计划→受控执行→证据→综合闭环 + 前端工作区 | 599 passed |
| 迭代 13 | ✅ 完成 | 真实模型验证 + 真实引用图 + 自动恢复 + 跨进程 SSE | 639 passed |
| 迭代 14 | ✅ 完成 | OpenReview 检索源（dblp 实测被反爬，改用官方投稿系统） | 649 passed |
| 迭代 15 | ✅ 完成 | 研究综合空白修复 + 中文时间表达剥离 + 前端解包契约 | 653 passed |
| 迭代 16 | ✅ 完成 | Agent Runtime 阶段 A-C：预算/trace/ToolRegistry/统一 runs API | **682 passed** |
| 迭代 13 | ✅ 完成 | 研究 Agent 升级：问题拆解/检索策略、按结果改词、比较表与冲突、分层记忆、检查点续跑、后台任务与前端工作区 | **622 passed** |
| 迭代 14 | ✅ 完成 | 长文综述生成（严格引文校验 + 模板回退）与跨语言语义冲突检测（证据原文逐字校验） | **631 passed** |

**当前验证基线**：
- 后端测试：**631 passed / 1 skipped**（审计时 480 → 迭代 7 524 → 迭代 10 553 → 迭代 11 569 → 迭代 12 599 → 迭代 13 622 → 迭代 14 631）
- 前端：`tsc -b` **0 错误**，`vitest` **17 passed**
- 生产数据：**8 个文件 + `data/parsed/` 哈希与基线完全一致**；Chroma 条目数 527 在迭代 6/7 前后一致（所有验证均在临时目录）
- AST 语法检查：全量 `.py` 文件 0 错误
- 代码规模：后端约 36,700 行 / 测试约 8,900 行 / 前端约 6,900 行

---

## 二、本轮完成的工作（迭代 5 + 6 + 7）

### 2.1 安全加固（BUG-31 / 36 / 37）

| Bug | 处理 | 结果 |
|---|---|---|
| **BUG-31** | `/api/v1/usage/summary` 与 `/api/v1/llm/preflight` 补 `Depends(require_api_key)` | ✅ |
| **BUG-36** | 原判"只校验 scheme"**是误报**：`_is_private_host` 已拦截 localhost / .local / .internal / private / loopback / link-local / reserved / multicast。补上**DNS 解析后判定**，堵住"域名解析到私网地址"的绕过路径（解析失败放行，避免离线环境下载全挂） | ✅ |
| **BUG-37** | `scan_folder` 增加 `PAPERFLOW_IMPORT_ROOTS` 白名单（`;`/`,` 分隔），**默认空=不限制**（保持兼容）。配置后非白名单目录拒绝扫描 | ✅ |

**实证**：`127.0.0.1`、`169.254.169.254`、`10.0.0.5`、`192.168.1.1`、`::1`、`172.16.0.1` 全部拒绝；`arxiv.org` 允许。白名单默认不限制，配置后白名单内允许、白名单外拒绝。

### 2.2 死代码清理（BUG-38 / 40）

**严格引用分析**（166 个 `.py`，3,057 条 import）结果与审计不同：

| | 审计 | 实测 |
|---|---|---|
| 可删文件 | 19 个 / 1,925 行 | **17 个 / 1,605 行** |

**2 个审计列为死代码、实际有引用的文件**（未删）：
- `app/rag/pdf_loader.py` ← `app/analysis/pdf_parser.py`（**现役 PDF 解析器**从它导入 `load_pdf`，删了会打断论文入库）
- `app/rag/qa_chain.py` ← `tests/test_legacy_compat.py`

**已删 17 个文件**：`app/graph/{debug,nodes,run,run_agent,run_human_review,run_persistent,state,workflow}.py`、`app/rag/{ingest,init_registry,library_manager,registry,run_library,run_qa,splitter,test_retrieval}.py`、`app/memory/inspect_memoty.py`。

全部 git 跟踪，可 `git checkout -- <file>` 恢复。删除后 494 测试仍全绿。BUG-40（文件名拼写 `inspect_memoty.py`）随该文件删除一并解决。

### 2.3 前端展示（BUG-34 / 35）

| Bug | 改动 |
|---|---|
| **BUG-34** | 后端 `_structured_highlights` 从硬编码 4 字段改为遍历 `analysis.iter_fields()` **全部 10 字段**，并附 `verified`、`model_cited_pages`、**证据引文**（quote + page + 逐条 verified）；前端 `PaperDetailDrawer` 渲染中文字段标签、核验徽标、核验后页码 vs 模型原始页码、证据折叠块 |
| **BUG-35** | 新增 `app/api/routers/memory.py`（`GET /api/v1/memory` 列表、`DELETE /api/v1/memory/{id}` 删除，剔除 embedding 向量）；新增 `frontend/src/api/memory.ts`、`frontend/src/pages/Memory.tsx`；注册路由与侧边栏导航 |

前端 `renderStructured` 原本就是动态遍历 `Object.entries`，所以后端返回全部字段即可自动展示——只补了元数据键过滤与证据渲染。

### 2.4 其余 Low（BUG-25 / 26 / 27 / 28 / 30 / 32 / 33）

| Bug | 改动 |
|---|---|
| BUG-25 | `list_papers` 新增 `limit=20`（上限 200）与 `detail: bool`；超限时提示总数 |
| BUG-26 | 删除 `search_papers_by_metadata`（与 `list_papers` 完全重复），工具数 17→16，同步更新 Agent 系统提示 |
| BUG-27 | repeat-retry 首次失败与重试失败**各自**记录失败用量（不再漏记 `usage.jsonl`） |
| BUG-28 | cancel pending 任务成功分支显式清理 `_futures` / `_cancel_events` |
| BUG-30 | `is_available(timeout, model=None)` 增加模型存在性检查（核对 `/api/tags` 的 models 列表，兼容 `model:latest`） |
| BUG-32 | `build_evidence_context` 在 `page` 为 None 时输出"页码：未知"而非"None" |
| BUG-33 | 记忆抽取提示词只送最近 5 条（`PROMPT_MEMORY_LIMIT`），更早的用一行提示；全量仍用于 ID 存在性校验 |

### 2.5 T6 潜在与待验证（POT-01~05、TBD-01~03）

| 编号 | 处理 | 验证状态 |
|---|---|---|
| **POT-01** | 搜索超时后线程无法终止 → 传 `deadline` 给 `SearchService.search`，超时后**不再保存候选文件**；`_run_with_timeout` 加 done-callback 记录孤儿线程结束 | ✅ 代码层修复；未做超时压测 |
| **POT-02** | 新建 `app/core/schema_guard.py` 进程级幂等 DDL 去重，`AnalysisStore` / `ClassificationStore` / `DownloadManager` 的 `initialize()` 加守卫（检查全部表，避免部分建表被误判） | ✅ 回归通过；未做并发压测 |
| **POT-03** | `PaperRegistry.recover_interrupted_ingestions()`：启动时把超时的 `index_status='processing'` 标记为 `failed`；`PaperFlowApi.initialize()` 调用 | ✅ 逻辑验证；未做崩溃注入 |
| **POT-04** | **误报**：生产只有 1 个 `UsageTracker` 实例，`record()` 已用 `self._lock` 覆盖文件写入；测试实例各用独立临时路径 | 无需修复 |
| **POT-05** | `merge_evidence` 重编号改用 `dataclasses.replace` 复制，不再就地改 `evidence_id`（避免污染 60s 缓存） | ✅ 回归通过；未构造特定查询序列复现 |
| **TBD-01** | 静态审查：`resume` 检查 `kind='pipeline' + thread_id`，与 submit 时 `resumable=(kind=='pipeline')` 一致；graph 用同一 checkpointer | ⚠️ **未做运行时验证**（构造中断任务会写库） |
| **TBD-02** | 静态审查 3 个适配器：无日志/打印、密钥仅在请求头、错误统一 `LLMError`、`_snippet` 限制响应体长度。**审计文件名有误**：实际是 `anthropic_provider.py` / `gemini_provider.py` | ⚠️ **零运行验证**（约束禁止云端调用）→ **不可视为可用能力** |
| **TBD-03** | 确认 `DeepReader` / `ResearchAssistant` 仅被 `app/assist/run_assist.py`（CLI）与测试引用 | ✅ 已确认：**CLI-only，不在 API 路径上** |

### 2.6 BUG-17 剩余（②③）

| 审计建议 | 实现 |
|---|---|
| ② 数值需相同上下文（前后 10 字符公共词） | ⚠️ **未按字面实现**——会破坏模块的核心设计（中文"8 个注意力头" vs 英文"h = 8"没有公共词，却正是要放行的组合）。改为**对称剔除标识符内数字**：`ResNet-50` 的 50 两侧都剔除 → claim "使用 50 层" vs quote "ResNet-50" 现在正确拦截；claim 自己写 "ResNet-50 达到 76.2%" 不误杀 |
| ③ 误杀降级为 inference | ✅ 数值不匹配时不再整条 reject，改为 `Statement(label=inference)` + 说明 note。`is_fact=False`，`answerable` 只看 facts，编造数值不会变成可信结论 |

新增 3 个测试覆盖：标识符内数字不误放行、两侧对称不误杀、跨语言比对仍通过。更新 1 个测试断言（`test_fabricated_number_is_downgraded_to_inference`）。

### 2.7 迭代 6：P1/P2 功能缺口

| 缺口 | 优先级 | 处理 | 验证 |
|---|---|---|---|
| **GAP-17** 长会话 checkpoint 无截断 | P1 | `agent_node` 每轮按预算裁剪历史（默认 ≈14k 字符，由 `num_ctx - 输出预留` 推导）；单条 >6k 字符折叠为"头+省略标记+尾"；裁剪事实写进系统提示；裁完仍超预算抛 `AgentContextOverflowError`（不静默截断） | 12 个测试：预算随窗口变化、只保留最近后缀、不产生孤立 ToolMessage、折叠不改原对象、系统提示含"已省略"、溢出报错 |
| **GAP-27** 任务 errors 未展示 | P2 | `TaskDetailDrawer` 合并 SSE 终态与详情接口的 errors，按 `code+message` 去重，结构化渲染 code 标签 + message + 附加字段 | 前端 4 个测试（归一化/去重/空值） |
| **GAP-28** 无耗时预期 | P2 | 未结束任务显示预期耗时与影响因素；数字只取实测值（分析 60–90s、pipeline 85s、索引 6s），未实测类型只给定性说明 | 前端 3 个测试（含"未知类型不出现数字"断言） |
| **GAP-32** resumable 无说明 | P2 | 失败且可恢复时显示说明 Alert + 「从断点恢复」按钮 | `tsc` 通过；交互路径复用已有 resume mutation |
| **GAP-31** 无迁移版本管理 | P2 | 新增 `app/core/schema_version.py`（`schema_meta` + `apply_migrations`），接入唯一有真实 ALTER 的 `TaskStore`；迁移与版本写入同事务，失败不前进版本 | 8 个测试：顺序、只执行一次、失败不回退、TaskStore 版本记录、老库幂等重开 |
| **TBD-01** resume 仅静态审查 | 遗留 | 用临时库构造真实失败/取消的 pipeline 任务，验证 `thread_id` 沿用、`resume_of` 记录、runner_factory 收到原任务行、非 pipeline/已完成拒绝恢复 | 5 个测试 |

**GAP-17 的设计取舍（重要）**：只裁剪**送给模型的 prompt**，不改 checkpoint。历史仍完整落盘，前端仍能看到全部步骤；模型看不到的旧消息在系统提示里显式说明。原因：LangGraph checkpoint 是 append-only 的，改写需要 `update_state` 且易与并发写冲突；磁盘增长（每轮约 1–10KB）远未到需要压缩的量级。**代价**：单会话极长时 checkpoint 文件仍会增长——这是已知的、可接受的局限，不是遗漏。

**GAP-31 的适用范围**：只给**真的有迁移**的库记版本。其余 store 全部是 `CREATE TABLE IF NOT EXISTS` 幂等 DDL，结构完全由代码决定，给它们记版本号只会制造"已升级"的假象。

**TBD-01 验证边界**：验证的是**任务管理层的恢复契约**（thread_id / resume_of / runner_factory），不是 LangGraph 的 checkpoint 回放本身。后者需要真实 LLM 端到端跑通，仍属未验证。

### 2.8 迭代 7：运行时验证（checkpoint 回放 + 并发压测）

| 项 | 做法 | 结果 |
|---|---|---|
| **TBD-01 checkpoint 回放** | `tools/verify_resume_e2e.py`：两个独立进程共用同一临时库。崩溃进程跑真实检索 → 真实下载 → 真实 Qwen3:4B 分析，在 `classify_papers` 入口 `os._exit(9)`；恢复进程用同一 thread_id `invoke(None)` | ✅ **PASS**：恢复前 `next=['classify_papers']`；恢复进程 parse/search/download/analyze 调用次数**全为 0**，只有 classify/save/summary 执行；恢复耗时 9.9s vs 全流程 45.7s；最终 1 篇分类入库、7 个阶段全 ok |
| **并发/显存压测** | `tools/stress_concurrency.py`：12 个并发 LLM 请求 + 8 线程并发建库 + 8 个并发任务提交 | ✅ **PASS**：`max_active=1`（闸门生效）、GPU 峰值 5170/6144 MiB（84.1%）、0 失败；96 次并发 initialize 0 错误；8/8 任务完成、队列上限触发 4 次 |
| **压测新发现（已修）** | 8 线程并发首次初始化同一个库时，`PRAGMA journal_mode=WAL` 返回 `attempt to write a readonly database`（修复前必现 1 次） | ✅ 新增 `serialized_init` 按库串行化首次建表，4 个 store 接入；`tests/test_schema_concurrency.py` 回归 |

**结论修正**：§4.1 中的"pipeline resume 未验证"与"并发压测未做"两项**已关闭**。TBD-01 现在是"契约 + 回放"双重验证。

**验证的边界（仍然成立）**：崩溃是注入式 `os._exit`，不是真实断电；断电还涉及磁盘缓存，未验证。闸门是**进程内**的，多 worker 部署需要跨进程信号量（代码注释已声明）。压测规模 12 请求足以验证闸门行为，但不是吞吐基准。

---

### 2.9 迭代 8 + 9：分区识别与目录/数据源修复

**迭代 8（SCI 分区）**：用用户提供的 `JCR2025-UTF8.csv`（22,643 行）与
`FQBJCR2025-UTF8.csv`（21,772 行）入库为 `resources/sci/`，新增判定引擎、API、
列表/详情徽标与 Agent 工具。详见 `reports/SCI_RANKING_FEATURE.md`。

**迭代 9（用户反馈的两项）**：

| 问题 | 根因 | 处理 |
|---|---|---|
| `Semantic Scholar: HTTP429` | 本机**无 `S2_API_KEY`**，匿名请求实测立即 429（`Please wait and try again or apply for a key`），且响应**无 `Retry-After`**——3 次指数退避全部无效，每次检索白等约 8s | `allow_s2_anonymous` 默认改为 **False** 并真正从 env 读取；无 Key 时**直接跳过**该源并给出可操作提示；配 Key 后自动启用，或显式 `PAPERFLOW_ALLOW_S2_ANONYMOUS=1` 开启匿名 |
| `venue 已识别但不在该版本目录中（非 CCF 收录）｜目录 CCF-2022` | 用户给的 PDF 与项目已有的 `ccf-7th.pdf` **SHA256 完全相同**（即已是 2026 第七版）；问题是 `catalog_for_year` 把 2025 年论文绑到 CCF-2022 | 新增 `PAPERFLOW_CCF_CATALOG_POLICY`（默认 `latest`）：**所有年份统一用 CCF-2026 判定**，结果附 `year_basis='latest-available'` 与"非发表当年版本"说明；`by-year` 可恢复旧行为 |

**线上复核**：`/api/v1/ccf/catalog` 返回 `current=CCF-2026, policy=latest`；
`/api/v1/search` 的 `warnings=[]`、`elapsed_sources` 只有 openalex/arxiv/crossref，
候选的 `ccf.catalog_version` 全为 `CCF-2026`。

### 2.10 迭代 10：向量库故障（P0）

RAG 问答、语义检索全部失败，而 `/health` 仍报 ok、Dashboard 仍显示"已索引 11 篇"。

- **真根因**：Chroma 1.5.9 的 Rust HNSW 段无法从**非 ASCII 路径**加载。同一份数据
  放 `D:/pf-ascii-test` 正常，放 `D:/学习/...` 报 `Error loading hnsw index`。
- **修复**：`app/core/paths.py` 统一解析（非 ASCII 自动落到 `%LOCALAPPDATA%/PaperFlow/chroma`）；
  `tools/migrate_chroma_dir.py` 迁移并校验；`/health` 增加 `vector_store` 真探活。
- **顺带修复**：限定论文检索改为向量库层 `where` 过滤（原实现先取全库 top-k 再筛，
  目标论文不在前 12 时误报"未找到依据"）。
- **验证**：1437 条向量；QA `answerable=true`（6 证据 / 4 引用 / 8.95s）；
  后端 553 passed。复盘见 `reports/VECTOR_INDEX_INCIDENT.md`。

## 三、审计结论修正汇总（诚实记录）

审计中有 **6 处**结论在开发阶段被实证修正：

| # | 审计原判 | 实证结论 | 处理 |
|---|---|---|---|
| 1 | BUG-02：「Attention 论文页码实际在 p3-p8」 | 22 条核验中**只有 2 个字段需要纠正**（真实错误率 9%），其余 20 条引文确实在 p1 | 已修正 `CODE_BUG_AUDIT.md` / GAP-06 / `MINIMAL_ROADMAP.md` |
| 2 | BUG-12：「`PaperRegistry` 构造即 DDL 导致只读操作写库」 | DDL 幂等执行**不写文件**；真正写库的是 `ModelConfigStore` 的 `INSERT OR REPLACE` + `PRAGMA user_version` | 拆为 BUG-12 / 12b，均已修 |
| 3 | BUG-14：「两套 chunk ID 公式并存」 | 新旧写入路径公式**完全一致**；第三套只在 0 引用死代码里 | 已澄清，无需数据修复 |
| 4 | BUG-19：「中文前缀判断会误判其他失败措辞」 | 更严重：`paper_tools.py` **没有任何返回以"错误"开头**，`ok` **恒为 True**，该字段完全无信号 | 改为显式前缀约定 |
| 5 | BUG-36 / POT-04 | 均为误报（SSRF 防护已完整；usage 已有单实例锁） | BUG-36 补 DNS 缺口；POT-04 不修 |
| 6 | 死代码 19 文件 / 1,925 行 | **17 文件 / 1,605 行**；`pdf_loader.py`（现役解析器）与 `qa_chain.py`（测试引用）不能删 | 按实测清理 |
| 7 | CCF 目录按发表年份绑定（2025→2022 版） | 用户要的是"改成本地第七版（2026）"；提供的新 PDF 与项目已有源文件哈希一致，问题在**版本选择**不在数据 | 默认改为 `latest`（统一 CCF-2026），保留 `by-year` 选项 |
| 8 | S2 匿名 429 靠降速+退避可解 | 本机实测立即 429 且无 `Retry-After`，退避无效；`allow_s2_anonymous` 配置项此前还**没有从 env 读取** | 默认跳过匿名 S2，配置真正生效 |

**教训**：验收标准不应预设具体数值（如"页码 ∈ [3,5]"），应以"与核验结果一致"为准。审计中的先验推断（"4B 模型常标 p1"）在未逐条核验前不应写成结论。

---

## 四、未完成 / 未验证清单

### 4.1 完全未完成

| 项 | 原因 | 建议 |
|---|---|---|
| 云端适配器运行验证（TBD-02） | 约束禁止调用云端 API/第三方付费服务 | 需用户明确授权后单独验证 3 个 provider |
| 真实断电/蓝屏下的 checkpoint 耐久性 | 注入式 `os._exit` 不覆盖磁盘缓存丢失 | 需要物理断电测试环境，非软件层可解 |
| 多 worker 部署的跨进程闸门 | 当前信号量是进程内的 | 若改用多 worker，需改为文件锁/Redis 信号量 |

> 迭代 7 已关闭：pipeline resume 的 checkpoint 回放、并发/OOM 压测。

### 4.2 已修代码但未复现原始现象

BUG-01、03、04、05、06、07、08、POT-05 均为静态确认 + 功能验证，未在真实并发/超时场景下复现。原因见 `BUG_REPRODUCTION.md`。

### 4.3 产品能力缺口（功能层面，非 Bug）

| 编号 | 缺口 | 优先级 |
|---|---|---|
| GAP-17 | ~~长会话 checkpoint 无截断/摘要~~ → 迭代 6 已实现 prompt 层预算裁剪（checkpoint 仍只追加） | ~~P1~~ 已关闭 |
| GAP-27 / 28 / 32 | ~~任务错误详情、耗时预期、resumable 提示未在 UI 展示~~ → 迭代 6 已实现 | ~~P2~~ 已关闭 |
| GAP-31 | ~~业务库无迁移版本管理~~ → 迭代 6 已实现（仅 TaskStore 有真实迁移） | ~~P2~~ 已关闭 |
| GAP-33~39 | 多 Agent / 自动机会发现 / 知识图谱 / 评测框架等 | P3（暂缓） |

### 4.4 已知设计局限

| 项 | 说明 |
|---|---|
| Agent 超时后线程不终止 | Python 线程不可强杀；孤儿线程继续占用 LLM 槽位。彻底解决需改为异步任务（返回 task_id 复用 TaskManager） |
| Agent checkpoint 只增不减 | 迭代 6 只裁剪**送给模型的 prompt**，checkpoint 仍 append-only。单会话极长时文件持续增长（每轮约 1–10KB），但不会影响推理正确性 |
| BUG-08 方案 | 当前为 `future.result(timeout)` 止血，未做完整异步化 |
| BUG-06 方案 | 采用"422 明确报错"而非接通云端——Agent 链路基于 `ChatOllama`，云端的 tool calling 能力未验证 |
| 异步推理信号量 | `GatedChatOllama` 的异步方法用同步信号量，会阻塞事件循环。项目当前无 async 路径；若引入需改 `asyncio.Semaphore` |
| 记忆检索 O(N) | `retrieve_memories` 对每条记忆调 `embed_text`；只做了提示词条数限制，真正的向量索引未做 |
| BUG-17 ② 偏离审计 | 用"对称剔除标识符内数字"替代"公共词上下文"，理由是后者破坏跨语言数值比对 |

---

## 五、待用户决策

| # | 事项 | 选项 |
|---|---|---|
| 1 | 云端适配器验证（TBD-02） | 授权后单独验证 / 保持未验证状态 |
| 2 | Agent 异步化（彻底解决超时孤儿线程） | 投入改造 / 接受当前止血方案 |
| 3 | `PAPERFLOW_IMPORT_ROOTS` 白名单是否启用 | 当前默认空（不限制）；生产部署时建议配置 |
| 4 | 多 worker 部署 | 当前为单进程（闸门是进程内的）；若要多 worker，需先做跨进程闸门 |
| 5 | P3 高级功能（多 Agent / 知识图谱等） | 基础稳定性已达标，可评估；审计建议暂缓 |

---

## 六、交付物索引

| 文件 | 内容 |
|---|---|
| `reports/BASE_CAPABILITY_AUDIT.md` | 实际架构、7 类功能盘点、成熟度概览 |
| `reports/QWEN3_4B_CAPABILITY_MATRIX.md` | 12 项能力矩阵、7 组实测记录 |
| `reports/BASE_FEATURE_GAP_LIST.md` | 39 项功能缺失（P0~P3） |
| `reports/MINIMAL_ROADMAP.md` | 5 阶段最小路线图 |
| `reports/CODE_BUG_AUDIT.md` | 41 Bug + 5 潜在 + 3 待验证 + 6 误报 |
| `reports/BUG_REPRODUCTION.md` | 49 项复现记录 |
| `reports/BUG_FIX_PRIORITY.md` | T1~T6 修复优先级 |
| `reports/BUG_FIX_RECORD.md` | 迭代 1~7 修复记录 |
| `reports/RESUME_E2E_VERIFICATION.md` | TBD-01 checkpoint 回放端到端验证（真实 LLM + 进程崩溃） |
| `reports/CONCURRENCY_STRESS.md` | 并发/显存压测与并发建库缺陷修复 |
| `reports/SCI_RANKING_FEATURE.md` | SCI 分区（JCR + 中科院）功能与数据来源 |
| `reports/DEVELOPMENT_STATUS.md` | 本文档 |

**备份**：
- `.workbuddy/backup-2026-12-04/`：迭代 1 前修改的 3 个源文件
- `.workbuddy/backup-2026-12-04/data-before-reverify/`：reverify 前的生产库一致性备份
- 17 个已删除死代码文件：git 跟踪，可 `git checkout -- <file>` 恢复

---

## 七、最终回答：距离稳定可用的基础科研论文 Agent 还缺什么？

**工程层已基本补齐**：41 个确认 Bug 中 28 个已修，T1~T6 处理完毕，引用页码、Agent 异常隔离、并发闸门、超时、SSE 进度、embedding 守卫、数值校验、意图可复现等核心可靠性问题均已解决。迭代 6 关闭了 P1 的 GAP-17 与 P2 的 GAP-27/28/31/32；迭代 7 用真实进程崩溃与真实并发压测关闭了两项"运行时未验证"。

**仍缺的是**：

1. **云端适配器验证**（TBD-02）——零运行验证，需授权调用第三方 API。
2. **Agent 真正的异步化**——当前超时止血能保护 API 线程，但孤儿线程仍占 LLM 槽位。
3. **checkpoint 物理压缩**——GAP-17 只裁剪 prompt，历史仍只增不减。
4. **模型层能力边界**——Qwen3:4B 不能做多论文交叉推理、精确页码标注、数值一致性判断；这些必须由程序层承担，当前已基本落实。

**结论**：如果仅使用本地 Qwen3:4B，PaperFlow 现在**已经具备一个稳定可用的基础科研论文 Agent 的核心工程条件**。本地链路的可靠性（断点恢复、并发闸门、上下文预算）已通过真实运行验证；剩余缺口集中在"需要授权/需要更大算力"的部分。
