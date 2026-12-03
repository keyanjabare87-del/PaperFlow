# PaperFlow UI × Dify 设计说明（Phase 3 交付）

- 设计原则（对齐需求）：**Dify 只做交互与界面；PaperFlow FastAPI 承担全部业务逻辑。**
  Dify 侧不存在检索规则、下载策略、解析逻辑、分类算法、SQL/向量操作——
  它只做意图路由、参数提取、HTTP 调用与结果渲染。
- 接入方式：HTTP 节点直连 FastAPI（不依赖额外中间件），另有 OpenAPI 工具包供 Agent 模式使用。
- 交付物对应关系：

| 需求条目 | 交付物 |
|---|---|
| Dify 应用配置方案 | 本文 §1 + `dify/README.md` |
| Workflow / Chatflow 设计 | 本文 §2（节点级蓝图）；可导入实现在 `dify/dsl/paperflow_chatflow.yml` |
| API 接入配置 | `dify/paperflow_openapi.yaml`（14 工具）+ 本文 §3 |
| 页面交互说明 | 本文 §4 |
| 各功能入口说明 | 本文 §5 |
| 本地部署与访问方法 | `dify/README.md` §1（本机未装 Dify，已提供 Docker 部署路径） |
| Dify 与 PaperFlow 连接配置 | `dify/README.md` §4（host.docker.internal / API Key / 超时 / 轮询） |

---

## 1. 应用配置方案

| 项 | 决策 | 理由 |
|---|---|---|
| 应用类型 | **Chatflow**（`advanced-chat`）为主，Agent 为备选 | 六大功能入口共用一个会话；Chatflow 的路由/渲染确定性远高于纯 Agent 工具调用（qwen3:4b 的函数调用质量一般，阶段 8 实测过计划性任务会漂移） |
| 模型 | Ollama `qwen3:4b`（意图分类、参数提取；temperature=0） | 与业务后端共用同一 Ollama；Phase 1 实测两模型可同时驻留，无换出 |
| 环境变量 | `PAPERFLOW_API_URL=http://host.docker.internal:8600` | 需求"不硬编码公网地址"；改端口只改一个变量 |
| 鉴权 | `X-API-Key`（可选） | PaperFlow 侧未设 Key 时不校验；设置了则 Dify 侧每节点/工具授权填入 |
| 任务策略 | 长任务一律 `task_id` + 轮询 | Phase 2 已把 pipeline/analyze/download 做成异步任务 |

## 2. Chatflow 设计（节点级蓝图）

```
开始(sys.query)
  └─ 意图分类（question-classifier，6 类）
      ├─① 论文问答        ─ 构造请求(code) ─ POST /qa ─ 渲染(code) ─ 回复
      ├─② 论文发现        ─ LLM 提取参数  ─ 构造请求(code) ─ POST /search      ─ 渲染 ─ 回复
      ├─③ 流水线处理      ─ LLM 提取参数  ─ 构造请求(code) ─ POST /pipeline   ─ 渲染 ─ 回复
      ├─④ 任务中心        ─ 构造路径(code) ─ GET  /tasks[/{id}]              ─ 渲染 ─ 回复
      ├─⑤ 文献库浏览      ─ LLM 提取筛选  ─ 构造路径(code) ─ GET  /papers[...] ─ 渲染 ─ 回复
      └─⑥ 库内重算        ─ LLM 提取动作  ─ 构造路径(code) ─ POST /papers/{id}/{action} ─ 渲染 ─ 回复
```

设计要点（为什么这样做）：

1. **一个路由节点 + 六条并行分支**：question-classifier 是 Dify 原生多分类节点，
   比"LLM 输出 intent 再 if-else 字符串匹配"稳定；6 个类的判定词写在
   `instructions` 里（详见 DSL `node_intent`）。
2. **参数提取与路由分离**：每条分支用独立的小 LLM 提取参数（只输出 JSON），
   随后**必有**一个 Python code 节点做防御性解析（正则截取 `{...}`、字段清洗、
   类型转换、缺省值）——LLM 输出不直接进 HTTP body，杜绝格式类失败。
3. **渲染全部在 code 节点**：HTTP 节点返回的信封 JSON 统一由 code 节点转成
   Markdown（表格/引文列表/错误文案），answer 节点只引用 `{{#code_xxx.result#}}`。
   这样 Dify 界面拿到的就是最终形态，LLM 不参与"转述业务数据"，不会篡改引文与数字。
4. **错误信封优先**：每个渲染节点先判 `success=false`，把 `error_code + message`
   原样展示（如"检索失败（SEARCH_SOURCE_FAILED）：所有检索源均失败"），
   部分源失败（warnings）在成功渲染的头部或尾部提示。
5. **上下文感知**：问答与文献库分支都会先在 code 节点里用正则
   `P-[0-9a-f]{12}` 抽取用户消息里的论文 ID——"详情 P-xxx""重新解析 P-xxx"
   两种表达都覆盖，不需要额外表单。

### 分支明细（与需求的界面规划对应）

| 需求入口 | 分支 | 用户输入 | 展示 |
|---|---|---|---|
| 1. 论文发现 | ② | 主题/年份/数量/来源（自然语言） | 标题、作者、年份、期刊、DOI、被引、OA、来源、PDF 可用性、候选 ID、摘要节选；尾部提示"流水线处理 <主题>" |
| 2. 自动化论文处理 | ③ | 主题 + 三段开关（自然语言） | task_id、状态、预计耗时；提示用任务中心查询 |
| 3. 任务中心 | ④ | "任务进度" / "task-xxx" | 表格：任务 ID/类型/状态/当前阶段/提交时间/耗时/错误信息 |
| 4. 个人文献库 | ⑤⑥ | 关键词/分类/年份；P- ID | 列表（ID/年份/分类/索引状态）；详情（元数据+分析计数+分类路径+三类标签）；"重新解析/重新分类"触发重算任务 |
| 5. 论文问答 | ① | 问题（可带 P- ID） | AI Answer + 依据列表（《标题》第 N 页："原文摘录"）+ 推断计数；证据不足时明确拒答 |

## 3. API 接入配置

- **Chatflow**：HTTP 节点直连，URL 模板 `{{#env.PAPERFLOW_API_URL#}}/api/v1/...`；
  `Content-Type: application/json`；对可重试接口（search/qa）开 1 次重试；
  超时按接口预算（search 90s / qa 180s / 任务查询 30s）。
- **Agent 模式**：导入 `dify/paperflow_openapi.yaml`（14 个工具，含 Phase 3 新增的
  reparse / reclassify），系统提示词见 `dify/README.md` §3 方式 B。
- **安全**：API URL 是本地地址（host.docker.internal:8600），不出公网；
  `PAPERFLOW_API_KEY` 两侧一致即可启用鉴权；错误信封只透出 error_code/message，
  堆栈仅落在 PaperFlow 日志（`data/api_server.log`）。

## 4. 页面交互说明（Chatflow 会话流）

1. 打开应用 → 开场白列出五个入口与示例话术（`features.opening_statement`）；
2. 用户用自然语言发起任一操作；意图分类错误时，用户换措辞即可纠正
   （例如检索被误判成问答时，加一句"搜索论文"）；
3. 长任务交互闭环：提交（立刻返回 task_id）→ 用户随时问"任务 xxx 进度" →
   完成后文献库分支即可看到新论文；
4. 失败恢复闭环：任务中心显示 failed 且 resumable 的 pipeline 任务，
   用户说"恢复任务 task-xxx"即可从断点续跑（PaperFlow checkpoint 机制）；
5. 建议开启 Dify 的 suggested_questions_after_answer（DSL 已启用）引导下一步操作。

## 5. 本地部署与访问（快速路径）

```powershell
# PaperFlow API（宿主机）
cd D:\学习\PapperFlow
D:\anaconda3\envs\local-agent\python.exe -m uvicorn app.api.main:app --host 127.0.0.1 --port 8600

# Dify（Docker Desktop）
git clone https://github.com/langgenius/dify.git --depth 1
cd dify\docker && copy .env.example .env && docker compose up -d
# 浏览器 http://localhost → 注册管理员 → 导入 DSL / 工具（见 dify/README.md §2–3）
# Dify 界面地址：http://localhost ；PaperFlow 接口地址（容器内）：http://host.docker.internal:8600
```

## 6. 质量验证记录（本阶段实际执行）

- `dify/paperflow_openapi.yaml`：YAML 解析通过，14 个 operation 全部唯一且与 Phase 2 端点一致；
- `dify/dsl/paperflow_chatflow.yml`：结构校验通过——30 节点 / 29 边、无重复 ID、
  无悬空引用、6 个分类分支句柄齐全、`{{#env.PAPERFLOW_API_URL#}}` 引用 6 处一致；
- **12 个代码节点的 `main()` 全部用真实 API 响应离线执行：18/18 用例通过**
  （fixtures 存于 `data/eval/dify_fixtures/`：search/qa/tasks/papers 列表/详情/错误信封）；
  其中任务中心渲染直接验证了中断恢复语义：被重启打断的 pipeline 任务显示
  "失败｜服务重启导致任务中断｜耗时 1559s"；
- LLM 提取节点无法离线验证（依赖模型输出），已用防御性 code 节点兜底
  （非法 JSON → 空 query → API 422 → 渲染层转错误提示），并在 Dify 侧保留人工重选模型的步骤。
