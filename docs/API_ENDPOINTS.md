# PaperFlow API 接口清单与前端接入说明

> 阶段 9 增量（模型管理 / Dashboard / reindex）见文末 §六；§五的历史边界已就地更新。

- 版本：0.1.0（`app/api/`）
- 交互式文档：服务启动后访问 `http://127.0.0.1:8600/docs`（Swagger UI）与 `/redoc`
- 统一信封：成功 `{"success":true,"data":...,"message":""}`；
  失败 `{"success":false,"error_code":"...","message":"...","details":{...}}`

---

## 一、启动命令

```powershell
# conda 环境 local-agent，项目根目录 D:\学习\PapperFlow
D:\anaconda3\envs\local-agent\python.exe -m uvicorn app.api.main:app --host 127.0.0.1 --port 8600

# 或者
D:\anaconda3\envs\local-agent\python.exe -m app.api.main

# 鉴权（可选）：先设置环境变量再启动
set PAPERFLOW_API_KEY=your-secret     # PowerShell: $env:PAPERFLOW_API_KEY="your-secret"
```

环境变量见 `.env.example` 的「API 层」一节（HOST/PORT/KEY/任务并发/超时/日志级别）。

---

## 二、接口清单

| # | 方法 | 路径 | 类型 | 说明 |
|---|---|---|---|---|
| 1 | GET | `/api/v1/health` | 同步·免鉴权 | Ollama 可用性 + 任务统计 |
| 2 | GET | `/api/v1/llm/preflight` | 同步 | 发一次 `num_predict=1` 真实请求，验证模型已加载 |
| 3 | POST | `/api/v1/search` | 同步 ≤90s | 学术检索（OpenAlex/Crossref/arXiv/S2） |
| 4 | POST | `/api/v1/download` | 异步 | 批量下载候选 PDF（`C-` 候选 ID） |
| 5 | POST | `/api/v1/pipeline` | 异步 | 检索→下载→分析→分类→入库（LangGraph 全流程） |
| 6 | GET | `/api/v1/tasks/{task_id}` | 同步 | 任务状态/阶段（双语）/进度/结果摘要/错误/生命周期字段 |
| 6b | GET | `/api/v1/tasks/{task_id}/events` | SSE | 实时事件流（status/progress/done），0.5s 间隔可调，终态自动关闭 |
| 7 | GET | `/api/v1/tasks` | 同步 | 任务列表（可按 status 过滤） |
| 8 | POST | `/api/v1/tasks/{task_id}/cancel` | 同步 | 取消（pending 直接取消；download 协作式取消） |
| 9 | POST | `/api/v1/tasks/{task_id}/resume` | 异步 | pipeline 断点恢复（checkpoint + 原 thread_id） |
| 10 | GET | `/api/v1/papers` | 同步 | 文献库分页列表（keyword/category/year） |
| 11 | GET | `/api/v1/papers/{paper_id}` | 同步 | 论文详情（元数据+分析+分类+下载+文件状态） |
| 12 | POST | `/api/v1/papers/{paper_id}/analyze` | 异步 | 单篇结构化分析（52–102s） |
| 13 | POST | `/api/v1/qa` | 同步 ≤180s | RAG 证据问答 |
| 14 | POST | `/api/v1/compare` | 异步 | 多论文比较（2–10 篇，结果含 markdown 报告） |
| 15 | POST | `/api/v1/papers/{paper_id}/reparse` | 异步 | 重新解析（PDF→解析→抽取） |
| 16 | POST | `/api/v1/papers/{paper_id}/reclassify` | 异步 | 重新分类（强制重跑） |

### 请求/响应示例

**3) 搜索**

```bash
curl -X POST http://127.0.0.1:8600/api/v1/search -H "Content-Type: application/json" \
  -d '{"query":"multimodal alignment","limit":3,"year_start":2023}'
# data: { results: [ {paper_id: "C-...", title, authors, year, pdf_url, ...} ],
#         total, search_id: "20261202-120650-...", stats:{raw_count, deduped_count}, warnings:[...] }
```

**4) 下载**（先 search 拿候选 ID）

```bash
curl -X POST http://127.0.0.1:8600/api/v1/download -H "Content-Type: application/json" \
  -d '{"paper_ids":["C-0e7723e8bf68"],"search_id":"20261202-120650-multimodal-alignment"}'
# data: { task_id, status:"pending", kind:"download" }
```

**5) 流水线**（三段开关映射到既有工作流的 search/download/full 三种模式）

```bash
curl -X POST http://127.0.0.1:8600/api/v1/pipeline -H "Content-Type: application/json" \
  -d '{"query":"多模态对齐 综述","limit":3,"auto_download":true,"auto_analyze":true,"auto_classify":true}'
# 不支持 auto_analyze=true + auto_classify=false（422，见错误处理）
```

**6) 任务查询**（生命周期字段：started_at/completed_at/duration/result_summary/error_message）

```bash
curl http://127.0.0.1:8600/api/v1/tasks/task-xxxx
# data: { task_id, kind, status, current_stage, progress:[最近200行],
#         message, result:{...}, errors:[...], thread_id, resumable }
```

**13) RAG 问答**

```bash
curl -X POST http://127.0.0.1:8600/api/v1/qa -H "Content-Type: application/json" \
  -d '{"question":"编码器由多少层堆叠而成？","paper_id":"P-d87d482d5ae7","top_k":6}'
# data: { answer, answerable, reason,
#         citations:[{fact,paper_id,title,page,quote,verified,exact}],
#         evidence:[{evidence_id,paper_id,title,page,score,excerpt}] }
```

---

## 三、错误码

| error_code | HTTP | 场景 |
|---|---|---|
| INVALID_PARAM | 422 | 参数校验失败（Pydantic）/ 非法开关组合 / 候选未找到 |
| PAPER_NOT_FOUND | 404 | paper_id 不存在 |
| TASK_NOT_FOUND | 404 | task_id 不存在 |
| SERVICE_UNAVAILABLE | 503 | Ollama 无法连接 |
| MODEL_LOAD_FAILED | 503 | 模型未拉取（Ollama 404） |
| MODEL_INFERENCE_FAILED | 502 | 模型推理失败（Ollama 5xx/超时） |
| SEARCH_SOURCE_FAILED | 502 | 所有检索源失败（部分失败在 warnings 中，仍是 200） |
| SEARCH_TIMEOUT | 504 | 检索超过 PAPERFLOW_API_SEARCH_TIMEOUT |
| DOWNLOAD_FAILED | 502 | 任务内全部候选下载失败 |
| PDF_PARSE_FAILED | 502 | 分析任务中 PDF 解析失败（含扫描件无文本层） |
| ANALYSIS_FAILED | 502 | 结构化抽取失败 |
| TASK_NOT_CANCELLABLE | 409 | 任务已结束，或该类型不支持运行中取消 |
| TASK_NOT_RESUMABLE | 409 | 非 pipeline 任务 / 状态不允许恢复 |
| TASK_QUEUE_FULL | 429 | 等待任务数超过 PAPERFLOW_API_TASK_QUEUE_MAX |
| AUTH_FAILED | 401 | X-API-Key 缺失或不正确 |
| INTERNAL_ERROR | 500 | 未预期错误（堆栈只进日志） |

> **防重复提交**（Phase 6）：提交类接口支持 `Idempotency-Key` 请求头——同键直接返回
> 原任务；未带键时，同类型+同参数且 60s 窗口内的 **pending/running** 任务自动合并，
> 响应携带 `duplicate=true` 与合并提示。已完成的快速任务重复提交按新任务执行
> （缓存命中，0 次模型调用）。

---

## 四、任务系统设计（摘要）

- 状态机：`pending → running → completed | failed | cancelled`；pending 还可在未启动前转 cancelled/failed，终态不可逆；恢复创建新任务并继承 checkpoint thread_id；
- 持久化：独立 SQLite `data/api/api_tasks.sqlite`（**未改动** `paper_registry_v2.sqlite` 结构）
- 执行：进程内 `ThreadPoolExecutor`，默认 2 个 worker（LLM 单实例串行推理）
- 进度：工作流节点 `emit` 文本实时写入任务行（保留最近 200 行），`current_stage` 由事件前缀映射
- 取消：pending 直接取消；download 任务在"论文之间"协作式取消；其余运行中任务返回 409
- 中断恢复：pipeline 任务的 LangGraph `thread_id = task_id`，启用 `SqliteSaver` checkpoint。
  服务重启后遗留任务标为 failed（`resumable=true`），`POST /tasks/{id}/resume`
  以同一 thread_id 继续 invoke，从上一个 checkpoint 接着跑
- 任务运行中每 10 秒刷新心跳；启动恢复只处理超过 60 秒无心跳的任务，非 pipeline 仅标记失败并建议人工检查，不自动重试；任务详情返回失败阶段、retryable、recommended_action 和最近心跳。
- 重启保护：启动时自动把遗留 pending/running 标记为 failed（不误报为运行中）

---

## 五、前端接入（React）

- 前端目录：`frontend/`（React 18 + TypeScript + Vite 6 + Ant Design 5）；
- 开发环境：`npm run dev` → `http://localhost:5173`，`/api` 由 Vite 代理到 `http://127.0.0.1:8600`；
- 生产环境：`npm run build` 产物由同源反向代理提供，`/api` 指向 FastAPI；
- 鉴权：后端设置 `PAPERFLOW_API_KEY` 时，前端从 `sessionStorage` 读取访问 Key 并附加
  `X-API-Key`；**不写入 VITE_* 变量、不进入构建产物、不记录到日志**；
- 类型来源：`frontend/src/api/types.ts` 依据 `app/api/schemas*.py` 与真实响应定义；
- SSE：`frontend/src/hooks/useTaskEvents.ts` 使用 fetch-stream（原生 EventSource 不能带鉴权头）。

> 旧 Dify/Docker 接入方案已废弃并清理；历史审计见 `reports/DIFY_UI_AUDIT.md`。

## 六、阶段 9 新增接口

### 6.1 Dashboard

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/dashboard` | 论文/索引/任务/模型/用量聚合（3s 进程缓存；真实数据） |

### 6.2 模型管理

统一信封与鉴权同业务接口；**任何响应都不包含明文 API Key**。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/models` | 列表（`kind=chat|embedding`、`enabled_only`） |
| POST | `/api/v1/models` | 新增（`api_key` 只在此请求体出现一次） |
| GET | `/api/v1/models/{id}` | 详情 |
| PUT | `/api/v1/models/{id}` | 部分更新（不传 key 保留；空串清除） |
| DELETE | `/api/v1/models/{id}` | 删除（默认/最后一个对话模型不可删） |
| POST | `/api/v1/models/{id}/test` | 连接测试（优先无额度探测，必要时 1-token） |
| POST | `/api/v1/models/{id}/enable` / `disable` | 启停（默认模型不可禁用） |
| GET/PUT | `/api/v1/models/default` | 查看/设置默认 |
| GET | `/api/v1/models/tasks` | 任务绑定视图（含实际解析结果） |
| PUT | `/api/v1/models/tasks/{task_type}` | 绑定/解绑（`config_id=null` 解绑） |
| GET | `/api/v1/models/effective` | 生效视图（默认/任务/embedding/凭证后端） |
| GET | `/api/v1/models/capabilities` | 供应商能力 + 任务类型目录 |
| GET | `/api/v1/models/providers` | 供应商目录 |
| GET | `/api/v1/models/usage` | 全局调用概览 + 最近调用 |
| GET | `/api/v1/models/{id}/usage` | 单配置调用历史与 token |
| GET | `/api/v1/models/embedding` | 向量集合模型/维度/是否需重建（只读） |
| POST | `/api/v1/models/embedding/ensure-metadata` | 补齐集合元数据（非破坏） |

请求示例：

```json
POST /api/v1/models
{
  "provider": "deepseek",
  "model_name": "deepseek-chat",
  "api_key": "sk-...",
  "temperature": 0.3,
  "timeout_s": 120
}
```

响应（节选）：

```json
{"success": true, "data": {
  "id": "cfg-1a2b3c4d5e", "provider": "deepseek", "kind": "chat",
  "model_name": "deepseek-chat", "has_key": true, "key_hint": "sk-a…3f9a",
  "enabled": true, "is_default": false
}}
```

### 6.3 索引重建

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/papers/{paper_id}/reindex` | 异步任务：删除该篇旧分块 → 重新切块写入 |

任务类型为 `reindex`，可用任务中心查询进度；失败返回 `INDEX_FAILED`。

### 6.4 新增错误码

| 错误码 | HTTP | 含义 |
|---|---|---|
| `MODEL_CONFIG_INVALID` | 422 | 配置参数非法（缺 Key/URL 非法/不可删除等） |
| `MODEL_CONFIG_NOT_FOUND` | 404 | 配置 ID 不存在 |
| `MODEL_AUTH_FAILED` | 502 | 上游 401/403 |
| `MODEL_RATE_LIMITED` | 429 | 上游 429 或本地队列超时 |
| `MODEL_TIMEOUT` | 504 | 模型调用超时 |
| `MODEL_CAPABILITY_UNSUPPORTED` | 422 | 调用了未声明能力 |
| `EMBEDDING_MISMATCH` | 409 | embedding 模型/维度与集合不一致 |
| `INDEX_FAILED` | 502 | 重建索引失败 |

### 6.5 请求级模型选择

`POST /api/v1/qa` 与 `POST /api/v1/compare` 增加可选字段：

```json
{"question": "...", "model_config_id": "cfg-1a2b3c4d5e"}
```

不传时按"任务绑定 → 全局默认"解析；显式 ID 非法会立即 422/404，不会静默回退。

---

## 七、文献库管理接口（阶段 2 新增）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/papers/facets` | 分类 / 年份 / 索引状态清单（含计数），供筛选器 |
| PUT | `/api/v1/papers/{paper_id}` | 编辑元数据（含 publication/DOI/arXiv ID/ISSN） |
| DELETE | `/api/v1/papers/{paper_id}?delete_file=false` | 移除论文：先删向量 → 再删数据库行 → 可选删 PDF |

说明：

- `GET /papers` 新增 `index_status` 查询参数（`pending/processing/indexed/failed`），
  分页与计数都在 SQL 层完成（不再"全表取回再切片"）；
- `PUT` 只提交需要修改的字段，未传字段保持原值；未知字段直接 422（`extra=forbid`），
  避免拼错字段被静默忽略；标题变更会同步 `paper_analysis` / `paper_classification` /
  `paper_downloads` 三张卫星表；
- 详情响应的 `paper.metadata_provenance` 提供字段来源/人工锁定信息，`metadata_history`
  提供修改前后值与来源；兼容扩展及备份回滚说明见 [`ACCEPTANCE.md`](ACCEPTANCE.md)；
- `DELETE` 默认 **保留 PDF**（只删库记录与向量）。`delete_file=true` 才删文件，
  前端必须二次确认；删除顺序保证向量删除失败时数据库记录仍完整、可重试；
- 响应中的路径字段统一收敛为文件名（`file.name` / `download.pdf_name`），不返回服务器绝对路径。

### 7.1 新增错误码

| 错误码 | HTTP | 含义 |
|---|---|---|
| `VECTOR_STORE_ERROR` | 502 | 向量删除/写入失败（此时数据库记录未被修改） |

### 7.2 前端托管

`npm run build` 后 FastAPI 直接托管 `frontend/dist`：

- `GET /`、`GET /library`、`GET /tasks` → `index.html`（SPA fallback）
- `GET /assets/*` → 构建产物
- `GET /api/*` 未匹配 → JSON 404（不会被 HTML 兜底掩盖）

---

## 八、CCF 等级与本地导入（阶段 10 新增）

### 8.1 CCF 判定

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/ccf/catalog` | 目录版本清单（版本、适用年份、条目数、源文件 SHA256、官方发布页） |
| POST | `/api/v1/ccf/check` | 批量判定 venue：`{"items":[{"venue":"CVPR","year":2024}]}` |
| GET | `/api/v1/ccf/paper/{paper_id}` | 单篇判定 + 下载时留档的认证证据 |

判定**不调用大模型**：结果来自随项目发布的 CCF 官方目录数据（`resources/ccf/ccf_catalog_*.json`），
返回字段包含：论文标题、出版年份、Venue 原串、Venue 标准名、CCF 等级、目录版本、
数据来源（源文件 SHA256）、命中条目、匹配方式、判断时间、匹配说明。

状态：`CCF-A` / `CCF-B` / `CCF-C` / `NOT_LISTED`（非收录）/ `UNKNOWN`（信息不足）/ `AMBIGUOUS`（歧义）。

### 8.2 严格下载（Fail-Closed）

`POST /api/v1/search` 增加 `ccf_only`（bool）与 `ccf_rank`（A/B/C，默认 A）：
只返回经目录确认的对应等级候选，过滤统计见响应 `ccf` 字段。严格筛选从结构化书目来源的 `publication` 重新判定，要求目录缩写或全名精确匹配，并使用随项目发布且带来源 SHA256 的 CCF 目录；旧缓存 verdict、任意文本中的 venue 提及、arXiv 注释及 LLM 抽取结果均不能单独作为放行依据。响应的 `ccf.rejected` 会列出未通过项及原因。

`POST /api/v1/download` 增加 `ccf_only`（bool，默认 false）：
开启后，**提交时判定 + 每篇下载前复核**两次，只有通过上述严格证据规则的 `CCF-A` 才进入下载队列；
其余候选被拒绝，拒绝原因写入任务参数（`ccf_rejected`）与任务结果。

下载成功的论文会在 `paper_ccf_evidence` 表留下判定证据（判定、目录版本、源文件哈希、命中条目）。普通展示判定仍可用别名和模糊匹配辅助发现；它与严格下载资格是不同结论。论文详情 CCF 数据包含命中条目、缩写、全名、类别、类型、出版方、匹配方式和目录来源指纹，便于核查。

### 8.3 本地文件夹导入

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/import/scan` | 只读扫描：`{"folder":"D://Research//Papers","recursive":true}`，返回发现/有效/重复/损坏/需 OCR 计数与逐文件明细 |
| POST | `/api/v1/import/start` | 提交导入任务（异步，任务类型 `import`）：解析 → 元数据 → 登记 → 向量索引 →（可选）摘要/分类 |

导入只**复制副本**到 `data/papers/imported/`，不移动/重命名/删除用户目录中的原文件；
库中已有（按文件 hash）默认跳过。

### 8.4 Agent（自然语言）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/agent/chat` | 自然语言执行一轮：`{"message":"...","session_id":"...","model_config_id":null}`，返回回答 + 工具调用轨迹（工具名/参数/结果摘要） |
| GET | `/api/v1/agent/tools` | 列出 Agent 可用工具与说明 |

会话以 `session_id` 为 thread_id，checkpoint 持久化在 `data/api/agent_checkpoints.sqlite`，
同一会话可多轮续聊。工具全部在本机执行；模型默认本地 `qwen3:4b`，
请求级 `model_config_id` 只影响本次调用，不改变全局默认。
