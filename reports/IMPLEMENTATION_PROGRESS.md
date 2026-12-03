# IMPLEMENTATION_PROGRESS.md — 增量实施进度

> 按阶段记录**实际完成**、**测试结果**与**遗留问题**。
> 未验证/未测量项明确标注，不用"应该可用"代替证据。
> 最后更新：2026-12-03 19:15（GMT+8）

---

## 阶段 0：基线保护与现状确认 ✅

**产出**：`reports/IMPLEMENTATION_BASELINE.md`、`backups/source-baseline-20261203.zip`

| 项 | 结果 |
|---|---|
| Git | **不存在**（无回滚能力）；已建源码快照（187 文件 / 0.68MB，排除 `data/`） |
| 测试基线 | `400 passed in 35.44s` |
| 依赖 | `win32crypt` / `cryptography 50.0.2` / `httpx 0.28.1` / `PyYAML 6.0.4` 可用 |
| Chroma | 175 条向量、`metadata=None`、chunk 无 `paper_id`（确认） |
| 审计一致性 | 8 项核对全部一致，无功能差异 |
| 数据保护 | `data/` 全程只读；未执行 `git init`、未装 Docker、未迁移数据库 |

---

## 阶段 1：统一多模型接入架构 ✅

### 新增（13 个文件）

`app/llm/base.py`、`app/llm/model_router.py`、`app/llm/legacy.py`、
`app/llm/providers/{__init__,_http,ollama_provider,openai_compatible,anthropic_provider,gemini_provider}.py`、
`app/models/{__init__,crypto,store,service}.py`

### 修改

`app/llm/{client,router,usage}.py`、`app/analysis/paper_analyzer.py`、
`app/classification/classifier.py`、`app/assist/{qa,comparison,deep_reading,research}.py`、
`app/workflow/nodes.py`、`app/api/services/api_service.py`、`app/api/{main,errors,schemas,dependencies}.py`、
`app/analysis/analysis_service.py`、`app/classification/classification_service.py`、
`requirements.txt`、`.env.example`

### 关键能力

- 10 家供应商统一抽象（Ollama / OpenAI / DeepSeek / Qwen / 智谱 / Moonshot / 豆包 / 自定义兼容 / Anthropic / Gemini）；
- `generate/chat/stream/structured_output/health_check/get_capabilities` 统一接口；
- 超时、重试（仅 429/5xx/超时/网络）、取消检查、错误归一化；
- 任务级路由：显式 > 绑定 > 默认 > 本地回退；实例缓存与配置快照；
- DPAPI 优先、Fernet 兜底；Key 掩码、明文不入库/不回显/不进日志；
- 缓存签名加入 `provider + config_id`。

### 测试

`tests/test_models.py` 41 项、`tests/test_models_api.py` 11 项；
全量 **466 passed**（见阶段 8）。

### 遗留

- 未用真实云端 Key 端到端生成；协议层用 MockTransport。
- 流式调用 token 用量未采集（上游通常不返回），记 `null`。

---

## 阶段 2：旧链路迁移 ✅

**结论**：三条旧链路（`app/graph/agent_nodes.py`、`app/memory/manager.py`、
`app/rag/qa_chain.py`）均不在 API/新 workflow 调用链上；它们依赖 LangChain
`.invoke()` / `.bind_tools()` 契约，**不做机械替换**。

**处置**：

- 新增 `app/llm/legacy.py::build_legacy_chat_model`，把硬编码 `qwen3:4b`
  收敛到本地路由配置（`PAPERFLOW_MODEL_MEDIUM` 可覆盖）；
- 三个文件改为调用该工厂；不再直接 `ChatOllama(...)`；
- 工厂只支持 Ollama，**不会**把旧链路流量发到云端；
- `tests/test_legacy_compat.py` 5 项：默认模型、env 覆盖、JSON 模式、
  静态守卫（禁止直接构造 ChatOllama）、模块导入。

---

## 阶段 3：FastAPI 模型管理接口 ✅

- `app/api/routers/models.py`：17 个端点（列表/创建/详情/更新/删除/测试/启停/
  默认/绑定/生效/能力/供应商/用量/embedding）；
- `app/api/schemas_models.py`：`SecretStr`、部分更新语义、字段校验；
- `ErrorCode` 新增 8 个模型/索引错误码；`map_llm_error` 统一映射；
- **校验错误脱敏**：`api_key` 输入替换为 `***`（防 Pydantic 回显）；
- `QaRequest` / `CompareRequest` 支持 `model_config_id`（请求级选择）。

**测试**：`tests/test_models_api.py` 11 项（信封、静态路由顺序、掩码、
422/404、SSRF、默认切换与删除保护、绑定、用量、embedding 状态）。

---

## 阶段 4：Dify 资产与交互层 ✅（资产完成，真机未部署）

### 4.1 部署条件

- Docker Desktop 仍未安装（`docker` 命令不可用）；Dify 未运行；
- 未自动安装 Docker / 未执行管理员脚本（符合约束）。

### 4.2 资产变更

| 文件 | 变更 |
|---|---|
| `dify/paperflow_openapi.yaml` | 15 → **32 个工具**（+模型管理 13、Dashboard 1、reindex 1、embedding 1） |
| `dify/dsl/paperflow_chatflow.yml` | 34 → **40 节点**；33 → 39 边；7 → **9 类意图** |
| `dify/README.md` | 工具/节点数量、取消语义、B-03 修复、管理台说明 |

新增分支：

- **首页概览**：`GET /dashboard` → 渲染论文/索引/任务/模型/用量；
- **模型设置**：`GET /models/effective` → 只读展示默认模型/任务绑定/凭证后端，
  并引导到 `/admin`（**不在对话里收集 API Key**）。

修复：

- 所有 HTTP 节点补 `X-API-Key` 头（此前为空，开启鉴权会 401）；
- 检索参数补 `authors / venue / sources`；
- 文献库筛选补 `author`；
- QA 识别用户输入中的 `cfg-xxx` 作为本次模型配置。

### 4.3 本地管理台

`app/api/static/index.html`（挂载 `/admin`）：概览 / 模型设置 / 任务中心 / 文献库；
密码框提交 Key、二次确认删除、真实 API 数据、无前端假状态。

### 4.4 离线校验

`tools/validate_dify_assets.py`：29 条路径 / 32 工具 / 40 节点 / 39 边 / 9 意图 /
16 个代码节点全部 compile / 9 个 HTTP 节点均带鉴权头 / 无 `sk-*` 明文。

**未验证**：Dify 真机导入、变量渲染、节点 schema（需 Docker）。

---

## 阶段 5：性能优化 ✅

| 优化 | 证据 |
|---|---|
| `paper_detail` 分块计数改 Chroma `where` | 同轮 A/B：112.70ms → **3.84ms**（29.4×） |
| Chroma 客户端进程级复用 | 热构造 9–10ms → **0ms** |
| Dashboard 3s 聚合缓存 | 首次 163ms → 缓存 P50 **7.2ms** |
| 本地生成并发闸门 | 默认 1；单测断言并发峰值 1，排队超时明确报错 |
| 入库自动索引幂等 | 第二次 0 嵌入；失败不丢元数据 |

完整数据：`reports/PERFORMANCE_BENCHMARK.md`。

**未测**：LLM 62.3s / pipeline 85s / 显存峰值 / 并发吞吐（本轮未重跑）。

---

## 阶段 6：论文入库与向量索引一致性 ✅

### 6.1 自动索引

- `LibraryService.ensure_indexed`：非破坏、幂等；已有分块跳过；失败只改
  `index_status`，不丢论文元数据；
- workflow `save_to_library` 入库后调用；`index_failures` 单独统计，不计入
  pipeline 失败；`PAPERFLOW_AUTO_INDEX=0` 可关闭；
- 隔离副本实测：23 页 → 185 块，6.07s；第二次 `skipped`。

### 6.2 Embedding 守卫

- `app/rag/embedding_guard.py`：补齐 `{embedding_model, embedding_dim, schema}`；
  写入前校验模型/维度，不一致抛 `EmbeddingMismatch`；**不清库**；
- 集合元数据已补齐：`nomic-embed-text / 768`；备份
  `backups/chroma-before-phase6/`；
- embedding 模型名 env 化（`PAPERFLOW_EMBED_MODEL`），消除 4 处硬编码；
- `PaperIngestionService` 改为复用 `app.rag.vector_store.embeddings`。

### 6.3 一致性诊断

`tools/check_index_consistency.py`（默认只读；`--fix-metadata`；`--reindex-missing --apply`）。

**实测发现（未修改）**：

- 175 向量，96 可归属，**79 条孤儿**（UNIALIGN PDF 不在 Registry）；
- Attention 论文 **43 组重复分块**（同页同序号出现 2 次）；
- 2 篇 `pending` 论文无向量（自动索引上线后会在下次入库/补建时修复）。

修复建议：对单篇 `POST /papers/{id}/reindex`；孤儿向量需先确认来源，不自动删。

### 6.4 新接口

`POST /api/v1/papers/{paper_id}/reindex`（任务类型 `reindex`）、
`GET /api/v1/models/embedding`、`POST /models/embedding/ensure-metadata`。

---

## 阶段 7：任务可靠性 ✅

- **节点边界协作式取消**：`WorkflowCancelled` → API 层 `TaskCancelled` →
  任务状态 `cancelled`；不伪装成 completed/failed；已完成阶段保留 checkpoint；
- cancel 语义：pending 立即；download 论文间；pipeline 阶段边界；其余 409 说明原因；
- 幂等键**锁内二次检查**，修复并发提交可能创建两个任务的竞态；
- 队列计数改用 `GROUP BY` 聚合，不再受 `list(limit=50)` 截断影响；
- 任务结束清理 `_futures/_cancel_events`（原有 finally 已实现，复核确认）；
- SSE 只读推送，断开不会取消任务（代码路径确认）。

**测试**：`tests/test_observability.py` 新增 4 项（取消状态、异常不伪装、
成功不误标、幂等）；`tests/test_workflow.py` 新增节点边界取消。

---

## 阶段 8：统一测试与验证 ✅

```
D:/anaconda3/envs/local-agent/python.exe -m pytest tests -q
466 passed, 1 warning in 41.91s
```

- 基线 400 → 466（新增 66 项）；
- 唯一 warning 为 `fitz` 弃用提示，非功能问题；
- 新增测试文件：`test_models.py`(41)、`test_models_api.py`(11)、
  `test_legacy_compat.py`(5)；其余为既有文件增补。

覆盖矩阵（摘要）：

| 层 | 覆盖 |
|---|---|
| 模型 | 加密/掩码/明文不落库、CRUD 保护、路由优先级、四家协议、SSE、错误归一化、并发闸门 |
| 业务 | 文献库、自动索引、重解析/重分类、工作流节点、取消 |
| API | 信封、鉴权依赖、参数校验、错误码、静态路由顺序、密钥脱敏 |
| 性能 | paper_detail 新旧路径 A/B、Dashboard、向量库构造 |

---

## 阶段 9：文档与交付 ✅

新增/更新：

- `README.md`（新建）
- `docs/ARCHITECTURE.md`（新建）
- `docs/MODEL_CONFIGURATION.md`（新建）
- `docs/DIFY_SETUP.md`（新建）
- `docs/SECURITY.md`（新建）
- `docs/DATA_MIGRATION.md`（新建）
- `docs/PERFORMANCE.md`（新建）
- `docs/API_ENDPOINTS.md`（增量：§六 + 边界更新）
- `docs/MODEL_INTEGRATION_PLAN.md`（保留为历史设计，未删）
- `reports/IMPLEMENTATION_BASELINE.md`、`reports/PERFORMANCE_BENCHMARK.md`、
  `reports/IMPLEMENTATION_PROGRESS.md`、`reports/FINAL_IMPLEMENTATION_REPORT.md`

---

## 全局遗留问题

| # | 问题 | 影响 | 下一步 |
|---|---|---|---|
| 1 | Dify/Docker 未安装 | 无法真机导入/联调 | 用户确认后安装 Docker，再做 DSL 导入验证 |
| 2 | 云端模型无真实 Key 验证 | 协议正确性≠厂商实际行为 | 用用户 Key 逐个 provider 跑 1-token + JSON 测试 |
| 3 | 79 条孤儿向量 + 43 组重复分块 | 检索可能重复/噪声 | 确认来源后逐篇 reindex；孤儿需人工确认删除 |
| 4 | 2 篇 pending 论文无向量 | 问答拒答 | `--reindex-missing --apply` 或重新入库 |
| 5 | LLM/显存/吞吐未重测 | 无法宣称性能提升 | 按同一硬件单独基准 |
| 6 | 无 Git 仓库 | 无版本回滚 | 建议 `git init` + `.gitignore`（待用户确认） |
| 7 | 解释器版本/依赖未锁死 | 复现性风险 | `pip freeze > requirements.lock.txt` |
