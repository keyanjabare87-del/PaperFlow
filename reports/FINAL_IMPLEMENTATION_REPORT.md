# FINAL_IMPLEMENTATION_REPORT — React 前端 + 多模型 + 任务中心 + AI 助手

> 日期：2026-12-03
> 范围：阶段 1–7（阶段 1 已在上一轮完成，本轮从阶段 2 继续）
> 原则：**只把跑通并验证过的功能写成"已完成"**；未测项单独列出，不用"应该可以"代替验证。

---

## 一、总览

| 阶段 | 状态 | 说明 |
|---|---|---|
| 1 React 框架 + API 客户端 | ✅ 已实现 / 已验证 | 上一轮完成；本轮补齐类型、代理覆盖、错误边界 |
| 2 Dashboard + 文献库 + 论文发现 | ✅ 已实现 / 已验证（读路径） | 编辑/删除的后端 Router 有测试，未对生产论文执行写操作 |
| 3 任务中心 + SSE | ✅ 已实现 / 已验证 | SSE 用真实任务验证；取消/恢复只做了单元与接口层验证 |
| 4 多模型后端 | ✅ 已实现 / 部分验证 | 10 家供应商协议层已实现；仅本地 Ollama 做真实生成验证 |
| 5 Model Settings 前端 | ✅ 已实现 / 已验证 | CRUD 全链路走真实 API（临时配置创建后删除） |
| 6 AI 助手 | ✅ 已实现 / 已验证 | RAG 问答、引用、拒答、比较任务均为真实调用 |
| 7 性能与验收 | ✅ 已实现 / 部分测量 | 见 §九；pipeline/分析未重测（破坏性） |

后端测试 **472 passed**；前端 `typecheck` / `build` / `vitest`（9 项）全部通过。

---

## 二、前端架构

- 技术栈：React 18.3 + TypeScript 5.9 + Vite 6.4 + Ant Design 5.29 + React Router 6.30 +
  TanStack Query 5.108 + Axios 1.22 + react-markdown 9（仅助手页使用）。
- 布局：`MainLayout` = 侧栏（可折叠/断点）+ Header（连接状态）+ 内容区；每个页面包 `ErrorBoundary`。
- 数据层：TanStack Query；`staleTime` 按数据性质设置（health 20s、dashboard 10s、列表 15s、
  facets 60s、usage 20s），失败 `retry: 1`，不无限重试。
- 状态呈现：`QueryState` 统一「加载 / 失败 + 重试 / 空」三态，**失败不伪装成空数据**。
- 请求层：`api/client.ts` 统一 Base URL、超时、`X-API-Key`（sessionStorage）、
  错误归一化（`ApiError` 带 `code/status/requestId`）、AbortSignal。
- 主题：AntD `ConfigProvider` + CSS 变量，浅色学术风格、桌面优先、窄屏降级。

### 页面

| 路由 | 页面 | 真实数据来源 |
|---|---|---|
| `/` | 概览 | `GET /dashboard` + `GET /health` + `POST /llm/preflight` |
| `/discovery` | 论文发现 | `POST /search`、`POST /download`、`POST /pipeline` |
| `/library` | 我的文献库 | `GET /papers`、`/papers/facets`、`/papers/{id}`、`PUT`、`DELETE`、`POST /*/reparse|reclassify|reindex` |
| `/tasks` | 任务中心 | `GET /tasks`、`/tasks/{id}`、SSE `/tasks/{id}/events`、cancel、resume |
| `/assistant` | AI 助手 | `POST /qa`、`POST /compare`、`GET /tasks/{id}` |
| `/models` | 模型设置 | `/models` CRUD、`/test`、`/default`、`/tasks/{type}`、`/embedding`、`/usage` |
| `/settings` | 系统设置 | `/health`、`/models/embedding`、访问 Key（sessionStorage） |

---

## 三、页面功能（已实现 / 已验证）

### 3.1 概览
论文总数/索引覆盖率/运行中任务/模型调用 4 个指标来自 `/dashboard`（不是前端拼装）；
索引失败数、分类分布、最近任务、最近入库、失败任务原因均直接展示后端字段。
模型检测按钮触发一次真实 1-token 推理，不在页面加载时自动调用。

### 3.2 论文发现
关键词/作者/年份区间/数据源/数量；结果表展示去重后来源、OA 状态、DOI/arXiv、
引用数、相关度、是否已在库；支持单篇下载、批量下载（二次确认）、一键流水线（篇数/开关）。
检索统计（原始数、去重数、合并组、各源耗时）与失败源告警均来自响应。

### 3.3 我的文献库
服务端分页 + 关键词/作者/分类/年份/索引状态筛选（筛选选项来自 `/papers/facets`）。
详情抽屉含：概览、结构化分析（按字段折叠 + 页码）、分类与标签、原始 JSON。
维护动作：编辑元数据（只提交改动字段）、重新解析、重新分类、重建索引、删除
（默认保留 PDF，勾选才删文件）。所有动作跳转任务中心查看进度。

### 3.4 任务中心
状态分段筛选（含计数）、表格（类型/状态/阶段/消息/耗时/创建时间）、详情抽屉：
生命周期、SSE 实时状态与进度日志、输入参数、结果摘要、取消、恢复。
SSE 断线自动重连 3 次，前端断开不影响后台任务；列表仅在存在未完成任务时 5s 轮询。

### 3.5 模型设置
模型列表（供应商/用途/默认/启用/凭证掩码/连接状态/最近调用）、新增/编辑（Provider 动态字段、
能力差异提示、云端数据外发提示）、连接测试（真实请求 + 延迟）、启停、设默认、删除（二次确认）、
任务级绑定（7 类任务）、embedding 状态与元数据补齐、最近调用（token/耗时/缓存/错误）。

### 3.6 AI 助手
- 问答：可选论文范围、可选模型（默认本地）、Markdown 渲染、停止等待、错误提示；
- 引用：每条事实的论文名/页码/原文 + `exact|normalized` 标记；证据折叠显示 `evidence_id`/score/excerpt；
- 拒答：`answerable=false` 时显示原因，不生成"看似合理"的答案；
- 比较：2–10 篇、可选 LLM 归纳、异步任务轮询、渲染后端 Markdown 报告；
- 会话历史：localStorage（最多 30 条），不写后端、不跨设备（页面已明确说明）。

---

## 四、API 对接（本轮新增/修改）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/papers/facets` | 分类/年份/索引状态清单 |
| PUT | `/api/v1/papers/{id}` | 元数据编辑（`extra=forbid`，同步卫星表） |
| DELETE | `/api/v1/papers/{id}?delete_file=false` | 删除（向量→数据库→可选文件） |
| GET | `/api/v1/papers` | 新增 `index_status`；分页与计数下推 SQL |
| GET | `/api/v1/models` | `stats` 不再返回服务器 `db_path`；供应商目录带能力声明 |
| GET | `/api/v1/models/providers` | 每个供应商附 `capabilities`（streaming/structured/tool_calling/notes） |
| GET | `/api/v1/models/usage` | `totals.by_config` 新增，供"最近调用"按配置聚合 |
| GET | `/api/v1/health` | 不再返回 `task_db` 绝对路径 |
| GET | `/api/v1/dashboard` | 保持既有；前端改为直接消费 |
| GET | `/`、`/library`… | FastAPI 托管 `frontend/dist`（SPA fallback） |

安全收敛：论文详情的 `file.path` / `download.pdf_path` 统一改为文件名；
模型列表的 `db_path` 移除；`/api/*` 未匹配仍返回 JSON 404（不被 SPA 兜底成 HTML）。

---

## 五、多模型与安全

- 供应商：Ollama、OpenAI、DeepSeek、Qwen（百炼兼容模式）、智谱、Moonshot、豆包、
  OpenAI-compatible 自定义、Anthropic、Gemini（共 10 个，4 种协议适配器）。
- 能力声明来自各 Provider 类本身（`provider_capabilities()` 用探针实例读取，不复制声明）：
  - 全部支持 chat；流式 10/10；结构化输出：`json_object`（OpenAI 兼容/Ollama）、
    `json_mime`（Gemini）、`prompt_json`（Anthropic、未声明 JSON 模式的自定义商）；
  - Tool Calling：仅 Anthropic / Gemini 标为 `true`（协议原生），其余标 `false`（未在本项目验证）。
- 凭证：Windows DPAPI（`dpapi` 后端实测），其他环境 Fernet；响应只回 `has_key` / `key_hint`；
  编辑时留空 = 保留，填新值 = 覆盖；删除配置连带清除密文。
- 本地优先：默认 `ollama/qwen3:4b`；`cloud_auto_switch=false`；请求级 `model_config_id`
  仅本次生效，不改变全局；云端模型在 UI 显式提示"论文片段会发送到该供应商"。
- Embedding 与 Chat 解耦：`nomic-embed-text / 768`；集合元数据不一致时提示重建，
  `ensure-metadata` 只写元数据不重建、不清库。

---

## 六、Agent / RAG 集成

没有重写 Agent：问答走既有 `QAService`（检索 → 证据约束生成 → 引用校验），
比较走既有 `Comparer` + `render_comparison`。前端只负责参数、展示与取消等待。
未新增聊天流式接口（后端目前没有流式 QA 端点），因此 UI 是"提交—等待—展示"，
不伪造逐字输出。

---

## 七、数据与迁移

- 未删除任何论文、PDF、向量或任务；
- 未修改 `paper_registry_v2.sqlite` 结构；新增查询只读；
- 模型配置库新增的临时配置已在验证后删除（净变化 0）；
- Chroma 未重建（本轮不需要）；
- 唯一的数据写入是：任务/模型配置的正常 CRUD 与一次真实问答的用量账本记录。

---

## 八、测试结果

| 项 | 命令 | 结果 |
|---|---|---|
| 后端全量 | `python -m pytest tests -q` | **472 passed**, 1 warning（fitz 弃用） |
| 前端类型 | `npm run typecheck` | 0 error（strict） |
| 前端单元 | `npm run test` | 2 文件 / **9 passed**（SSE 帧解析、格式化） |
| 前端构建 | `npm run build` | 3,414 modules，产物见性能报告 §9.6 |
| 页面渲染 | 无头 Chrome 逐页 dump DOM | 7 个页面均渲染真实数据，无错误边界触发 |
| API 冒烟 | 独立 8601 实例 | health/dashboard/facets/papers/tasks/models/usage/embedding/SSE 全部 200 |
| 模型 CRUD | 真实 API 一次完整循环 | 创建→改名→测试(30ms)→设默认→恢复→绑定→解绑→停用→启用→删除 |
| RAG | 真实问答 | 4 个问题；1 次拒答（0.18s），3 次有引用（5.7–153.7s） |
| 检索 | 真实多源 | arXiv 单源 1.2s，去重字段正常，`RICHNESS_FIELDS` 泄漏已修复 |

---

## 九、性能（本轮实测，详见 `reports/PERFORMANCE_BENCHMARK.md` §九）

- `/dashboard`：冷 218.7ms，热 6.7ms（3s 缓存）。
- 文献库列表：3 篇时 19ms（连接开销主导）；5,003 篇合成数据下
  SQL 分页 **18.01ms** vs 全表切片 **60.09ms（3.3×）**。
- 问答：正常 5.7–8.9s；一次 153.7s 异常（同 token、疑重复循环重试，未复现）；拒答 0.18s。
- GPU 峰值 5,774 / 6,144 MiB（空闲 5,739）。
- **未测**：pipeline 端到端、单篇分析、比较耗时、首屏 LCP。

---

## 十、文件变更

### 新增（主要）
`frontend/`（39 个 src 文件：api 8、components 9、pages 8、hooks 2、lib 2、router/layouts/styles 等）
`tests/test_papers_api.py`、`tools/bench_api.py`、`docs/FRONTEND_DEVELOPMENT.md`（重写）、
`reports/benchmark-data/api.json`

### 修改（后端）
`app/api/{main,config,errors,schemas}.py`、`app/api/routers/papers.py`、
`app/api/services/api_service.py`、`app/llm/providers/__init__.py`、`app/llm/usage.py`、
`app/models/service.py`、`data/database/paper_registry.py`、`app/discovery/schemas.py`、
`docs/API_ENDPOINTS.md`、`reports/PERFORMANCE_BENCHMARK.md`

### 删除
沿用上一轮：Dify 资产与 4 份 Dify 文档（已在 `reports/FRONTEND_MIGRATION_CLEANUP.md` 记录）。

---

## 十一、遗留问题

1. **运行中的 8600 是旧进程**：新接口（dashboard/facets/models/papers 写接口）需要重启后端；
   本轮验证在独立 8601 实例完成，未停止用户进程。
2. 论文元数据编辑/删除**没有对生产数据执行**（避免不可逆修改）；Router 用桩测试，
   Service 用临时库测试。需要在真实数据上试用一次再确认。
3. 云端供应商只用 MockTransport/协议测试验证，**没有真实 Key 的端到端生成**。
4. 取消/恢复运行中任务未做真机验证（需要长任务；会写入论文数据）。
5. Ant Design 单块 1.14MB（gzip 357KB），未做路由级懒加载/按需引入。
6. 会话历史仅 localStorage，不跨设备；停止生成只中断 HTTP 等待。
7. 无深色主题/国际化。

---

## 十二、部署

```bash
# 后端（重启后新接口生效）
D:/anaconda3/envs/local-agent/python.exe -m uvicorn app.api.main:app --host 127.0.0.1 --port 8600

# 前端（开发）
cd frontend && npm install && npm run dev     # http://localhost:5173

# 前端（生产，由 FastAPI 同源托管）
cd frontend && npm run build                  # 然后直接访问 http://127.0.0.1:8600/
```

---

## 十三、下一步建议

1. 重启 8600，真实走一遍「编辑元数据 → 重建索引 → 删除（保留 PDF）」，确认写路径；
2. 给任务中心加"按 kind 过滤"和"批量清理历史任务"（后端需新增删除任务接口）；
3. 用真实云端 Key 验证 1–2 家（推荐 DeepSeek + Gemini），核对 token 计费字段；
4. 前端路由级懒加载，把 antd 拆到按需引入，目标首屏 gzip < 200KB；
5. 若要逐字输出，需要后端新增 `/qa/stream`（SSE），前端再接流式渲染——本轮未做，避免伪造。
