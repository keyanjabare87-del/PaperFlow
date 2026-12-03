# PROJECT_AUDIT.md — PaperFlow 项目总体只读审计

> 审计性质：**只读**。本次审计仅检查、分析并生成报告，未修改任何项目代码、数据库、Dify 配置或依赖，未执行压测，未编造数据。
> 审计日期：2026-12-03｜项目路径：`D:\学习\PapperFlow`｜运行环境：conda 环境 `local-agent`（`D:\anaconda3\envs\local-agent\python.exe`，见 `DEPLOYMENT_GUIDE.md`）
> 本报告所有结论均来自实际文件读取、源码静态检查与只读运行时探测；无法验证的项明确标注。

---

## 一、项目定位与边界

PaperFlow 是一套**本地优先**的学术论文流水线系统：搜索 → 下载 → 解析 → 结构化分析 → 自动分类 → 入库 → RAG 问答 / 多论文比较。当前架构分层如下：

| 层 | 目录 | 职责 | 审计状态 |
|---|---|---|---|
| 业务服务层 | `app/analysis/`、`app/classification/`、`app/discovery/`、`app/download/`、`app/assist/`、`app/rag/` | 论文解析、分析、分类、搜索、下载、问答、比较 | 已实现，复用充分 |
| 工作流层 | `app/workflow/`、`app/graph/` | LangGraph 8 节点流水线、`SqliteSaver` 断点恢复 | 已实现；`app/graph/` 为旧链路 |
| LLM 层 | `app/llm/`（3 个文件） | `OllamaClient` + 三层级路由 + 用量账本 | 已实现，**仅 Ollama 单一供应商** |
| API 层 | `app/api/` | FastAPI 统一入口、异步任务、SSE、鉴权、日志 | 已实现，18 条 API 路径 |
| 数据层 | `data/database/*.sqlite`、`data/chroma/`、`data/api/` | 论文库、任务库、向量库、用量/事件日志 | 已实现 |
| Dify 交互层 | `dify/` | OpenAPI 工具包 + Chatflow DSL | 已实现，**未真机部署** |

原则一致性：Router 只做参数校验与 Service 调用，业务逻辑保留在 Service；Dify 只负责交互，不做业务。

---

## 二、项目规模（实测）

- `app/` 下 Python 源文件：**121 个**。
- 核心子目录：`analysis`、`api`、`assist`、`classification`、`discovery`、`download`、`rag`、`workflow`、`llm`、`graph`、`memory`、`core` 等。
- API 路由：**18 条路径**（5 个 Router + 3 个系统端点，见下）。
- Dify 资产：OpenAPI **15 个工具**；Chatflow **34 节点 / 33 边 / 7 类意图**。
- 数据库（实测存在的 DB 文件）：
  - `data/database/paper_registry_v2.sqlite`：表 `papers / paper_downloads / paper_analysis / paper_classification / paper_tags / sqlite_sequence`；`papers` 索引 `idx_papers_index_status / idx_papers_category / idx_papers_year / idx_papers_title` + 2 个唯一索引。
  - `data/database/paper_registry.sqlite`：旧版单表 `papers`。
  - `data/api/api_tasks.sqlite`：表 `api_tasks / api_idempotency`；`api_tasks` 索引 `idx_api_tasks_created / idx_api_tasks_status`。
  - `data/database/paperflow_checkpoints.sqlite`（LangGraph）、`data/database/agent_memory.sqlite`、`data/chroma/chroma.sqlite3`。
  - 另有 `data/eval/phase4/`、`data/eval/phase7/`、`data/eval/stage8/` 下的多评估库（非生产）。

---

## 三、API 层现状（源码静态核对）

所有业务 Router 前缀 `/api/v1`，任务 Router 前缀 `/api/v1/tasks`，均带 `require_api_key` 依赖；`health / usage / preflight` 为系统端点。

| 方法 | 路径 | Router |
|---|---|---|
| POST | `/api/v1/search` | search |
| GET | `/api/v1/papers` | papers |
| GET | `/api/v1/papers/{paper_id}` | papers |
| POST | `/api/v1/download` | papers |
| POST | `/api/v1/pipeline` | papers |
| POST | `/api/v1/papers/{paper_id}/reparse` | papers |
| POST | `/api/v1/papers/{paper_id}/reclassify` | papers |
| GET | `/api/v1/tasks` | tasks |
| GET | `/api/v1/tasks/{task_id}` | tasks |
| GET | `/api/v1/tasks/{task_id}/events`（SSE） | tasks |
| POST | `/api/v1/tasks/{task_id}/cancel` | tasks |
| POST | `/api/v1/tasks/{task_id}/resume` | tasks |
| POST | `/api/v1/papers/{paper_id}/analyze` | analysis |
| POST | `/api/v1/compare` | analysis |
| POST | `/api/v1/qa` | qa |
| GET | `/api/v1/health` | 系统 |
| GET | `/api/v1/usage/summary` | 系统 |
| GET | `/api/v1/llm/preflight` | 系统 |

合计 **18 条路径**。注：本 FastAPI 版本将 `include_router` 注册项保留为 `_IncludedRouter` 包装，直接遍历 `app.routes` 只能看到 3 条系统路由；上表以各 Router 源码中的 `@router.*` 声明与 `APIRouter(prefix=...)` 为准核对。

API 层已具备：统一响应信封、统一错误码、`request_id` 中间件、结构化事件日志（`data/api/logs/events.jsonl`）、2MB 请求体限制、LLM preflight、usage 汇总、任务生命周期字段与阶段标签。

---

## 四、关键依赖（在 conda `local-agent` 实测导入）

| 模块 | 状态 | 用途判断 |
|---|---|---|
| `cryptography` | ✅ | 可用于 Fernet 凭证加密兜底 |
| `win32crypt` | ✅ | Windows DPAPI 凭证加密（推荐路径） |
| `keyring` | ❌ | 未安装，不依赖 |
| `openai` | ✅ | 已安装，但方案建议不用 SDK |
| `anthropic` | ✅ | 已安装，但方案建议不用 SDK |
| `google.generativeai` | ❌ | 未安装；Gemini 走 REST |
| `httpx` | ✅ | 统一 REST Provider 可用 |
| `yaml` / `fastapi` / `uvicorn` / `psutil` / `langchain_ollama` | ✅ | 现有栈完整 |

`requirements.txt` 已固定 `langchain-core>=1.8,<2`、`langchain-text-splitters>=1.2`、`langchain-ollama>=1.2`、`langchain-chroma>=1.2`（含主版本升级需先跑测试的提示）。

---

## 五、运行环境与部署现状（实测）

- Docker Desktop：**未安装**（`docker` 命令不可用）。
- Dify 服务：未运行（`http://localhost` HTTP 000）。
- PaperFlow API：`http://127.0.0.1:8600/docs` 为此前阶段启动入口；本次只读审计**未启动/未停止**任何服务。
- 安装辅助：`C:\Users\obullo\install-dify.ps1`（管理员运行脚本）、`C:\Users\obullo\Downloads\docker-install\Docker Desktop Installer.exe`、`C:\Users\obullo\dify-main\` 已就绪，但因权限策略未能自动安装。
- 结论：**Dify 侧任何改动目前只能做结构/离线校验，无法真机导入联调**。

---

## 六、已知边界与遗留问题（沿用 Phase 7 实测结论，非本次新测）

1. **LLM 是绝对瓶颈**：端到端 85s 中约 69s（81%）为 LLM；单篇分析 62.3s。
2. **显存触顶**：6GB 显存下 `qwen3:4b@16k` 占用约 5.4GB、21% CPU offload；GPU 峰值 5727/6144MB。无并发推理余量。
3. **B-03**：流水线入库后不自动建向量。
4. **向量层遗留**：`paperflow_papers` 集合 count=175、metadata=**None**，存在孤儿/重复分块。
5. **RAG 边界拒答**存在模型判定波动（非缓存回归，属模型边界问题）。
6. **`paper_detail` 延迟热点**约 230ms（多次独立 SQL）。
7. **旧链路遗留**：`app/graph/agent_nodes.py`、`app/memory/manager.py`、`app/rag/qa_chain.py` 仍直接使用 `ChatOllama`，但 API/新 workflow 未发现引用。

---

## 七、审计方法与声明

- 源码核对：直接读取 `app/api/main.py`、各 Router、`app/llm/router.py`、`app/llm/usage.py`、`app/core/cache_keys.py`、`app/analysis/analysis_service.py`、`app/classification/classification_service.py`、`app/rag/vector_store.py`。
- 运行时只读探测：用 conda `local-agent` Python 导入 `create_app()` 检查路由注册机制；导入 `chromadb` 只读打开集合查 metadata/count；`sqlite3` 只读查询表/索引；`__import__` 检查依赖。
- YAML 资产核对：环境无 PyYAML，改用只读 grep 统计 `operationId`（15）与节点 `type`（7 answer / 14 code / 7 http-request / 4 llm / 1 question-classifier / 1 start = 34）。
- **未修改任何文件、数据库、Dify 配置或依赖；未执行完整压测；性能数字均引用既有 Phase 7 报告并注明来源，本次未重新测量。**

---

## 八、总体判断

项目主体功能完整、分层清晰、可复用资产充足；增量开发（多模型 API + Dify 前端完善）具备"最小侵入、保留默认本地行为"的落地条件。主要缺口集中在**模型层单一供应商**、**Embedding 元数据缺失**、**Dify 未部署**三处，详见同目录 `MODEL_INTEGRATION_AUDIT.md`、`DIFY_UI_AUDIT.md`、`INCREMENTAL_DEVELOPMENT_PLAN.md`。
