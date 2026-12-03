# API_DESIGN.md — PaperFlow API 设计（为 Dify 前端准备）

- 状态：设计稿（Phase 1，未实现）
- 原则：**核心业务逻辑全部留在 PaperFlow**；Dify 只做 UI、会话编排与轻量路由；
  API 层只做"参数校验 → 调用现有 Service → 序列化"，不复制业务规则。
- 硬约束映射：不改数据库结构 → 任务状态不进 SQLite，落 `data/api/jobs/*.json`；
  不迁移逻辑到 Dify → Dify 侧只有工具调用/HTTP 节点，没有业务代码。

---

## 1. 技术选型（结论先行）

| 决策 | 选择 | 依据 |
|---|---|---|
| 框架 | FastAPI + uvicorn，**单进程常驻** | 冷启动 import 4–5.5s [实测]，子进程模式每请求都付；常驻一次付清 |
| 并发模型 | 同步 service + `ThreadPoolExecutor`（作业执行）+ FastAPI 线程池（快接口） | 现有代码全同步 [静态]；不引入 asyncio 重写 |
| 长任务 | Job 模型（202 + job_id + 轮询/SSE） | 分析 52–102s、比较 43s 必超时 Dify HTTP 节点 |
| 进度推送 | SSE `/jobs/{id}/events`，映射现有 `on_event` 回调 | 工作流节点已逐阶段 `emit(...)`（`nodes.py:122-128`），零改造接出 |
| 进程内单例 | 按 `persist_dir/db_path` 缓存 Chroma/registry/service | [实测] 每次重建 Chroma 129ms；LangChain 对象非线程安全写共享要串行 |
| 鉴权 | `X-API-Key` 固定密钥（配置文件/环境变量） | Dify 工具/HTTP 节点可带 header；单用户场景足够 |

明确不做：不引入 Celery/Redis（单机单用户，job 用 JSON 文件即可）；不改 SQLite 结构；不做多租户。

---

## 2. 进程与生命周期

```
uvicorn app.api.main:app  (单进程)
├── AppState
│   ├── bundles: dict[key -> ServiceBundle]      # key = 规范化后的路径指纹
│   ├── retrievers / qa_services 按需缓存
│   └── job_registry: InProcessJobRegistry（内存）+ data/api/jobs/*.json（持久快照）
├── /sync 端点   → 直接调 service（< 30s）
└── /jobs  端点  → ThreadPoolExecutor(max_workers=2) 跑 LangGraph/长任务
```

- **作业并发上限 2**：LLM 是单实例串行推理，更多并发只会排队并加大 Ollama 队列延迟；
  SQLite 单写者（无 WAL）也决定写任务必须串行。
- 关闭时 dispose：Chroma 客户端与 SQLite 连接随进程退出释放；job 快照保证重启后可查询状态
  （不可恢复执行——LangGraph 断点本身已有 checkpoint db，恢复走既有 `--resume` 语义）。

---

## 3. 端点清单

### 3.1 只读/快接口（同步，预算 < 30s）

| 方法 | 路径 | 调用的现有实现 | 实测耗时 | 说明 |
|---|---|---|---|---|
| GET | `/healthz` | `OllamaClient.is_available()` + 库文件存在性 | <0.1s | Ollama 在线、DB/Chroma 路径可写 |
| GET | `/papers` | `PaperRegistry.list_papers` + `ClassificationStore.list_records` | ~5ms/2.9ms | 分页；支持 `keyword/category/year/status/needs_review` |
| GET | `/papers/{id}` | `LibraryService.detail`（含分析/分类/标签） | <50ms | 单篇详情 |
| GET | `/papers/{id}/analysis` | `AnalysisStore.load_parsed/load_analysis` | <50ms | 结构化字段 + 证据核验标记 |
| GET | `/papers/{id}/file` | 静态文件（PDF），支持 Range | — | Dify 侧预览/下载原文 |
| POST | `/search` | `SearchService.search(save=False)` | 2.4–17.3s [实测] | 同步返回候选列表；`sources/limit/year_from` 透传 |
| POST | `/jobs` | （见 3.2） | <0.2s | 提交长任务 |

### 3.2 长任务（异步 Job）

| 方法 | 路径 | 任务体 | 典型耗时 |
|---|---|---|---|
| POST | `/jobs` | `{"kind": "pipeline"\|"download"\|"analyze"\|"classify"\|"read"\|"compare"\|"reindex"\|"reparse", ...params}` | 见下 |
| GET | `/jobs/{id}` | 状态快照（queued/running/stage/done/failed + result 摘要） | <10ms |
| GET | `/jobs/{id}/events` | SSE：逐行推送 `on_event` 文本 + 阶段状态 | 持续 |
| POST | `/jobs/{id}/cancel` | 对 `pipeline` 任务触发 LangGraph `interrupt`（复用 checkpoint） | <1s |
| GET | `/jobs?status=running` | 列表 | <10ms |

任务耗时基准 [历史/实测]：pipeline 单篇 77.5–82s；download ≤10s；analyze 52–102s/篇；
classify 19s/篇；read ≈45s；compare ≈43s；reindex 2–3s。

**Job 存储（不改 DB 结构）**：

```
data/api/jobs/{job_id}.json
{ "job_id", "kind", "params", "status", "stage", "created_at",
  "updated_at", "progress": ["...emit 行..."], "result": {...}, "error": null }
```

- 内存里是权威，JSON 是崩溃后的只读快照；
- 不复用 LangGraph checkpoint db（那是恢复语义，不是任务清单）；
- 保留最近 N=200 条，滚动清理。

### 3.3 交互功能（复用 assist 模块）

| 方法 | 路径 | 实现 | 说明 |
|---|---|---|---|
| POST | `/qa` | `QAService.ask`，**SSE 流式**：先推 evidence 列表，再逐条推 statements | 返回结构化事实/推断/拒答，供 Dify 渲染 |
| POST | `/papers/{id}/read` | `DeepReader.read`（job，`sections` 参数透传） | 45s 级 |
| POST | `/compare` | `Comparer.collect/analyze` + `ResearchAssistant.gaps`（job） | 43s 级；`paper_ids` 校验 ≥2 |
| POST | `/papers/{id}/reclassify` | `ClassificationService.classify(force=True)` | 19s，可同步可 job |
| POST | `/papers/{id}/reparse` | `AnalysisService.reparse` | job |
| POST | `/papers/{id}/reindex` | `LibraryService.reindex` | 2–3s，同步 |
| DELETE | `/papers/{id}` | **必须走 `LibraryService.delete`**（多键删向量+单事务清 5 表） | 见 B-11；API 层禁用弱删除 |
| POST | `/papers/{id}/metadata` | `PaperRegistry.update_metadata` | 白名单字段 |

### 3.4 Dify External Knowledge API（检索知识库接入）

Dify 知识库支持"外部知识库 API"。实现兼容端点：

```
POST /retrieval
Header: Authorization: Bearer <api_key>
Body:  {"knowledge_id": "paperflow", "query": "...", "retrieval_resource": {...可选}}
Resp:  {"records": [{"content": "...", "score": 0.63, "title": "...",
                     "metadata": {"paper_id": "P-...", "page": 5, "quote": "..."}}]}
```

- 内部直接调用 `ChromaVectorIndex.search` + `PathIndex` 归属（`assist/retrieval.py` 同逻辑），
  `top_k`/`score_threshold` 由 Dify 侧配置传入；
- 每条 record 的 `content` 用 chunk 原文，`metadata` 带 `paper_id/page`，Dify 引用展示可用；
- 这条通道让 Dify 的"知识库召回 + 引用 UI"直接复用 PaperFlow 向量库，**不在 Dify 侧复制任何文档**。

---

## 4. 统一约定

### 4.1 错误模型

```json
{ "error": { "code": "PAPER_NOT_FOUND", "message": "未找到论文：P-xxx",
             "detail": {}, "retryable": false } }
```

| code | HTTP | 场景 |
|---|---|---|
| INVALID_PARAM | 422 | 参数校验失败（Pydantic） |
| PAPER_NOT_FOUND | 404 | `PaperRegistry.get_paper` 为空 |
| JOB_NOT_FOUND | 404 | job_id 不存在 |
| OLLAMA_UNAVAILABLE | 503 | `is_available()` False 或 `OllamaError` 非重试 |
| SOURCE_UNAVAILABLE | 207/200+warnings | 搜索部分源失败（沿用 `source_errors` 结构） |
| RATE_LIMITED | 429 | 并发 job 超过 2 |

### 4.2 超时与取消

- 快接口超时：`/search` 30s、其余 10s（Uvicorn 层 + 客户端双重）；
- 长任务无 HTTP 超时概念（job 模型），`/qa` SSE 心跳 15s；
- `pipeline` 取消 = LangGraph interrupt（现有 checkpoint 语义）；其他 job 取消 = 协作式标志位，在节点间隙检查。
- Ollama 侧超时沿用现有实现：分析用独立预算（`run_workflow.py:377-382` 的做法在 API 层复用）。

### 4.3 幂等与限流

- 写操作接受 `Idempotency-Key` header；服务端以 `key→job_id/result` 缓存 10 分钟；
- 下载/入库天然幂等（状态机 + 文件 hash），重复提交返回同一结果；
- 全局并发 job = 2；每 IP 每分钟 30 次快接口（单用户场景够用）。

### 4.4 响应形状（面向 Dify 工具返回）

所有列表类响应统一：

```json
{ "items": [...], "total": 12, "page": 0, "page_size": 20 }
```

`/qa` SSE 事件序列（对应 `Answer` 数据结构，`assist/qa.py:63-99`）：

```
event: evidence   data: [{"evidence_id":"E1","page":7,"paper_id":"P-..."}]
event: status     data: {"stage":"generating"}
event: statement  data: {"label":"fact","text":"...","citations":[...]}
event: done       data: {"answerable":true,"reason":""}
```

---

## 5. Dify 侧对接映射（只做编排，不做业务）

### 5.1 推荐形态：Chatflow + 自定义工具 + 外部知识库

```
Dify Chatflow
├── 开始节点（用户输入）
├── 知识库检索节点 → PaperFlow /retrieval（外部知识库 API）
├── 意图判断（Dify LLM 节点或 if/else，轻量分类：问答/搜索/入库/管理）
│   ├── 问答       → HTTP 节点 POST /qa（SSE 由 Dify 自动透传到聊天流）
│   ├── 搜索       → 工具 paperflow_search → POST /search
│   ├── 入库/流水线 → 工具 paperflow_pipeline → POST /jobs + 轮询工具 GET /jobs/{id}
│   └── 管理       → 工具 paperflow_library → GET/POST/DELETE /papers...
└── 回答节点（把结构化事实/引用渲染成 Markdown）
```

- **意图判断放 Dify**：这是"交互编排"，不是业务逻辑——符合"不迁移核心业务"。
  PaperFlow 自己的 `parse_intent` 在 pipeline 任务内部仍会执行（保持独立可用）。
- **不做**：把分析/分类的提示词搬进 Dify LLM 节点——那会分裂两套抽取规则，违反约束。

### 5.2 工具 OpenAPI 片段（Dify 自定义工具导入用）

```yaml
openapi: 3.0.3
info: { title: PaperFlow API, version: 0.1.0 }
servers: [{ url: "http://127.0.0.1:8600" }]
paths:
  /search:
    post:
      operationId: paperflow_search
      parameters:
        - in: header; name: X-API-Key; required: true; schema: { type: string }
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties:
                query: { type: string }
                limit: { type: integer, minimum: 1, maximum: 50, default: 8 }
                year_from: { type: integer }
                sources: { type: array, items: { type: string, enum: [arxiv, openalex, crossref, semantic_scholar] } }
      responses:
        "200": { description: 候选列表 }
  /jobs:
    post:
      operationId: paperflow_pipeline
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties:
                kind: { type: string, enum: [pipeline, read, compare, reindex] }
                query: { type: string }
                paper_ids: { type: array, items: { type: string } }
                limit: { type: integer, default: 3 }
      responses:
        "202": { description: "返回 {job_id, status}" }
  /jobs/{job_id}:
    get:
      operationId: paperflow_job_status
      parameters: [{ in: path, name: job_id, required: true, schema: { type: string } }]
      responses:
        "200": { description: "状态+进度+结果摘要" }
```

- Agent 场景给 Dify 3 个工具即可覆盖 90% 交互：
  `paperflow_search`（同步）、`paperflow_pipeline`（提交 job）、`paperflow_job_status`（轮询）；
  Agent 提示词里写明"提交后每隔 10s 查询一次状态，直到 done/failed"。

### 5.3 超时与轮询参数（Dify 侧配置）

| Dify 配置 | 建议值 | 依据 |
|---|---|---|
| HTTP 节点超时 | 30s | 只允许调快接口/job 提交，绝不直接等 pipeline |
| 工具调用超时 | 60s | `paperflow_job_status` 轮询 |
| Agent 最大迭代 | 10 | 轮询 10×10s ≈ 100s 覆盖 classify/reindex；pipeline 用 SSE 页面或后台等待 |
| 知识库召回 top_k | 6 | 与 `QAService.ask(k=6)` 对齐 |

> pipeline 全程 82s 超出 Agent 轮询预算的方案：Chatflow 里把 `pipeline` 设计成
> "提交后立即回复『已开始，任务号 xxx，完成后在文献库可见』"，
> 用户后续用"任务进度"话题追问，或 Dify 界面里嵌一个轮询页（SSE 直连 `/jobs/{id}/events`）。

---

## 6. 与现有代码的对接点（全部只读复用）

| API 能力 | 复用的现有实现 | 需要新增 |
|---|---|---|
| 服务装配 | `build_services(cfg)`（`workflow/services.py`） | 无 |
| 进度流 | 节点 `emit`/`on_event` 回调 | SSE 包装 |
| 断点/取消 | `SqliteSaver` + `thread_id` + interrupt | job_id ↔ thread_id 映射 |
| 问答 | `QAService.ask` | SSE 分事件输出（拼接 statements） |
| 比较/深读/研究 | `Comparer` / `DeepReader` / `ResearchAssistant` | job 包装 |
| 管理 | `LibraryService`（删改重索引用它，不用 `PaperManagementService`） | 无 |
| 检索归属 | `ChromaVectorIndex` + `PathIndex` | `/retrieval` 兼容层 |
| 入库向量化 | `LibraryService.reindex`（B-03 补全后由 pipeline 自动调用） | job kind=reindex |

新增代码只落在 `app/api/`（main.py、deps.py、jobs.py、routers/*.py、schemas.py），
不改任何既有模块——这同时满足"不重建项目"与"不迁移业务逻辑"。

---

## 7. 安全与运维

- API Key 存 `.env`（`PAPERFLOW_API_KEY`），不进代码 [沿用 discovery/config 的 .env 机制]；
- CORS：默认只允许 Dify 所在 origin；
- 日志：Phase 1 未建 logging 体系 [审计结论]，API 层先用结构化 access log（uvicorn）+
  job JSON 里的 progress 行，等 QUALITY_REPORT P1 的 logging 改造落地后再统一；
- 上传 PDF：`POST /papers/import`（复用 `PaperIngestionService`，multipart），限 200MB、仅 .pdf；
  该端点在 M2 之后提供（涉及大文件与嵌入，先让既有能力可用）。
