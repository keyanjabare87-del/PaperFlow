# PaperFlow

本地优先的学术论文自动化流水线与科研辅助系统：**发现 → 元数据归一 → 去重筛选 → 开放 PDF 下载 → 解析 → 结构化分析 → 分类打标 → 入库 → 向量索引 → RAG 问答 / 多论文比较**。

默认全部推理在本地完成（Ollama + `qwen3:4b`），云端模型只有在你**显式设为默认或绑定任务**后才会被调用。

---

## 1. 快速开始

### 1.1 环境

```bash
# Python 3.11（项目验证环境）
D:/anaconda3/envs/local-agent/python.exe --version

# 依赖
D:/anaconda3/envs/local-agent/python.exe -m pip install -r requirements.txt

# 本地模型
ollama pull qwen3:4b
ollama pull nomic-embed-text
```

可选：复制 `.env.example` 为 `.env`，填入数据源邮箱/Key、API 鉴权 Key 等。
**不要把真实密钥提交到仓库。**

### 1.2 启动 API

```bash
D:/anaconda3/envs/local-agent/python.exe -m uvicorn app.api.main:app --host 127.0.0.1 --port 8600
```

- API 文档：<http://127.0.0.1:8600/docs>
- 健康检查：<http://127.0.0.1:8600/api/v1/health>
- 本地管理台：<http://127.0.0.1:8600/admin>（概览 / 模型设置 / 任务中心 / 文献库）

### 1.3 冒烟

```bash
curl http://127.0.0.1:8600/api/v1/health
curl http://127.0.0.1:8600/api/v1/llm/preflight     # 真实 1-token 推理，验证模型已加载
curl http://127.0.0.1:8600/api/v1/models/effective  # 当前生效模型（不含密钥）
```

---

## 2. 目录结构

```
app/
├── api/            FastAPI 入口、路由、任务中心、SSE、统一错误/日志
├── llm/            统一模型层：base / providers / 任务级路由 / 用量账本 / 旧链路兼容
├── models/         模型配置：独立 SQLite、DPAPI/Fernet 凭证加密、CRUD 门面
├── discovery/      多源检索、去重、缓存
├── download/       下载状态机与文件校验
├── analysis/       PDF 解析、结构化抽取、证据核验
├── classification/ 受控分类体系与标签
├── library/        文献库、向量索引、一致性体检
├── rag/            RAG 检索、证据问答、embedding 守卫
├── assist/         问答 / 深度阅读 / 多论文比较 / 科研辅助
├── workflow/       LangGraph 8 节点流水线（可断点恢复、节点边界取消）
└── graph/          旧 LangGraph 工具调用 demo（离线，不在 API 链路）
data/               论文、解析、SQLite、Chroma、日志（**用户数据，勿随意清理**）
dify/               OpenAPI 工具包 + Chatflow DSL
docs/               架构、API、模型配置、Dify、安全、迁移、性能
reports/            审计、基线、进度与最终报告
tests/              单元/集成测试（默认不联网、不写生产数据）
tools/              校验、诊断、基准脚本
```

---

## 3. 核心行为约定

| 约定 | 实现 |
|---|---|
| 默认本地模型 | 首次启动自动创建 `cfg-local-qwen3`（ollama / qwen3:4b） |
| 不自动上云 | 云端配置存在但未设默认/未绑定 → 不调用 |
| 任务级模型 | 请求显式 `config_id` > 任务绑定 > 全局默认 > 本地回退 |
| 凭证安全 | Windows DPAPI（优先）/ Fernet；只返回掩码；不写日志/提示词 |
| 缓存正确性 | 分析/分类签名含 provider + config_id + model + prompt 版本；不匹配重算 |
| Embedding 独立 | 换 Chat 模型不影响向量库；模型/维度不一致时**拒绝写入**并提示重建 |
| 入库即索引 | pipeline 入库后自动建索引；失败只标记 `index_status=failed`，不丢元数据 |
| 任务取消 | pending 立即取消；download / pipeline 在安全边界协作式停止；可 resume |

---

## 4. 模型配置

- 文档：[`docs/MODEL_CONFIGURATION.md`](docs/MODEL_CONFIGURATION.md)
- 支持：Ollama、OpenAI、DeepSeek、阿里云百炼/Qwen、智谱、Moonshot、火山方舟/豆包、
  Anthropic、Gemini、任意 OpenAI 兼容端点。
- 管理方式：`/admin` 页面或 `/api/v1/models/*`。
- **能力差异如实声明**（例如 Anthropic 无 `response_format`，JSON 仅靠提示词约束）。

---

## 5. API 概览

完整清单与字段说明：[`docs/API_ENDPOINTS.md`](docs/API_ENDPOINTS.md)。

| 类别 | 端点 |
|---|---|
| 检索/下载/流水线 | `POST /api/v1/search`、`/download`、`/pipeline` |
| 文献库 | `GET /api/v1/papers`、`/papers/{id}`；`POST /papers/{id}/reparse|reclassify|reindex` |
| 分析/比较/问答 | `POST /api/v1/papers/{id}/analyze`、`/compare`、`/qa` |
| 任务中心 | `GET /api/v1/tasks`、`/tasks/{id}`、`/tasks/{id}/events`(SSE)、`cancel`、`resume` |
| 模型管理 | `GET/POST /api/v1/models`、`PUT/DELETE /models/{id}`、`test`、`enable/disable`、`default`、`tasks/*`、`effective`、`capabilities`、`usage`、`embedding` |
| 系统 | `GET /api/v1/health`、`/dashboard`、`/usage/summary`、`/llm/preflight` |

统一响应：成功 `{"success": true, "data": ..., "message": ""}`；
失败 `{"success": false, "error_code": ..., "message": ..., "details": ...}`。

鉴权：配置 `PAPERFLOW_API_KEY` 后，业务接口需请求头 `X-API-Key`（`/health`、`/admin` 页面本身除外）。

---

## 6. Dify 交互层

Dify 只做对话交互，业务全部走 PaperFlow API。

- 部署与导入：[`dify/README.md`](dify/README.md)
- 连接方式：Dify 容器内必须用 `http://host.docker.internal:8600`，**不能用容器内 localhost**
- 资产：`dify/paperflow_openapi.yaml`（32 个工具）、`dify/dsl/paperflow_chatflow.yml`（40 节点 / 9 类意图）
- 离线校验：`python tools/validate_dify_assets.py`
- 当前状态：**本机未安装 Docker/Dify，未做真机导入验证**（详见 `reports/FINAL_IMPLEMENTATION_REPORT.md`）

模型设置页放在本地 `/admin`：Dify 的会话变量不适合承载 API Key，对话中只展示状态，不收集凭证。

---

## 7. 测试

```bash
D:/anaconda3/envs/local-agent/python.exe -m pytest tests -q
```

- 测试默认不访问外网、不调用真实云端模型；HTTP 协议层用 `httpx.MockTransport`。
- 模型库测试使用临时 SQLite（`PAPERFLOW_MODEL_DB`）。
- 索引相关测试使用注入的向量库替身；真实 Chroma 只做只读诊断。

诊断与基准工具：

```bash
python tools/check_index_consistency.py          # 索引一致性（只读）
python tools/check_index_consistency.py --fix-metadata
python tools/bench_paper_detail.py --iterations 15
python tools/validate_dify_assets.py
```

---

## 8. 数据与安全

- 用户数据：`data/papers/`、`data/parsed/`、`data/database/*.sqlite`、`data/chroma/`、`data/api/usage.jsonl`。
  **任何清理/迁移都需要先备份并显式确认**。
- 模型配置：`data/api/model_configs.sqlite`（独立库，可单独备份）。
- 凭证：DPAPI（Windows 用户级）或 Fernet（`PAPERFLOW_MASTER_KEY` / `data/api/.secret.key`）。
  换机器/换用户后旧密文无法解密，需要重填 Key。
- 详见 [`docs/SECURITY.md`](docs/SECURITY.md)。

---

## 9. 已知限制

1. 6GB 显存下本地生成默认串行（`PAPERFLOW_LOCAL_LLM_CONCURRENCY=1`）；并发任务会排队。
2. Dify 未真机部署；Chatflow 只做离线结构校验。
3. 云端模型未用真实 Key 做端到端生成验证（协议层已用 MockTransport 测试）。
4. 历史向量中存在 79 条孤儿分块与 43 组重复分块（见 `reports/PERFORMANCE_BENCHMARK.md` 同目录诊断），
   工具只报告不自动删除；清理需逐篇 `reindex` 或人工确认。

---

## 10. 文档索引

| 文档 | 内容 |
|---|---|
| `docs/ARCHITECTURE.md` | 分层、数据流、关键设计取舍 |
| `docs/MODEL_CONFIGURATION.md` | 多供应商、凭证、任务绑定、错误码 |
| `docs/API_ENDPOINTS.md` | 全部端点与字段 |
| `docs/DIFY_SETUP.md` | Dify 部署/网络/导入/验证 |
| `docs/PERFORMANCE.md` | 性能现状与基准方法 |
| `docs/SECURITY.md` | 威胁模型与密钥管理 |
| `docs/DATA_MIGRATION.md` | 模型库/向量元数据的迁移与回滚 |
| `reports/IMPLEMENTATION_PROGRESS.md` | 分阶段实施记录 |
| `reports/FINAL_IMPLEMENTATION_REPORT.md` | 最终交付报告 |
