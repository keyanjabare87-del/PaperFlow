# PaperFlow

本地优先的学术论文自动化流水线与科研辅助系统：**发现 → 元数据归一 → 去重筛选 → 开放 PDF 下载 → 解析 → 结构化分析 → 分类打标 → 入库 → 向量索引 → RAG 问答 / 多论文比较**。

前端：React + TypeScript + Vite + Ant Design（`frontend/`），开发期通过 Vite Proxy 访问本机 FastAPI。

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

### 1.3 启动前端（开发环境）

```bash
cd frontend
npm install
npm run dev          # http://localhost:5173
```

Vite 将 `/api` 代理到 `http://127.0.0.1:8600`，浏览器端不需要硬编码后端地址。
生产构建：`npm run build`（产物在 `frontend/dist/`，由同源反向代理提供 `/api`）。

### 1.5 论文分区识别（CCF + SCI）

每篇论文在详情抽屉和文献库列表中显示三组徽标：**CCF 等级**、**JCR 分区**、**中科院分区**。
判定由本地目录完成（不调用模型），结果带目录版本、源文件 SHA256、匹配方式与年份依据。

- CCF：官方《推荐国际学术会议和期刊目录》，按发表年份选版本（2019/2022/2026）；
- SCI：项目内入库的 **JCR 2025**（22,643 条）与 **中科院分区表 2025**（21,772 条），
  原始 CSV 位于 `resources/sci/`，元数据见 `resources/sci/sci_catalog_2025.json`；
- **两套体系口径不同**：JCR 按 WoS 类别给 Q1~Q4（多个类别时显示最优并保留完整列表），
  中科院给大类 1~4 区/小类/Top；两者不可混为一个数字；
- 会议论文不适用期刊分区，明确显示 `NOT_LISTED`；年份晚于目录年份显示 `UNKNOWN`
  （不拿旧目录硬套）；缺期刊名/ISSN 时可在「编辑元数据」中补录。

```bash
# 校验入库目录（源文件哈希 + 行数）
D:/anaconda3/envs/local-agent/python.exe tools/build_sci_catalog.py --check

# 用新年度 CSV 更新目录（会复制到 resources/sci 并生成新元数据）
D:/anaconda3/envs/local-agent/python.exe tools/build_sci_catalog.py \
  --jcr data/sci/raw/JCR2026-UTF8.csv \
  --cas data/sci/raw/FQBJCR2026-UTF8.csv --year 2026

# API
curl http://127.0.0.1:8600/api/v1/sci/catalog
curl -X POST http://127.0.0.1:8600/api/v1/sci/check \
  -H 'Content-Type: application/json' \
  -d '{"items":[{"venue":"NATURE","issn":"0028-0836","year":2025}]}'
```

Agent 也可用 `check_sci_quartile` 工具查询；问"某期刊几区"时不会凭模型记忆作答。

**CCF 目录版本**：默认所有年份统一用现行 **CCF-2026**（第七版，即官方 2026 目录，
源文件 SHA256 可核对）判定，结果会注明"非发表当年版本"。如需恢复旧的按年份绑定
（2019/2022/2026），设置 `PAPERFLOW_CCF_CATALOG_POLICY=by-year`。

**Semantic Scholar**：未配置 `S2_API_KEY` 时默认跳过（匿名池实测立即 HTTP 429 且无
`Retry-After`，退避无效）；配置 Key 后自动启用，或显式设
`PAPERFLOW_ALLOW_S2_ANONYMOUS=1` 尝试匿名访问。其余三个源不受影响。

### 1.4 冒烟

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
frontend/           React + TypeScript + Vite 前端（7 个页面，全部接真实 API）
docs/               架构、API、模型配置、前端、安全、迁移、性能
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

### 1.5 桌面一键启动

双击桌面 **「PaperFlow 一键启动.bat」**，自动依次启动 Ollama（11434）、后端 API（8600）、前端（5173），就绪后打开浏览器到论文发现页。已运行的服务会跳过，不会重复启动；10 分钟内的重复双击被锁文件拦截。

- 脚本：scripts/start_paperflow.ps1（受版本控制）
- 桌面入口：C://Users//obullo//Desktop//PaperFlow 一键启动.bat（纯启动器，不含业务逻辑）
- Windows 注意：脚本必须保存为 UTF-8 with BOM，否则中文字符串会被按 ANSI 解析导致语法错误。

---

### 1.6 研究 Agent 工作区

访问 `/research`：自然语言目标 → 可编辑计划 → 用户批准 → 受控执行 → 证据综合。
独立 SQLite `data/api/research.sqlite`（删除即可回滚，不触碰论文库）；
事实 / 推断 / 建议强制分离，无证据时明确未知。详见 `docs/RESEARCH_AGENT.md`。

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

## 6. 自然语言 Agent（新增）

- 入口：`POST /api/v1/agent/chat`（前端「AI 助手 → Agent 对话」页签）；
- 复用既有 LangGraph Agent（记忆检索 → 规划 → 工具调用 → 记忆沉淀），**未重写 Agent**；
- 16 个工具覆盖：文献库读写、在线检索、批量下载、本地文件夹导入、CCF 判定、
  结构化摘要、自动分类、任务进度查询；
- 全部工具在本机执行；模型默认本地 `qwen3:4b`，指定云端模型时需用户主动选择。

## 7. CCF 等级与严格下载（新增）

- 目录来自 **CCF 官方《推荐国际学术会议和期刊目录》PDF 解析**（2019/2022/2026 三版，681 条），
  记录源 URL 与源文件 SHA256，可追溯；
- 等级 = **目录条目 + 目录版本** 的确定性匹配，**不由模型判断**；
- `CCF-A Only` 为 **Fail-Closed**：未知 / B / C / 非收录 / 歧义一律拒绝下载，
  下载提交与执行前各校验一次，拒绝原因留档。

## 8. 本地文件夹导入（新增）

- `POST /api/v1/import/scan` 只读预览（找到/有效/重复/损坏/需 OCR）；
- `POST /api/v1/import/start` 批量导入：解析 → 元数据 → 登记 → 向量索引 → 摘要 → 分类；
- **原始文件零改动**（只复制副本入库），库中已有按 hash 跳过。

## 9. 前端

- 技术栈：React 18 + TypeScript + Vite 6 + Ant Design 5 + React Router 6 + TanStack Query 5 + Axios。
- 页面：概览、论文发现、文献库、任务中心（SSE 实时进度）、AI 助手（RAG 问答 + 多论文比较）、
  模型设置、系统设置。全部使用真实 API，没有任何 mock 数据。
- 生产构建后由 FastAPI 同源托管（`frontend/dist`），无需额外反向代理；
  开发期用 `npm run dev`（Vite Proxy，`PF_PROXY_TARGET` 可指向其他实例）。
- 开发方式与排错：[`docs/FRONTEND_DEVELOPMENT.md`](docs/FRONTEND_DEVELOPMENT.md)
- 安全边界：访问 Key 仅存 `sessionStorage`（当前标签页），模型 API Key 永不进入前端。

> Dify / Docker 交互方案已废弃并从项目中清理；历史审计记录保留在 `reports/`。

---

## 10. 测试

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
```

**可重复端到端验收**：运行 `python tools/run_acceptance.py`，按检索、下载、解析、分析/分类、入库/索引、问答和任务恢复分阶段执行隔离测试，并生成 `reports/acceptance/latest.json`。流程边界、真实模型/外网验收及人工检查见 [`docs/ACCEPTANCE.md`](docs/ACCEPTANCE.md)。

## 10.1 元数据来源与追溯

文献详情会展示标题、作者、年份、期刊/会议、DOI、arXiv ID、ISSN 的来源及人工确认状态；编辑操作会留下旧值/新值/来源历史。人工确认字段会锁定，自动来源更新不得覆盖。兼容扩展、来源优先级与回滚方式见 [`docs/ACCEPTANCE.md`](docs/ACCEPTANCE.md)。

---

## 11. 数据与安全

- 用户数据：`data/papers/`、`data/parsed/`、`data/database/*.sqlite`、`data/chroma/`、`data/api/usage.jsonl`。
- **向量库位置**：Chroma 1.5.x 的 HNSW 段无法从非 ASCII 路径加载（中文目录会报
  `Error loading hnsw index`）。项目路径含中文时，向量库自动落到
  `%LOCALAPPDATA%/PaperFlow/chroma`；可用 `PAPERFLOW_CHROMA_DIR` 指定 ASCII 路径。
  迁移工具：`python tools/migrate_chroma_dir.py`。
  **任何清理/迁移都需要先备份并显式确认**。
- 模型配置：`data/api/model_configs.sqlite`（独立库，可单独备份）。
- 凭证：DPAPI（Windows 用户级）或 Fernet（`PAPERFLOW_MASTER_KEY` / `data/api/.secret.key`）。
  换机器/换用户后旧密文无法解密，需要重填 Key。
- 详见 [`docs/SECURITY.md`](docs/SECURITY.md)。

---

## 12. 已知限制

1. 6GB 显存下本地生成默认串行（`PAPERFLOW_LOCAL_LLM_CONCURRENCY=1`）；并发任务会排队。
2. 前端写操作（编辑元数据/删除论文/取消任务）未对生产数据做真机验证，详见最终报告。
3. 云端模型未用真实 Key 做端到端生成验证（协议层已用 MockTransport 测试）。
4. 历史向量中的孤儿分块已清理至 1 条（UNIALIGN PDF 尚未入库）；工具只报告不自动删除。
5. Agent 依赖 4B 模型的工具选择能力：复杂"上下文指代型"指令仍可能漏调用工具（本轮实测 8 条指令中 7 条触发工具）。
6. arXiv 候选通常不带期刊/会议信息，严格 CCF-A 模式下这类来源几乎全部被拒（工具会说明原因）。

---

## 13. 文档索引

| 文档 | 内容 |
|---|---|
| `docs/ARCHITECTURE.md` | 分层、数据流、关键设计取舍 |
| `docs/MODEL_CONFIGURATION.md` | 多供应商、凭证、任务绑定、错误码 |
| `docs/API_ENDPOINTS.md` | 全部端点与字段 |
| `docs/FRONTEND_DEVELOPMENT.md` | 前端开发、代理、鉴权与排错 |
| `docs/PERFORMANCE.md` | 性能现状与基准方法 |
| `docs/SECURITY.md` | 威胁模型与密钥管理 |
| `docs/DATA_MIGRATION.md` | 模型库/向量元数据的迁移与回滚 |
| `reports/IMPLEMENTATION_PROGRESS.md` | 分阶段实施记录 |
| `reports/FINAL_IMPLEMENTATION_REPORT.md` | 最终交付报告 |
