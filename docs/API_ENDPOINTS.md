# PaperFlow API 接口清单与 Dify 接入说明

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

- 状态机：`pending → running → completed | failed | cancelled`
- 持久化：独立 SQLite `data/api/api_tasks.sqlite`（**未改动** `paper_registry_v2.sqlite` 结构）
- 执行：进程内 `ThreadPoolExecutor`，默认 2 个 worker（LLM 单实例串行推理）
- 进度：工作流节点 `emit` 文本实时写入任务行（保留最近 200 行），`current_stage` 由事件前缀映射
- 取消：pending 直接取消；download 任务在"论文之间"协作式取消；其余运行中任务返回 409
- 中断恢复：pipeline 任务的 LangGraph `thread_id = task_id`，启用 `SqliteSaver` checkpoint。
  服务重启后遗留任务标为 failed（`resumable=true`），`POST /tasks/{id}/resume`
  以同一 thread_id 继续 invoke，从上一个 checkpoint 接着跑
- 重启保护：启动时自动把遗留 pending/running 标记为 failed（不误报为运行中）

---

## 五、Dify 接入说明（Phase 2 范围：仅后端，界面后续再做）

### 5.1 前置

1. 启动 PaperFlow API（见 §一）与 Ollama；
2. 建议设置 `PAPERFLOW_API_KEY`，Dify 工具/HTTP 节点统一带 `X-API-Key` 头；
3. Dify 与 API 同机部署时，工具地址用 `http://127.0.0.1:8600`；
   Dify 跑在 Docker 里时用 `http://host.docker.internal:8600`。

### 5.2 工具接入（自定义工具 → OpenAPI 导入）

把下面片段保存为 `paperflow_openapi.yaml`，在 Dify「工具 → 自定义 → 导入 OpenAPI」中使用：

```yaml
openapi: 3.0.3
info: { title: PaperFlow API, version: 0.1.0 }
servers: [{ url: "http://127.0.0.1:8600" }]
paths:
  /api/v1/search:
    post:
      operationId: paperflow_search
      requestBody:
        content:
          application/json:
            schema:
              type: object
              required: [query]
              properties:
                query: { type: string }
                limit: { type: integer, default: 8 }
                year_start: { type: integer }
                sources: { type: array, items: { type: string } }
      responses: { "200": { description: OK } }
  /api/v1/pipeline:
    post:
      operationId: paperflow_pipeline
      requestBody:
        content:
          application/json:
            schema:
              type: object
              required: [query]
              properties:
                query: { type: string }
                limit: { type: integer, default: 3 }
                auto_download: { type: boolean, default: true }
                auto_analyze: { type: boolean, default: true }
                auto_classify: { type: boolean, default: true }
      responses: { "202": { description: "返回 task_id" } }
  /api/v1/tasks/{task_id}:
    get:
      operationId: paperflow_task_status
      parameters: [{ in: path, name: task_id, required: true, schema: { type: string } }]
      responses: { "200": { description: OK } }
  /api/v1/qa:
    post:
      operationId: paperflow_qa
      requestBody:
        content:
          application/json:
            schema:
              type: object
              required: [question]
              properties:
                question: { type: string }
                paper_id: { type: string }
                top_k: { type: integer, default: 6 }
      responses: { "200": { description: OK } }
```

认证：Dify 工具配置里填 API Key（Header `X-API-Key`），服务端设置了
`PAPERFLOW_API_KEY` 时必填。

### 5.3 Chatflow 编排建议（不在本期实现，仅说明对接面）

```
开始 → 意图判断（Dify LLM 节点，仅分类：问答/检索/入库/管理）
├─ 检索   → 工具 paperflow_search（同步，直接出候选列表）
├─ 入库   → 工具 paperflow_pipeline（拿到 task_id）
│            → 工具 paperflow_task_status 轮询（每 10s 一次，最多 10 次）
│            → done 后提示"已入库 N 篇，可在文献库查看"
├─ 问答   → 工具 paperflow_qa（answerable=false 时原样转述拒答原因）
└─ 管理   → HTTP 节点 GET /papers、GET /papers/{id}
```

- **超时**：Dify HTTP 节点/工具超时建议 30–60s；`pipeline`/`analyze` 一律走
  task_id 轮询，不要让 HTTP 节点等待完成；
- **引用渲染**：`/qa` 返回的 `citations[].quote + page + title` 直接拼进回答，
  Dify 侧不要改写引文（引文已通过原文比对，`verified=true`）；
- **错误分支**：`success=false` 时按 `error_code` 提示用户
  （如 `MODEL_LOAD_FAILED` → "本地模型未就绪，请检查 Ollama"）。

### 5.4 已知边界（本期如实声明）

- `pipeline` 支持**节点边界协作式取消**：当前阶段结束后停止，已完成阶段保留在
  checkpoint，可 resume；不会伪装成 completed/failed；
- `auto_analyze=true, auto_classify=false` 组合不受现有工作流支持（422）；
- 流水线入库后**已自动建立向量索引**（`ensure_indexed`，非破坏、幂等）；
  若索引失败，论文元数据仍保留，`index_status=failed`，可单独 `reindex`；
- 历史论文若缺向量，用 `POST /api/v1/papers/{id}/reindex` 或
  `python tools/check_index_consistency.py --reindex-missing --apply`。

---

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
