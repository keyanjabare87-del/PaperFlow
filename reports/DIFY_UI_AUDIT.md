# DIFY_UI_AUDIT.md — Dify 前端与交互层审计（只读）

> 只读审计产物。未修改 Dify 配置、DSL、OpenAPI 文件，未安装 Docker/Dify，未真机导入验证。
> 事实来源：直接读取 `dify/paperflow_openapi.yaml`、`dify/dsl/paperflow_chatflow.yml`、`dify/README.md`、相关源码与根目录 Phase 8 文档。

---

## 一、Dify 运行时状态（实测）

| 项 | 状态 | 证据 |
|---|---|---|
| Docker Desktop | 未安装 | `docker` 命令不可用 |
| Dify 服务 | 未运行 | `http://localhost` HTTP 000 |
| 安装脚本 | 已生成 | `C:\Users\obullo\install-dify.ps1`（管理员运行） |
| Dify 源码 | 已下载 | `C:\Users\obullo\dify-main\` |
| PaperFlow API | 此前阶段以 `127.0.0.1:8600` 启动；本次未触碰 | `DEPLOYMENT_GUIDE.md` |

结论：**Dify 侧只能做文件结构与离线逻辑校验，真机导入/联调未完成**。这是当前最大验证缺口。

---

## 二、OpenAPI 工具包审计

文件：`dify/paperflow_openapi.yaml`，只读 grep 计数 `operationId` 共 **15 个**，与方案一致：

| 分类 | 工具 |
|---|---|
| 论文发现/处理 | `paperflow_search`、`paperflow_download`、`paperflow_pipeline` |
| 任务中心 | `paperflow_task_status`、`paperflow_task_list`、`paperflow_task_cancel`、`paperflow_task_resume` |
| 文献库 | `paperflow_list_papers`、`paperflow_paper_detail` |
| 分析/比较 | `paperflow_analyze_paper`、`paperflow_reparse_paper`、`paperflow_reclassify_paper`、`paperflow_compare` |
| 问答/系统 | `paperflow_qa`、`paperflow_health` |

与 API 对照：18 条 API 路径中，`/usage/summary`、`/llm/preflight` 未暴露为 Dify 工具（系统内部用，合理）；`/tasks/{id}/events` 为 SSE，Dify 工具用轮询封装（`task_status`）。**无缺失业务工具**。

已知约束（来自 `DIFY_CONNECTION_GUIDE.md`）：Dify 在 Docker 内不能用容器内 `localhost` 访问 Windows 主机服务，须用 `host.docker.internal:8600`。

---

## 三、Chatflow DSL 结构审计

文件：`dify/dsl/paperflow_chatflow.yml`（55,344 字节）。只读统计：

| 指标 | 值 |
|---|---|
| mode | `advanced-chat` |
| nodes | 34 |
| edges | 33 |
| question-classifier | 1（**7 类意图**） |
| answer / code / http-request / llm | 7 / 14 / 7 / 4 |

分支覆盖：论文发现、自动处理、任务中心、文献库、问答、论文比较等 7 类意图。任务中心 code 节点已支持 completed `compare` 任务展开 Markdown（Phase 8 新增）。

设计约束（沿用 Phase 3/9）：Dify 只负责交互，业务全部走 PaperFlow API；Dify 原生**不支持传统多页后台**，"页面"只能实现为对话分支 + 结构化卡片。

---

## 四、前端能力缺口（源码逐项核对）

### 1. 搜索参数提取不全
`paperflow_chatflow.yml:500-503` 的 code 节点 prompt 仅要求提取：
```
{"query":"检索主题","year_start":...,"year_end":...,"limit":...}
```
未覆盖 `authors / venue / sources`。而 `SearchRequest`（`app/api/schemas.py`）支持更多字段 → **用户想按作者/期刊/数据源筛选时无法表达**。

### 2. 文献库筛选不全
`paperflow_chatflow.yml:961-962` 仅提取 `keyword / category / year`，未覆盖作者筛选；`/papers` 结果卡片也未突出标签与"重新分析/分类"操作提示。

### 3. QA 无模型选择
`QaRequest`（`app/api/schemas.py:103-108`）字段为 `question / paper_id / top_k`，无 `model_config_id`。用户无法在问答时指定使用哪个模型配置。

### 4. 无模型设置入口
Dify Chatflow 无"模型设置"意图分支，OpenAPI 也无 `/models/*` 工具 → 用户无法自助配置云端模型。

### 5. 任务中心可增强
Phase 6 已具备生命周期字段、阶段、成功/失败数、错误、SSE；Dify 分支可补展示这些字段（当前 code 节点只做基础渲染）。

---

## 五、增量改造清单（不重建，做加法）

| 页面/入口 | 当前实现 | 增量动作 |
|---|---|---|
| Dashboard | 无 | 新分支：并行调 papers/tasks/models/effective → 卡片 |
| Paper Discovery | 有分支，参数不全 | code 节点补 authors/venue/sources/limit 提取 + 批量选择提示 |
| Task Center | 有分支 | 补成功/失败数、耗时、错误、阶段展示 |
| My Library | 有分支 | 补作者筛选、标签、重新分析/分类提示 |
| AI Assistant | 有问答分支 | `/qa` 加 `model_config_id`（可选）+ 引用卡片 |
| Model Settings | 无 | 新意图分支（引导表单 + 工具调用 + 掩码展示 + 子命令） |

OpenAPI 工具预计 +10（models CRUD/test/bindings/effective/embedding）；Chatflow 节点预计 34 → ~44。所有新增 code 节点须做离线渲染验证。

---

## 六、两种前端形态的决策点（待用户确认）

1. **Dify 对话分支 + 表单**（受 Dify 能力限制，"设置页"是聊天里的引导表单）——改动小、与现有资产一致。
2. **另建轻量本地 Web 管理页 `admin.html`**（直接调 API，不走 Dify）——真正多页后台，适合复杂配置，但需新增前端文件与鉴权处理。

建议：先按 Dify 分支实现；如用户更想要真页面，再补 `admin.html`。

---

## 七、安全提示

- Dify 会话变量/普通变量可能随会话与日志暴露，**不能存云模型 API Key**。凭证只存 PaperFlow 后端（DPAPI/Fernet），Dify 仅在"新增配置"时一次透传，之后只用 config_id。
- Dify 工具调用 PaperFlow 仍需 `PAPERFLOW_API_KEY`（服务端配置，不落入对话变量）。
- 删除配置、批量下载等破坏性操作须二次确认。

---

## 八、结论

Dify 资产结构完整、工具覆盖业务接口，但**未真机验证**是本阶段硬约束。前端完善重点是补参数提取字段、加模型设置分支、QA 支持模型选择；是否做独立 Web 管理页需用户决策。所有改造应保持"增量、不重建"，并严格避免 Dify 侧持久化 Key。
