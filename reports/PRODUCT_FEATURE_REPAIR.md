# PRODUCT_FEATURE_REPAIR — PaperFlow 功能修复报告

> 日期：2026-12-03
> 范围：本轮产品级验收中**实际发现**并修复的缺陷，按 P0–P3 分级。
> 原则：每项修复都有对应验证（单测 / 接口实测 / 真实脚本），不做无证据的"优化"。

---

## 0. 统计

| 级别 | 数量 | 说明 |
|---|---|---|
| P0 | 3 | 数据安全 / 严格过滤失效 / 核心功能不可用 |
| P1 | 6 | 自然语言 Agent、批量处理、本地导入、RAG、任务执行重大缺陷 |
| P2 | 5 | 性能、交互、分类、统计、体验 |
| P3 | 2 | 可选增强（已实现但未做端到端） |

后端测试：**493 passed**（本轮新增 21 项：CCF 判定 16 + 严格过滤 5）。

---

## 1. P0 —— 数据安全 / 严格过滤 / 核心功能

### P0-1 CCF-A 严格下载模式缺失（严格过滤完全不存在）

* **现象**：整个项目没有任何 CCF 概念，"只下载 CCF-A 论文"无法实现；等级只能靠模型凭印象判断。
* **风险**：一旦用 LLM 判断等级，等于把"权威目录匹配"变成"模型主观评级"，会出现把 B/C 论文放进 A 类队列的事故。
* **修复**：
  - `app/discovery/ccf.py`（新）：目录加载、venue 归一化、候选抽取、等级判定、证据生成；
  - `tools/build_ccf_catalog.py`（新）：从 **CCF 官方 PDF** 解析目录 → `data/ccf/ccf_catalog_{2019,2022,2026}.json`；
  - `app/api/schemas.py`：`SearchRequest.ccf_only/ccf_rank`、`DownloadRequest.ccf_only`；
  - `app/api/services/api_service.py`：`search()` 附加判定并过滤；`submit_download()` Fail-Closed 过滤；
  - `app/api/routers/ccf.py`（新）：`/ccf/catalog`、`/ccf/check`、`/ccf/paper/{id}`。
* **关键约束（Fail-Closed）**：
  - 只有状态为 `CCF-A` 才放行；`UNKNOWN` / `NOT_LISTED` / `AMBIGUOUS` / B / C 一律拒绝；
  - **下载提交时判定一次 + 每篇下载前再判定一次**；
  - 无判定结果的候选默认拒绝（不默认放行）；
  - 拒绝原因写进任务参数（可在任务中心复查）；
  - 下载成功后把判定证据写入新表 `paper_ccf_evidence`。
* **验证**：`tests/test_ccf.py`（16 项）、`tests/test_ccf_download_filter.py`（5 项）；
  实测 `search(ccf_only=True)` → 12 篇候选全部 `NOT_LISTED` 被排除、0 进入结果集。
* **改动文件**：`app/discovery/ccf.py`、`app/discovery/schemas.py`（venue_hint）、
  `app/discovery/arxiv_client.py`、`app/discovery/deduplicator.py`、
  `app/api/routers/ccf.py`、`app/api/routers/search.py`、`app/api/routers/papers.py`、
  `app/api/schemas.py`、`app/api/errors.py`、`app/api/services/api_service.py`、
  `app/models/service.py`、`app/download/download_manager.py`、`tools/build_ccf_catalog.py`、
  `resources/ccf/*`、`tests/test_ccf.py`、`tests/test_ccf_download_filter.py`

### P0-2 目录数据必须是官方发布件（禁止伪造目录）

* **现象**：没有目录数据时，最容易走"手写一份 A 类会议名单"的路子——不可追溯、会漂移、等级口径不可核对。
* **修复**：目录来自 CCF 官网 PDF（用户提供的第七版 + 官网 2019/2022 版），解析后逐条记录：
  `catalog_version / applicable_from / applicable_to / source_page / source_file_sha256 / entries[]`。
* **验证**：与官方公布条目数核对一致 —— 2026 版"人工智能"会议 7/13/20、期刊 4/22/37；
  2022 版条目数与 2019 版同样核对通过；ICLR 在 2026 版升为 A（版本差异真实生效）。

### P0-3 Agent 删除/下载等不可逆动作缺少确认闸门

* **现象**：`delete_paper` 工具可以直接删库并删向量；`download_selected_papers` 没有 OA 之外的任何二次确认。
* **修复**：
  - `delete_paper` 工具必须显式 `confirm=true` 才执行，否则只返回影响范围；
  - Agent 系统提示要求"涉及删除等不可逆操作先向用户确认"；
  - 批量下载仍由后端强制"仅开放获取"，并保留批量确认参数；
  - 本地导入工具拆成"只读扫描"与"确认后导入"两个工具，Agent 扫描后必须征得确认。
* **验证**：验收用例 7 中 Agent 扫描后主动要求确认，未擅自导入。

---

## 2. P1 —— 核心能力缺陷

### P1-1 Agent 的工具 schema 从未发给模型（本轮最严重的功能性缺陷）

* **现象**：Agent 回答"我已调用 `list_papers` 工具…"，但工具从未被调用——模型在**编造工具调用**。
* **根因**：`agent_node` 里 `_resolve_client()` 返回未 `bind_tools` 的客户端，工具 schema 根本没进请求。
* **修复**：`app/graph/agent_nodes.py` —— 默认模型用 `llm_with_tools`；指定模型时 `client.bind_tools(TOOLS)`。
* **验证**：同一提示修复前后对比 —— 修复前 `工具序列: []`，修复后 `工具序列: ['list_papers']` 且返回真实 3 篇论文。

### P1-2 Agent 缺系统提示 + 长期记忆未注入

* **现象**："帮我整理本地论文"被当成闲聊；`memory_retrieve` 查到的记忆从未进入对话。
* **修复**：`AGENT_SYSTEM_PROMPT`（角色、工具使用规则、CCF 严格性、失败如实上报、简洁输出）；
  记忆上下文拼进 SystemMessage。
* **验证**：验收日志出现 `[Memory] 新增：用户将 D:/…/papers 文件夹中的论文导入知识库以进行问答`。

### P1-3 Agent 工具指向旧登记表（"库里有论文却说没有"）

* **现象**：工具走 `app.rag.registry`（旧库 `paper_registry.sqlite`），生产库早已迁到 v2 → 永远返回空。
* **修复**：重写 `app/tools/paper_tools.py`，全部改用 `PaperManagementService` / `LibraryService` / v2 登记表；
  并新增 8 个工具：在线检索、批量下载、文件夹扫描、确认导入、CCF 判定、目录查询、任务查询、摘要、分类。
* **验证**：验收用例 4 返回真实 3 篇论文（含索引状态）；`GET /api/v1/agent/tools` 返回 16 个工具。

### P1-4 Agent 没有 HTTP 入口（自然语言能力无法被前端使用）

* **修复**：新增 `app/api/services/agent_service.py`（SqliteSaver 持久化会话、工具轨迹回传、
  请求级模型选择、步数上限）与 `app/api/routers/agent.py`（`POST /agent/chat`、`GET /agent/tools`）。
* **验证**：HTTP 实测 258s 返回真实答案与 `steps`（工具名 + 参数 + 结果摘要）；前端"AI 助手 → Agent 对话"页签已接入。

### P1-5 本地文件夹导入能力缺失

* **修复**：新增 `app/library/folder_import.py`（扫描预览 + 批量导入）与
  `app/api/routers/imports.py`（`POST /import/scan`、`POST /import/start`）；
  导入时**复制副本**到 `data/papers/imported/`，原件零改动；扫描版 PDF 标记 `needs_ocr` 并说明无 OCR 能力。
* **验证**：隔离环境实测：扫描 4 个 PDF（3 个库中已有 / 1 个可导入），导入 1 篇 12 页 → 97 分块 → 2.0s；
  原件字节数与存在性不变。

### P1-6 CCF 判定被 arXiv 的"录用线索"卡死

* **现象**：arXiv 候选几乎不带 venue → CCF-A 过滤恒为 0，用户以为功能坏了。
* **修复**：`PaperMetadata.venue_hint` 新字段（来自 arXiv `comment`），纳入 venue 候选；
  候选清洗支持"Accepted to …""To appear at …"等前缀；缩写键不再受长句 precision 阈值误伤。
* **验证**：`"Accepted to CVPR 2025"` → CCF-A（CVPR, CCF-2022）；`"arXiv preprint"` → NOT_LISTED。

---

## 3. P2 —— 性能、交互与体验

### P2-1 Agent 单轮可能生成 19 分钟（无上限）

* **修复**：`build_legacy_chat_model(num_predict=...)` + Agent 侧上限 3072（qwen3 思考 token 也计入，
  设 1200 会让回答被思考耗尽而变空——这是实测踩到的坑）。
* **验证**：同一用例修复前 1144s、修复后 245s。

### P2-2 摘要工具输出错误（"没有产出结构化字段"）

* **根因**：`AnalysisOutcome.to_dict()` 没有 `structured` 键，结构化内容在 `analysis_json` 列里。
* **修复**：改为从 `analysis_store` 读取并解析 `analysis_json`；已有结果默认复用（`force=true` 才重跑，
  避免每篇重跑 58s 的模型调用）。
* **验证**：验收用例 6 重跑输出真实结构化字段（research_problem / methodology + 页码 + 证据核验统计）。

### P2-3 模型对 CCF 目录内容"张口就来"（幻觉）

* **现象**：回答"计算机视觉领域有哪些 A 类会议"时，模型说"无任何 A 类会议""ICCV 是 C 类""目录是 2024 版"——全错。
* **修复**：新增 `list_ccf_catalog` 工具（返回目录版本、适用年份、命中条目与等级，支持中文领域词映射），
  并在系统提示中规定"涉及目录内容必须先查工具"。
* **验证**：同一问题修复后正确列出 CVPR / ICCV / IEEE VIS / IJCV / TIP / TVCG 并标注来源链接。

### P2-4 文献库列表"全表取回再切片"

* **修复**：`PaperRegistry` 增加 `_filters/count_papers/limit/offset`，API 层改为 SQL 分页 + 计数下推。
* **验证**：5003 篇合成数据 A/B —— SQL 分页 18.01ms vs 全表切片 60.09ms（**3.3×**）；3 篇时无差异（连接开销主导）。

### P2-5 "重新分类"对没有分析结果的论文必然失败

* **修复**：`_run_reclassify` 检测到"缺少结构化分析"时先补一次分析再分类。
* **验证**：隔离环境实测（先分类 → 报缺少分析 → 补分析 → 分类成功）。

### P2-6 `/search` 响应泄漏内部常量

* **根因**：`RICHNESS_FIELDS` 在 dataclass 里缺 `ClassVar`，被 `asdict()` 当成字段序列化。
* **修复**：标注 `ClassVar[Sequence[str]]`。检索响应实测不再出现该键。

### P2-7 概览页"失败任务原因"恒为空

* **根因**：聚合读的是不存在的 `error_message`，任务表里失败原因在 `message`。
* **修复**：按状态取 `message`。实测失败任务显示真实原因
  （如 `ValueError: too many values to unpack`）。

### P2-8 路径泄漏（服务器绝对路径进 HTTP 响应）

* **修复**：论文详情 `file.path`→`file.name`、`download.pdf_path`→`pdf_name`；
  模型列表去掉 `stats.db_path`；健康检查去掉 `task_db`。

---

## 4. P3 —— 可选增强（已实现，端到端未做）

| 项 | 状态 |
|---|---|
| 多版本目录（2019/2022/2026）自动按年份选择 | 已实现并单测；生产环境只需保留 `data/ccf/*.json` |
| `list_ccf_catalog` 中文领域词映射 | 已实现（17 组映射）；覆盖面未穷尽，属可扩展项 |

---

## 5. 未修复（明确留待后续，附原因）

| 问题 | 原因 / 计划 |
|---|---|
| Agent 缺少流式输出 | 需要后端新增 SSE 端点；本轮用同步返回整轮结果，避免"伪流式" |
| 按方法/数据集筛选文献库 | 需把结构化字段提升为可查询列（涉及 schema 迁移） |
| 导入"仅重试失败项"入口 | 前端任务结果里已带失败明细，补一个按钮即可（下一阶段） |
| 逐文件断点续跑 | 需要导入任务持久化游标 |
| 任务结果 → 论文详情跳转 | 前端一处路由参数（下一阶段） |
| 会议 Full/Regular 与 Short/Demo 区分 | 目录只到会议级别，无法从目录判定 |
| 云端供应商真实 Key 端到端 | 缺真实凭证；协议层已用 MockTransport 覆盖 |
| 前端路由懒加载 / AntD 按需引入 | 收益明确但与本轮功能缺陷无关，留作性能专项 |
