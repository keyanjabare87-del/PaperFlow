# 研究 Agent 工作区

**更新日期**：2026-12-08
**状态**：端到端闭环 + 动态策略调整 + 分层记忆 + 检查点续跑 + 真实模型验证 + 真实引用图 + 自动恢复 + 跨进程 SSE 均已实现并通过测试。

---

## 1. 架构

不重写现有 LangGraph Agent，而是在它之外新增 `app/research/` 一层「研究编排」，复用现有 16 个工具、任务系统、SSE、模型路由：

```
用户目标
  → 意图识别（规则优先；7 类意图）
  → 问题拆解（子问题/核心概念/同义词/排除条件/检索式/数据源理由）
  → 计划生成（每子问题一条独立检索步骤；模型输出走严格 schema，失败回退规则）
  → 用户批准（可只批部分步骤、可改目标/参数）
  → 执行一步（工具白名单 + Pydantic 参数校验 + 统一结果信封）
  → 检查结果（命中数/错误类型/证据）→ 调整计划 / 询问用户 / 继续
  → 证据账本（paper_id / 候选 ID / 页码 / 原文 / 来源工具 / 可追溯 ID）
  → 结果综合（叙述 + 比较表 + 事实 / 推断 / 建议强制分离）
```

关键约束：
- 工具输入必须经 `StructuredTool.args_schema` 校验；模型自由文本**不是**工具结果；
- 工具输出统一为 `ok / tool / tool_call_id / summary / evidence / metrics / relations / error / retryable / trace_id`；
- 副作用工具（下载/导入/删除/改元数据）默认拒绝；高耗时工具（`summarize_paper`）也需确认；
- 非幂等操作失败后不自动重试；每会话最多 2 次改词调整，避免死循环。

## 2. 模块

| 模块 | 职责 |
|---|---|
| `app/research/planning.py` | 意图识别、工具白名单、计划模板与 schema 校验 |
| `app/research/strategy.py` | 子问题拆解、同义词/排除条件、检索式与数据源理由；空结果改词 |
| `app/research/executor.py` | 受控执行、参数校验、统一结果、证据/指标/关系抽取、路径脱敏 |
| `app/research/service.py` | 状态机、逐步执行、结果检查与计划调整、综合、记忆、自然语言指令 |
| `app/research/synthesis.py` | 比较表、保守冲突判定、研究空白推导、用户可读叙述 |
| `app/research/command.py` | 自然语言指令解析（跳过/重试/改参数/暂停/继续/取消/解释） |
| `app/research/enhanced.py` | 模型增强：长文综述生成、跨语言语义冲突判定，含严格引文校验与模板回退 |
| `app/research/store.py` | 独立 SQLite 持久化（schema v3） |

## 3. 数据与迁移

独立库 `data/api/research.sqlite`，不改论文库、任务库、向量库。

| 表 | 内容 |
|---|---|
| `research_sessions` | 会话目标、意图、状态、范围（含 `needs_input` / `adaptations`） |
| `research_plans` / `research_steps` | 计划快照 / 步骤（目标、理由、工具、参数、时间、结果、指标、失败、调整原因） |
| `research_evidence` | 证据：paper_id 或候选 ID、页码、原文、维度、来源工具、verified、trace |
| `research_decisions` | 批准/跳过/重试/改计划/调整/暂停/恢复/用户指令审计 |
| `research_strategies` | 版本化问题拆解与检索策略 |
| `research_memory` | 分层记忆：`task_state`（任务态）/ `preference`（用户显式保存）/ `evidence_fact`（证据事实） |
| `research_relations` | 论文关系边，含来源、获取时间与去重；引用边仅来自工具显式返回 |
| `research_checkpoints` | 安全检查点；副作用步骤标记为不安全，不允许自动恢复 |
| `research_narratives` | 模型生成的长文综述（章节 + 证据 ID），记录来源与模型信息，不存密钥 |
| `research_semantic_conflicts` | 语义冲突判定结果，按证据对去重，记录来源与获取时间 |

**迁移 v2**：给 `research_steps` 增加 `result_metrics / trace_id / checkpoint_id`，给 `research_evidence` 增加 `dimension / candidate_id / verified`；所有列先检查再 ALTER，可重复执行。
**迁移 v3**：新增 `research_narratives` 与 `research_semantic_conflicts` 两张表，逐条 `CREATE IF NOT EXISTS`，可重复执行。迁移与版本号写入同一事务。
**回滚**：停止服务后删除 `data/api/research.sqlite` 即可；论文库、任务库、Chroma 索引零影响。旧库不需要手工降级——v1/v2 库打开时会自动补列建表，旧数据不丢。

## 4. API

| 端点 | 用途 |
|---|---|
| `POST /api/v1/research/sessions` | 输入目标，生成策略与计划（不执行任何工具） |
| `GET /api/v1/research/sessions` / `GET /{id}` | 会话列表 / 快照（含策略、证据、关系、检查点） |
| `POST /{id}/approve` | 批准（可部分批准 + 修改参数） |
| `POST /{id}/run` / `POST /{id}/run_async` | 同步执行 / 走 TaskManager 的后台长任务（返回 task_id） |
| `POST /{id}/pause` / `POST /{id}/resume` | 暂停（当前步结束后生效）/ 从安全检查点恢复 |
| `POST /{id}/cancel` | 取消；已完成步骤不回滚 |
| `POST /{id}/steps/{step}/retry` / `skip` | 重试 / 跳过 |
| `POST /{id}/command` | 自然语言指令；需确认的指令先返回预览，`confirmed=true` 才执行 |
| `GET /{id}/explain` | 解释计划依据（策略、子问题、决策记录） |
| `GET /{id}/synthesis` | 叙述、比较表、事实/推断/建议、冲突、关系与不确定性 |
| `GET /{id}/strategy` / `memory` / `relations` | 策略 / 分层记忆 / 关系边 |
| `POST /{id}/preferences` | 用户显式保存偏好 |
| `POST /{id}/narrative` | 生成长文综述（`use_model` / `force` / `config_id`）；模型失败回退模板 |
| `POST /{id}/conflicts/analyze` | 跨语言语义冲突判定；模型引文不与账本逐字匹配即拒绝 |
| `GET /{id}/events?since=N` | SSE：阶段、计划进度、当前工具、改词诊断；断线按游标续传 |

## 5. 安全与可观测

- 工具白名单 + schema 校验；摘要做 Windows/Unix 绝对路径脱敏；内部堆栈不进 UI；
- 429 / 超时 → 可重试且只调整只读步骤；参数错 / 无权限 → blocked 需改计划；
- 恢复前检查 `started_at` 有值但 `ended_at` 为空的副作用步骤，标为 blocked 并要求用户确认；
- 数据源未返回显式引用/被引边时，`relations` 为空并给出能力边界说明；主题相关只标 `related_topic`；
- CCF/SCI 等级仍由目录工具给出，与模型推断分离；
- 模型增强**仅在显式调用**时执行：服务层默认 `use_model=False`，API 默认开启但需要用户在界面确认；证据账本为空时直接回退，不发起模型调用；
- 长文综述每段必须内联 `[EV-xxx]` 且 ID 必须在账本中；出现账本外的论文 ID / arXiv / DOI 整段丢弃；有效章节不足 2 节则回退确定性模板；
- 语义冲突判定要求模型逐字回抄两条证据原文（去标点后匹配），理由中夹带论文标识一律拒绝；同一论文内部差异不算跨论文冲突；
- SSE 事件缓冲在进程内；跨进程重启后从持久化步骤重建等价事件。

## 6. 验证

| 项 | 结果 |
|---|---|
| 后端全量 | **631 passed / 1 skipped / 3 subtests** |
| 研究 Agent 专项 | 原 51 + 新增 9 = **60 passed** |
| 前端 | `tsc -b` **0 错误**；`vitest` **17 passed** |
| 数据隔离 | 全量测试后 `research.sqlite` / `paper_registry_v2.sqlite` / `api_tasks.sqlite` 哈希不变 |
| 语法 | 8 个改动 `.py` 文件 AST 检查 0 错误 |

复现命令：

```bash
cd D:/学习/PapperFlow
D:/anaconda3/envs/local-agent/python.exe -m pytest tests/test_research_agent.py tests/test_research_agent_advanced.py tests/test_research_enhanced.py -q
D:/anaconda3/envs/local-agent/python.exe -m pytest -q
cd frontend && npx tsc -b && npx vitest run
```

环境：Windows / Python 3.11.18（conda `local-agent`）/ Node + Vite 6.4.6 / Chroma 1.5.9。研究模块不依赖 MCP。

## 7. 本轮补齐（2026-12-08）

原清单 7 项中 4 项此前已实现，本轮补齐剩余 4 项并修复 4 个真实缺陷。

| 原清单项 | 状态 | 验证方式 |
|---|---|---|
| 真实 Qwen3:4B 计划生成 | ✅ 已验证 | `tools/verify_research_model.py`：source=model，1.4s，通过 schema |
| 真实模型长文综述 | ✅ 已验证 | 同上：source=model，4 段，**1 段被引文校验丢弃**（防幻觉生效） |
| 真实模型语义冲突 | ✅ 已验证 | 跨语言样例连续 3 次稳定识别 contradiction |
| 真实引用图 API | ✅ 已接入 | OpenAlex `referenced_works` + `cites:`；实测 94 条参考文献、13 万被引 |
| 进程重启自动续跑 | ✅ 已实现 | 启动时 running→paused；含副作用会话不自动续跑；`resume` 恢复 |
| SSE 跨进程共享 | ✅ 已实现 | 事件落 `research_events` 表，自增 seq 作游标；跨连接测试通过 |
| 云端模型 / 多 worker | ⚠️ 部分 | 事件已跨进程；云端模型仍未验证（与项目本地优先策略一致） |

### 本轮修复的真实缺陷

1. **语义冲突被维度分桶饿死**：`dimension_of` 把两条同主题证据判成不同维度，
   `_conflict_pairs` 永远配不上对（实测 pairs=0）。改为未知维度与已知维度交叉配对。
2. **模型 a/b 字段顺序不保证**：模型会返回 `a=EV-2, b=EV-1`，原实现假定
   quote_a 对应 left，导致引文错配被拒。改为按"引文属于哪条证据"判定。
3. **a/b 字段带杂质**：模型写成 `EV-2（P-B）：原文`，原实现整条丢弃。
   改为提取首个 `EV-xxx`；引文同样剥离前缀后再逐字比对。
4. **OpenAlex 短 ID 无法解析**：正则要求 ≥4 位数字，`W2` 之类返回 None。

### 当前验证基线

| 项 | 结果 |
|---|---|
| 后端全量 | **639 passed / 1 skipped / 3 subtests** |
| 研究专项 | 67 passed（原 60 + 冲突回归 3 + 引用图 2 + 自动恢复 2 + 跨进程 1） |
| 前端 | `tsc -b` 0 错误；`vitest` 17 passed |
| 真实模型 | Qwen3:4B 三条路径均实际调用成功 |

### 仍未验证 / 未实现

- 云端模型（OpenAI/Anthropic 兼容）在 research 任务下的端到端表现；
- 多 worker 部署下的**并发执行**（事件已共享，但任务分派仍是单进程）；
- 引用图只接 OpenAlex；Semantic Scholar 引用边未接入（两者 ID 体系不同）；
- 长文综述与语义冲突的**质量评估**：目前只验证"通过校验/不编造"，没有人工评分或基准。

---

## 8. 检索源补充：OpenReview（2026-12-08）

**用户原需求为「增加 dblp」，实测后改为 OpenReview**，原因如下（实测数据，非推断）：

| 源 | 实测结果 |
|---|---|
| dblp `search/publ/api`（JSON/XML） | **HTTP 202 + "Making sure you're not a bot!"**，被反爬拦截 |
| OpenReview `/notes` 列表端点 | **403 ChallengeRequiredError**，同样有反爬验证 |
| OpenReview `/notes/search` | **HTTP 200，~0.5s**，可用 |

项目 `schemas.py` 早已预留 `SOURCE_OPENREVIEW` 及权威度权重，注释明确写着
"替代已启用反爬的 dblp"，但客户端源码缺失（仅剩 pyc 缓存）。本轮恢复并实现。

### 能力边界（写入代码，不假装）
- 只用实测可用的 `/notes/search`；
- 结果中混有 **DBLP 导入记录**（invitation 含 `DBLP.org/-/Record`），
  标记 `source_ids["openreview_origin"]="openreview_dblp_import"`，其 venue **不写入**
  `publication`（避免 CCF 判定把二手 venue 当官方结论）；
- 只有 `decision=Accept` 或明确会议 venue 的官方投稿才写 `publication`；
- 同一论文多条 invitation 记录源内去重，official 优先；
- 年份由 `search_service` 统一过滤，客户端只放大抓取量。

### 验证
- 单元测试 10 passed（模拟响应，不访问网络）：DBLP 不冒充官方、官方接收写入 publication、
  去重、年份解析、403 抛错不静默返回空；
- 端到端：`SearchQuery(topic='multimodal learning', sources=['openreview'],
  year_from=2024, year_to=2026)` → 5 篇，年份全在区间内，errors=[]；
- 全量后端 **649 passed / 1 skipped**；前端 `tsc -b` 0 错误、`vitest` 17 passed。

### 仍未解决
- dblp 官方 API 仍不可用；若确实需要其数据，只能走离线 dump 或第三方镜像，
  未实现（不会用不稳定的接口冒充可用）。
- OpenReview 拿不到可靠的「会议官方接收列表」——列表端点被 403 拦截，
  搜索结果以 DBLP 导入为主。因此不要把它当作接收状态权威源。

---

## 9. 前端渲染错误修复（2026-12-08）

**症状**：`/research` 页面白屏，console 报
`Cannot read properties of undefined (reading 'length')`。

**根因**：`frontend/src/api/client.ts` 的 `request()` 已经把后端 envelope
解包成 `response.data.data` 返回。但 `research.ts` 的所有 API 方法泛型又多包了一层
`<{ data: X }>`，页面据此写 `sessionsQuery.data.data.length` —— 实际运行时
`query.data` 就是数组本身，`.data` 为 undefined，访问 `.length` 直接崩。

TypeScript 由于类型标注错误**没有报错**（它认为 `.data` 存在），所以单靠 `tsc` 无法发现。
改用 Chrome + Playwright 抓 `pageerror` 才定位到精确行号
（`Research.tsx` 的 `sessionsQuery.data.data.length`）。

**修复**：
- `researchApi` 所有方法泛型去掉多余的 `{ data: ... }` 包装；
- 页面所有 `.data.data` / `result.data` 改为直接访问；
- 顺带把大量裸 `.length` 改为 `(x ?? []).length`，修复 `?.` 只保护一层的问题；
- 修正 `snapshot.evidence?.length ?? 0 ? (...)` 的运算符优先级（原写法会吞掉三元）。

**回归防护**：新增 `frontend/src/api/research.test.ts`（4 项），钉住
"researchApi 返回业务数据本身"的契约。

**验证**：
- `/research`、`/discovery`、`/` 三个页面用真实 Chrome 抓 console，`/research` 0 错误；
- 点击会话展开嵌套查询后仍 0 错误；
- 前端 `tsc -b` 0 错误、`vitest` **21 passed**；后端 **649 passed / 1 skipped**。

---

## 10. "综合面板一直空白且停在 planning" 修复（2026-12-08）

用户反馈：创建「查找进三年的多模态对齐综述」后，研究综合显示"没有可用证据"，
且状态一直 planning。实测发现是**三个独立问题叠加**：

### 问题 1：会话其实已执行，页面显示旧状态
后端会话状态为 `completed`（2 步完成、16 条证据），但页面停在 planning。
根因是上一节的前端 envelope 解包 bug 导致页面渲染崩溃，用户看到的是崩溃前的旧画面。
该问题已随第 9 节修复。

### 问题 2：候选证据被 synthesize 全部过滤（真 bug）
`search_papers_online` 返回的是**候选论文**（`coverage=candidate`、`candidate_id=C-xxx`），
不是已入库论文。synthesize 有一行 `if coverage == "candidate": continue`，
导致"只检索、未下载"的会话综合面板**永远空白**。

修复：候选作为「检索发现事实」纳入 facts，但严格标注：
- `kind="candidate"`、`coverage="candidate"`、`paper_id=""`
- statement 写「检索到候选论文：<title>」，不冒充论文原文结论
- 新增 2 项回归测试防止再次退化

验证：同一会话从 0 facts → **16 facts / 2 inferences / 1 suggestion**。

### 问题 3：中文时间表达污染检索词（相关性差）
用户写「**进**三年」（"近"的错别字），规则策略把整句「进三年的多模态对齐」
当作检索词，`year_from=0`。结果召回大量无关论文（生鲜电商、城镇化等）。

修复：
- `_year_hint` 兼容「进N年」等错字与中文数字；
- `_strip_time_phrase` 在概念抽取前剥离时间表达；
- 结果：检索词变为「多模态对齐」，`year_from=2023`。

新增回归测试 `TestTimePhraseExtraction`。

### 交互改进
- planning 状态顶部增加 Alert：「计划已生成，尚未执行」并说明需点「批准计划」→「执行」；
- 刷新页面后自动选中最新会话，避免面对空面板。

### 验证
- 后端 **653 passed / 1 skipped**；前端 tsc 0 错误、vitest 21 passed；
- 真实 Chrome：页面 0 错误，综合面板显示「论文证据（16）」；
- 端到端新会话：query=「多模态对齐」/ year=2023 → 2 步完成 → 16 facts。

### 仍未解决
检索结果仍有主题噪音（如"多模态教学模式对高中英语听力焦虑"）。
这是**数据源召回质量**问题，不是代码 bug；可后续通过相关性打分过滤或
引入 rerank 改善，当前如实展示候选，不伪装成精确命中。
