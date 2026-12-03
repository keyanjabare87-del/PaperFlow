# PaperFlow × Dify 本地部署与接入手册

> 目标：在本地把 Dify 跑起来，导入 PaperFlow 的工具与界面，30 分钟内得到可用的科研助手。
> 全部业务逻辑在 PaperFlow FastAPI（`app/api/`），Dify 只做交互层——不迁移任何业务代码。

---

## 0. 架构与前提

```
浏览器 ──▶ Dify (localhost)          ← 界面 / 会话 / 路由 / 渲染
              │ HTTP（X-API-Key 可选）
              ▼
          PaperFlow FastAPI (localhost:8600)   ← 全部业务逻辑
              │
              ├── Ollama (11434)：qwen3:4b + nomic-embed-text
              ├── SQLite：paper_registry_v2.sqlite + api_tasks.sqlite
              └── Chroma：data/chroma
```

| 组件 | 状态 | 说明 |
|---|---|---|
| PaperFlow API | ✅ 已交付（Phase 2） | `python -m uvicorn app.api.main:app --port 8600` |
| Ollama + 两个模型 | ✅ 已就绪 | `ollama list` 应能看到 qwen3:4b、nomic-embed-text |
| Dify | ❌ 本机未安装 | 见 §1 部署 |
| 本地管理台 | ✅ 随 API 提供 | `http://127.0.0.1:8600/admin`（模型设置/任务/文献库/概览） |

> **模型设置为什么不在对话里做**：Dify 的会话变量与日志不适合承载 API Key。
> 因此对话只提供“查看当前模型/任务绑定”，新增/编辑/测试凭证在 `/admin` 完成；
> Key 以密码框提交一次，后端加密保存（DPAPI/Fernet），不再回显。
| Docker Desktop（Windows） | 部署 Dify 需要 | 官方安装：https://www.docker.com/products/docker-desktop/ |

---

## 1. 本地部署 Dify

```powershell
# 1) 克隆（官方仓库，--depth 1 只拉最新版）
git clone https://github.com/langgenius/dify.git --depth 1
cd dify\docker

# 2) 配置
copy .env.example .env

# 3) 启动（首次会拉取镜像，约 5–15 分钟）
docker compose up -d

# 4) 初始化：浏览器打开 http://localhost
#    首次访问会要求创建管理员账号（本地存储，无外部依赖）
```

验证：登录后进入「工作空间」，右上角能新建应用即部署成功。
容器内访问宿主机 PaperFlow API 使用 `http://host.docker.internal:8600`
（Docker Desktop for Windows 原生支持该域名）。

---

## 2. 导入 PaperFlow 工具（OpenAPI）

1. Dify 左侧「工具」→「自定义」→「导入 API」；
2. 上传本仓库文件 **`dify/paperflow_openapi.yaml`**；
3. 服务器地址默认 `http://host.docker.internal:8600`（在工具详情里可改）；
4. 若 PaperFlow 设置了 `PAPERFLOW_API_KEY`：在工具的「授权」里选择 API-Key，
   Header 填 `X-API-Key`，值填你的 Key；未设置 Key 则跳过；
5. 导入后可看到 32 个工具（检索/流水线/任务/文献库/问答/比较/模型管理/概览），
   「测试」按钮调用 `/health` 应返回 success=true。

> 工具数量与 PaperFlow 端点一一对应；Phase 3 新增的 reparse / reclassify 已包含在内。

---

## 3. 搭建界面（两种方式任选）

### 方式 A（推荐）：导入 Chatflow DSL —— 一键得到完整界面

1. Dify「工作室」→「导入 DSL 文件」→ 选择 **`dify/dsl/paperflow_chatflow.yml`**；
2. 导入后进入编排页，检查两点：
   - **环境变量** `PAPERFLOW_API_URL`：默认 `http://host.docker.internal:8600`，
     与实际部署不符时修改（若导入时报环境变量格式错误，删掉 YAML 里的
     `environment_variables` 段再导入，然后在「变量与密钥」里手动创建同名变量）；
   - **模型**：每个 LLM / 问题分类节点当前指向 Ollama 的 `qwen3:4b`，
     请逐个重新选择你实际可用的供应商与模型（共 5 个节点：意图分类 + 3 个参数提取 + 无）；
3. 右上角「预览」直接对话测试，发布后获得独立访问链接。

Chatflow 已内置六大功能入口（对应 UI 侧五个功能区 + 库内重算）：

| 分支 | 用户说法示例 | PaperFlow 接口 |
|---|---|---|
| 论文问答 | "Attention 论文的优化器是什么？" | `POST /api/v1/qa` |
| 论文发现 | "搜索 2023 年后的多模态对齐论文" | `POST /api/v1/search` |
| 流水线处理 | "流水线处理 多模态对齐，只要 2 篇" | `POST /api/v1/pipeline` |
| 任务中心 | "任务进度如何？" / "任务 task-xxx 进度" | `GET /api/v1/tasks[/task-xxx]` |
| 文献库浏览 | "库里有哪些综述？" / "详情 P-d87d482d5ae7" | `GET /api/v1/papers[/...]` |
| 库内重算 | "重新分类 P-d87d482d5ae7" | `POST /api/v1/papers/{id}/reclassify` |
| 论文比较 | "比较 P-de24ede0f541 与 P-a629895e6647" | `POST /api/v1/compare`（完成后任务详情展开报告） |

### 方式 B（备选）：Agent 应用 + 工具

1. 「工作室」→「创建空白应用」→ 选 **Agent**；
2. 模型选 qwen3:4b；在工具区添加 §2 导入的 paperflow 工具（勾选 search/qa/pipeline/task_status/task_list/paper_detail 即可）；
3. 粘贴以下系统提示词：

```text
你是 PaperFlow 科研助手。所有论文检索、下载、解析、分类、问答都通过 PaperFlow 工具完成，不要编造结果。

行为准则：
1) 用户要找论文 → 调 paperflow_search，把返回的 results 整理为 Markdown 表格（标题/作者/年份/期刊/DOI/被引/是否OA/候选ID）；
2) 用户要自动处理 → 调 paperflow_pipeline，把返回的 task_id 告诉用户，并主动调 paperflow_task_status 轮询（每 10 秒一次，最多 10 次），完成后汇报入库数量；
3) 用户问论文内容 → 调 paperflow_qa（若用户给出 P- 开头 ID 则传入 paper_id）；回答必须带 citations 里的论文标题、页码与原文引文；answerable=false 时如实转述 reason，不要编造；
4) 用户管理文献库 → 调 paperflow_list_papers / paperflow_paper_detail；重新解析用 paperflow_reparse_paper，重新分类用 paperflow_reclassify_paper，提交后告知 task_id；
5) 所有错误（success=false）原样告知 error_code 与 message，并建议用户运行 GET /health 或 /llm/preflight 自检。
6) 引文格式统一为：-《标题》第 N 页："原文摘录"。
```

方式 B 灵活但依赖模型工具调用质量；方式 A 路由与渲染确定性强。建议先用 A 上线，再把 Agent 版当探索入口。

---

## 4. PaperFlow 连接配置汇总

| 配置项 | 值 | 说明 |
|---|---|---|
| API 地址（Dify 容器视角） | `http://host.docker.internal:8600` | 已写入 DSL 环境变量与 OpenAPI servers；改端口同步改 `PAPERFLOW_API_PORT` |
| API Key | `PAPERFLOW_API_KEY`（可选） | PaperFlow 与 Dify 两侧一致；本地内网可留空 |
| 超时 | search 90s / qa 180s（PaperFlow 侧）；Dify HTTP 节点 30–90s | pipeline/analyze 必须 task_id 轮询，不要同步等待 |
| 任务轮询 | `GET /api/v1/tasks/{id}` 每 3–5s 起步、退避至 10s，终态即停；页面直连可用 SSE `GET /api/v1/tasks/{id}/events`；chatflow 中直接回复“任务 xxx 进度” |

---

## 5. 功能入口使用说明（用户视角）

1. **论文发现**：输入主题/年份/数量 → 返回候选表（标题、作者、年份、期刊、DOI、被引、OA、PDF 可用性、候选ID、摘要摘要）。支持继续用自然语言追加筛选条件重新搜索。
2. **自动化论文处理**：说“流水线处理 <主题>”，三段开关可用自然语言表达（“只检索”“下载但先不分析”）；提交后拿 task_id，随时问进度。
3. **任务中心**：问“任务进度”看最近 10 个任务（ID/类型/状态/阶段/耗时/错误）；问“任务 task-xxx”看单个任务详情；失败/中断的 pipeline 任务可让助手 resume。
4. **个人文献库**：“库里有什么”“库里关于 transformer 的论文”→ 列表；“详情 P-xxx”→ 元数据+分析状态+证据核验计数+自动分类+三类标签；在此基础上说“重新解析/重新分类”触发重算任务。
5. **论文问答**：直接提问；问题里带上 P- ID 可限定单篇；回答只基于通过原文核验的证据，附论文标题+页码+原文摘录；证据不足时明确拒答。

---

## 5.3b 防重复点击与状态展示（Phase 6）

- 提交类工具/HTTP 节点可携带 `Idempotency-Key`；未携带时，API 对同参数 60s 窗口内的
  运行中任务自动合并（`duplicate=true`，消息"重复请求已合并到既有任务"）；
- 任务查询返回 `stage_label_en`（Searching/Deduplicating/Filtering/Downloading/Analyzing/
  Classifying/Saving/Completed (Summary)——由真实 emit 驱动，**无虚假百分比**）、
  `duration`、`result_summary`（成功/失败数量）与 `error_message`；
- Chatflow 任务中心渲染节点已升级为卡片式输出（状态/阶段/耗时/计数/错误），
  离线渲染样例验证通过；
- 结构化日志与调用链（request_id/task_id 串联到 Ollama）见 `docs/OBSERVABILITY.md`。

## 5.4 本期如实声明的边界

- 流水线入库后**向量索引尚未建立**（B-03 功能缺口），新入库论文立即 `/qa` 会拒答；
  Phase 3 方案不变：手动 `python -m app.library.run_library --reindex <paper_id>` 补索引；
- pipeline 任务支持**节点边界协作式取消**：当前阶段（含一次 LLM 调用）结束后停止，
  已完成阶段保留在 checkpoint，可 `resume`；取消不会把任务伪装成 completed/failed；
- arXiv 检索 API 403 为外部环境问题，搜索/流水线已自动回退 OpenAlex + Crossref。

> 部署/连接/使用/安全四份专项文档：`DEPLOYMENT_GUIDE.md`、`DIFY_CONNECTION_GUIDE.md`、
> `USER_GUIDE.md`、`SECURITY_CHECKLIST.md`（项目根目录）。

## 6. 故障排查

| 现象 | 排查 |
|---|---|
| 工具测试报连接失败 | PaperFlow API 是否启动；Dify 容器内 `host.docker.internal` 是否可达（Docker Desktop 必需） |
| 问答返回 MODEL_LOAD_FAILED | `ollama list` 确认 qwen3:4b；或浏览器访问 `http://127.0.0.1:8600/api/v1/llm/preflight` 自检 |
| Chatflow 里 HTTP 节点 URL 为空 | 环境变量 `PAPERFLOW_API_URL` 未创建——按 §3 方式 A 第 2 步补建 |
| DSL 导入报版本不匹配 | 该 DSL 按 Dify 0.2.x 格式编写；1.x 可正常导入旧格式，若仍失败改用 §3 方式 B（Agent），或按 `docs/DIFY_APP_DESIGN.md` 的节点表手动搭建 |
| 流水线入库后问答拒答 | 流水线入库后已自动建索引；若历史论文缺索引，打开 `/admin` → 文献库 → 重建索引，或 `POST /api/v1/papers/{id}/reindex`；一致性用 `python tools/check_index_consistency.py` 诊断 |
| 任务一直 running | 看任务 progress 行；服务重启会自动把遗留任务标为 failed（可 resume） |

---

## 7. 本仓库新增文件清单

```
dify/
├── paperflow_openapi.yaml      # 32 个工具的 OpenAPI（业务 + 模型管理 + 概览）
├── dsl/
│   └── paperflow_chatflow.yml  # Chatflow DSL（40 节点，九类意图）
└── README.md                   # 本文件
docs/DIFY_APP_DESIGN.md         # 设计说明（节点级蓝图 / 交互说明 / 交付对照）
```
