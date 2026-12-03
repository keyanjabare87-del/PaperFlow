# IMPLEMENTATION_BASELINE.md — 增量开发基线（阶段 0）

> 生成时间：2026-12-03 18:30（GMT+8）
> 性质：**基线记录**。本阶段只做了只读检查与一份源码快照，未修改任何业务代码、数据库、向量库或 Dify 资产。
> 环境：`D:/anaconda3/envs/local-agent/python.exe`（Python 3.11.18）

---

## 一、版本控制状态（关键风险）

| 项 | 实测结果 |
|---|---|
| Git 仓库 | **不存在**（`git status` → `fatal: not a git repository`） |
| 当前分支 | 无 |
| 未提交修改 | 无（因为没有仓库） |
| `.gitignore` | **不存在** |

**结论**：项目当前没有版本控制回滚能力。任何代码改动都无法用 `git diff` 追溯、无法用 `git checkout` 回退。

**本阶段采取的保护措施（不触碰用户数据）**：

- 已生成源码快照 `backups/source-baseline-20261203.zip`（187 个文件，0.68 MB）。
- 内容：`app/`、`dify/`、`prompts/`、`tests/`、`docs/`、`reports/`、`config/`、`requirements.txt`、`.env.example`、根目录 `*.md`。
- **不包含** `data/`（用户论文、SQLite、Chroma）、`.env`、`__pycache__`、`.coverage`。
- 校验和：`backups/source-baseline-20261203.sha256`
  `3788f9f2e76ec02317401495a9b397a49672f5c96b3c7b1c97994c1746317503`

**建议（待用户决定，未执行）**：初始化本地 Git 仓库并补 `.gitignore`（排除 `data/`、`.env`、`backups/`、`__pycache__`），再做一次 initial commit。这样后续每个阶段都能独立 diff 与回滚。**在获得确认前不会执行 `git init`。**

---

## 二、当前可运行功能（源码 + 只读探测核对）

| 能力 | 入口 | 状态 |
|---|---|---|
| 论文多源检索 + 去重 + TTL 缓存 | `POST /api/v1/search` | 已实现 |
| 下载 / 批量下载 | `POST /api/v1/download` | 已实现 |
| LangGraph 全流程流水线 | `POST /api/v1/pipeline` | 已实现 |
| 文献库列表 / 详情 | `GET /api/v1/papers`、`/papers/{id}` | 已实现 |
| 重新解析 / 重新分类 / 单篇分析 | `POST /papers/{id}/reparse|reclassify|analyze` | 已实现 |
| 多论文比较 | `POST /api/v1/compare` | 已实现 |
| RAG 问答（带证据校验） | `POST /api/v1/qa` | 已实现 |
| 任务中心（列表/详情/SSE/取消/恢复） | `/api/v1/tasks*` | 已实现 |
| 用量统计 / LLM 预检 / 健康检查 | `/usage/summary`、`/llm/preflight`、`/health` | 已实现 |
| Dify OpenAPI 工具 15 个 + Chatflow | `dify/` | 文件已生成，**未真机部署** |

API 路径核对：`app/api/routers/` 内 15 条 `@router.*` + `main.py` 内 3 条系统端点 = **18 条**，与 `PROJECT_AUDIT.md` 一致。

---

## 三、测试基线（本次实测）

```
命令：D:/anaconda3/envs/local-agent/python.exe -m pytest tests -q
结果：400 passed, 1 warning in 35.44s
```

- 唯一 warning：`fitz` 弃用提示（`pymupdf` 2.x 保留别名），非功能问题。
- `pytest-timeout` **未安装**，`--timeout` 参数不可用；命令中不得带该参数。
- 基线结论：**当前测试全绿**。后续任何新增失败都能明确归因于本轮改动。

---

## 四、依赖与环境（实测导入）

| 包 | 状态 | 版本 |
|---|---|---|
| `win32crypt`（DPAPI） | OK | 系统组件 |
| `cryptography` | OK | 50.0.2（Fernet 兜底） |
| `httpx` | OK | 0.28.1（统一 REST Provider） |
| `fastapi` | OK | 0.165.0 |
| `pydantic` | OK | 2.14.4 |
| `chromadb` | OK | 1.5.9 |
| `langgraph` | OK | 已安装 |
| `pytest` | OK | 9.2.0 |
| `google.generativeai` | 未安装 | Gemini 走 REST，符合预期 |

- `requirements.txt` 未包含 `httpx`、`cryptography`、`pywin32`，本轮新增模型层后需补充。
- `.env` **不存在**，当前运行完全依赖默认值与进程环境变量。

---

## 五、数据库与向量库现状（只读核对）

### 5.1 SQLite

`data/database/paper_registry_v2.sqlite`：

- 表：`papers`、`paper_downloads`、`paper_analysis`、`paper_classification`、`paper_tags`、`sqlite_sequence`。
- `papers.index_status` 取值分布：`indexed=1`、`pending=2`（共 3 篇）。
- `papers.file_hash` 有 UNIQUE 约束；`file_path NOT NULL`。

`data/api/api_tasks.sqlite`：`api_tasks`、`api_idempotency`（任务持久化与幂等）。

### 5.2 Chroma

```
collection: paperflow_papers   count: 175   metadata: None
chunk metadata keys: source, file_path, page, chunk_index, total_pages
```

**确认存在两个缺口（与审计一致）**：

1. 集合级 `metadata=None` → 未记录 embedding 模型名与维度，无法检测混维。
2. chunk 级 metadata **无 `paper_id`** → 无法按论文精确删除/重建，也无法可靠检测"Registry 有、Chroma 无"。

### 5.3 不应触碰的数据（硬约束）

以下路径在本轮开发中**只读**，任何清理/迁移都必须单独申请并先备份：

```
data/papers/          用户 PDF 原件
data/parsed/          解析结果
data/database/*.sqlite
data/chroma/          175 条向量
data/api/usage.jsonl  历史用量账本
data/api/logs/        事件日志
data/candidates/      搜索结果快照
```

---

## 六、审计报告与当前代码的差异核对

| 审计结论 | 代码实测 | 判定 |
|---|---|---|
| `app/` 121 个 Python 文件 | 121 | 一致 |
| API 18 条路径 | 15 Router + 3 系统 = 18 | 一致 |
| Chroma `metadata=None`，count=175 | 完全一致 | 一致 |
| 旧链路仍用 `ChatOllama` | `graph/agent_nodes.py`、`memory/manager.py`、`rag/qa_chain.py` 各 1 处 | 一致 |
| `app/graph` 不在 API 调用链 | 全项目无 `app.graph` 外部引用（仅 `app/graph/run_agent.py` 自身） | 一致 |
| `app/rag/qa_chain.py` 仅 CLI 使用 | 仅 `app/rag/run_qa.py` 引用 | 一致 |
| 缓存签名不含 provider/config_id | `analysis_service.py`、`classification_service.py` 均只含 `model` | 一致 |
| `ModelRouter` 非 ollama 抛 `NotImplementedError` | `router.py:87-91` | 一致 |
| `QaRequest` 无模型选择字段 | `schemas.py:103-108` 仅 `question/paper_id/top_k` | 一致 |

**差异**：无功能性差异。唯一补充事实是 `papers.index_status` 已有 `pending/indexed` 两态字段（审计未列出分布），可作为阶段 6 自动索引的状态载体，**无需新建表**。

---

## 七、已知风险（开发前）

| ID | 风险 | 影响 | 本轮处置 |
|---|---|---|---|
| R-01 | 无 Git，无回滚 | 误改无法恢复 | 已建源码快照；建议初始化 Git（待确认） |
| R-02 | Chroma 集合无 embedding 元数据 | 换模型可能混维污染 | 阶段 6 加守卫（只读检测 + 显式重建） |
| R-03 | chunk 无 `paper_id` | 无法按论文重建索引 | 阶段 6 新写入补 `paper_id`；历史数据只标记不删 |
| R-04 | 150 条旧向量无 paper_id | 一致性诊断只能按 `source/file_path` 推断 | 诊断脚本按路径匹配，结果标注"推断" |
| R-05 | 6GB 显存已触顶（峰值 5727/6144MB） | 并发推理会 OOM | 阶段 5 加本地并发闸门，默认串行 |
| R-06 | 缓存签名不含 provider/config_id | 多模型下可能错误复用 | 阶段 1 扩展签名 |
| R-07 | Dify/Docker 未安装 | 无法真机联调 | 阶段 4 只做资产 + 离线校验，装 Docker 需用户确认 |
| R-08 | 无 `.env`，`.env.example` 未含模型层变量 | 配置发现成本高 | 阶段 1 补充样例 |

---

## 八、开发前基线结论

1. 测试基线 **400 passed**，可作为回归红线。
2. 业务主流程（搜索→下载→解析→分析→分类→入库）完整，**不得重写**。
3. 模型层只有 Ollama 单供应商，是唯一需要结构性扩展的位置。
4. `app/graph/`、`app/memory/`、`app/rag/qa_chain.py` 为**离线旧链路**，不在 API 调用链上；迁移时保留兼容包装，不做机械替换。
5. 数据层缺口集中在 Chroma 元数据，属于"可加不可删"的增量修复。
6. 本轮不执行：`git init`、Docker 安装、数据库迁移、Chroma 清理。

---

## 九、下一步（阶段 1）

按指令顺序进入**统一多模型接入架构**：

1. 新增 `app/llm/base.py`（统一请求/响应/能力/异常）。
2. 新增 `app/llm/providers/`（ollama 包装、openai-compatible、anthropic、gemini）。
3. 新增 `app/models/`（配置存储 + DPAPI/Fernet 加密 + Service）。
4. 扩展 `app/llm/router.py` 为任务级路由（保留三层级兼容壳）。
5. 扩展缓存签名（provider + config_id + prompt_version）。
6. 补测试：默认本地不变、云模型不自动调用、Key 不泄漏。

预计修改文件在阶段 1 开工前单独列出。
