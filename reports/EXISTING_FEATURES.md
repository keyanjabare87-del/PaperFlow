# EXISTING_FEATURES.md — PaperFlow 现有功能清单（只读审计）

> 只读审计产物。所有功能均来自实际源码/文件核对；无法真机验证的项标注清楚。未修改任何代码、数据库或配置。

---

## 一、功能全景

| 功能模块 | 落地位置 | 完成度 | 验证方式 |
|---|---|---|---|
| 论文搜索（多源 + TTL 缓存） | `app/discovery/` + `POST /search` | 已实现 | 源码 + Phase 7 基准 |
| 论文下载（单篇/批量 + 确认） | `app/download/` + `POST /download` | 已实现 | 源码 + 基准 |
| PDF 解析 | `app/analysis/` + `POST /papers/{id}/reparse` | 已实现 | 源码 + 基准 |
| 结构化分析 + 证据核验 | `app/analysis/` + `POST /papers/{id}/analyze` | 已实现 | 源码 + 基准 |
| 自动分类 | `app/classification/` + `POST /papers/{id}/reclassify` | 已实现 | 源码 + 基准 |
| 个人文献库 | `paper_registry_v2.sqlite` + `/papers*` | 已实现 | 只读查库 |
| LangGraph 自动流水线 | `app/workflow/` + `POST /pipeline` | 已实现 | 源码 + 基准 |
| RAG 问答 | `app/rag/` + `app/assist/qa.py` + `POST /qa` | 已实现 | 源码 + 基准 |
| 多论文比较 | `app/assist/comparison.py` + `POST /compare` | 已实现（Phase 8 修复解包 bug） | 源码 |
| 任务中心（生命周期 + SSE + 幂等 + 恢复） | `app/api/task_*.py` + `/tasks*` | 已实现 | 源码 + 只读查库 |
| 用量/成本统计 | `app/llm/usage.py` + `GET /usage/summary` | 已实现 | 源码 |
| 资源采样 | `app/core/resources.py` | 已实现 | 源码 |
| 结构化日志 | `app/api/observability.py` | 已实现 | 源码 |
| Dify 工具包 / Chatflow | `dify/` | 已生成，**未真机导入** | 文件核对 |
| 部署/使用/安全文档 | 根目录 4 份 Phase 8 文档 | 已生成 | 文件核对 |

---

## 二、API 端点清单（18 条路径，源码核对）

### 业务接口
- **论文发现**：`POST /api/v1/search`
- **下载/流水线**：`POST /api/v1/download`、`POST /api/v1/pipeline`
- **文献库**：`GET /api/v1/papers`、`GET /api/v1/papers/{paper_id}`
- **分析/重解析/重分类**：`POST /api/v1/papers/{paper_id}/analyze`、`/reparse`、`/reclassify`
- **比较**：`POST /api/v1/compare`
- **问答**：`POST /api/v1/qa`

### 任务中心
- `GET /api/v1/tasks`、`GET /api/v1/tasks/{task_id}`
- `GET /api/v1/tasks/{task_id}/events`（SSE）
- `POST /api/v1/tasks/{task_id}/cancel`、`POST /api/v1/tasks/{task_id}/resume`

### 系统
- `GET /api/v1/health`、`GET /api/v1/usage/summary`、`GET /api/v1/llm/preflight`

统一响应信封：成功 `{"success": true, "data": ..., "message": ...}`；失败 `{"success": false, "error_code": ..., "message": ..., "details": ...}`。

---

## 三、异步任务系统（已实现能力）

来自 `app/api/task_store.py`、`task_manager.py`、`observability.py` 与 `api_tasks.sqlite` 只读核对：

- 状态机：`pending / running / completed / failed / cancelled`。
- 生命周期字段：`task_id / task_type / status / current_stage / progress / created_at / started_at / completed_at / duration / result_summary / error_message`。
- 阶段由真实执行节点更新（`_STAGE_MARKERS`：理解需求 → 检索 → 去重 → 过滤 → …），不产生虚假百分比。
- `api_idempotency` 表支持 `idempotency_key` 幂等提交；`find_recent_duplicate()` 支持双击合并。
- `current_task_id`（ContextVar）贯穿 HTTP → TaskManager → Service → LLM usage。
- `created/started/finished` 均写结构化事件；SSE 首事件即时推送（实测 <100ms）。

---

## 四、LLM / 成本能力（现状）

- `app/llm/client.py` `OllamaClient`：`generate` / `generate_detail`、JSON 约束、repeat 重试、`keep_alive`、`requests.Session` 复用、每次推理自动 usage 记账。
- `app/llm/router.py`：三层级 `simple`（Python 规则，0 调用）/ `medium`（qwen3:4b）/ `complex`（qwen3:4b）；env 可覆盖模型名；非 ollama provider 抛 `NotImplementedError`。
- `app/llm/usage.py`：`UsageTracker` 单例，记录 `ts/task_id/caller/model/input_tokens/output_tokens/duration_s/cache_hit/estimated_cost/resources`，落盘 `data/api/usage.jsonl`；本地模型 `estimated_cost` 恒为 `null`（不伪造成本）。
- `app/core/resources.py`：psutil + nvidia-smi 采样（GPU 2s 缓存）。
- 缓存签名（`app/core/cache_keys.py` `content_signature`）：分析签名含 `parsed_sha256 / prompt_version / model / context_chars`；分类签名含分析 JSON / taxonomy / model。签名不匹配即重算。
- Embedding：`app/rag/vector_store.py` 硬编码 `nomic-embed-text`，含查询/文档嵌入缓存与批内去重；集合 `paperflow_papers` 元数据实测 `metadata=None`（缺口）。

---

## 五、Dify 交互层现状（文件核对，未真机导入）

### OpenAPI 工具（15 个）
`paperflow_search`、`paperflow_download`、`paperflow_pipeline`、`paperflow_task_status`、`paperflow_task_list`、`paperflow_task_cancel`、`paperflow_task_resume`、`paperflow_list_papers`、`paperflow_paper_detail`、`paperflow_analyze_paper`、`paperflow_reparse_paper`、`paperflow_reclassify_paper`、`paperflow_compare`、`paperflow_qa`、`paperflow_health`。

### Chatflow（`dify/dsl/paperflow_chatflow.yml`）
- 模式 `advanced-chat`；34 节点 / 33 边；节点类型：answer 7、code 14、http-request 7、llm 4、question-classifier 1、start 1。
- 7 类意图（含论文发现、自动处理、任务中心、文献库、问答、论文比较等分支）。
- 任务中心 code 节点支持 completed `compare` 任务展开 Markdown。
- **参数提取缺口**：搜索 code 节点仅提取 `query / year_start / year_end / limit`，未覆盖 `authors / venue / sources`；文献库筛选仅 `keyword / category / year`，未覆盖作者；`QaRequest` 无 `model_config_id`（见 `app/api/schemas.py`）。

---

## 六、已交付文档（根目录 + docs）

- Phase 7：`PERFORMANCE_BENCHMARK.md`、`OPTIMIZATION_RESULTS.md`、`RESOURCE_USAGE_REPORT.md`、`API_LATENCY_REPORT.md`、`FINAL_SYSTEM_REPORT.md`
- Phase 8：`DEPLOYMENT_GUIDE.md`、`DIFY_CONNECTION_GUIDE.md`、`USER_GUIDE.md`、`SECURITY_CHECKLIST.md`
- 设计/审计：`docs/API_ENDPOINTS.md`、`docs/OBSERVABILITY.md`、`docs/DIFY_APP_DESIGN.md`、`docs/MODEL_INTEGRATION_PLAN.md`（待确认，未动代码）
- 本次新增：`reports/` 下 6 份只读审计报告。

---

## 七、结论

现有功能覆盖"搜索-下载-分析-分类-入库-问答-比较-任务追踪-成本统计"完整链路，绝大部分可直接复用。增量开发无需重写业务逻辑，只需在**模型接入层**（Provider/Router/凭证）与**Dify 前端分支**做加法；唯一需要显式补强的数据一致性缺口是 Embedding 集合元数据。
