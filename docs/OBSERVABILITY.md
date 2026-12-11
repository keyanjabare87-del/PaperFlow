> **历史说明**：本文成文于 Dify 交互阶段。Dify/Docker 方案已废弃并清理；
> 任务状态展示由 React 前端（`frontend/`）承载，后端字段与 SSE 协议保持不变。

# PaperFlow 任务体验与可观测性方案（Phase 6）

覆盖需求：任务生命周期字段 / 真实阶段追踪 / Dify 状态展示与防重复 / 轮询与 SSE / 结构化日志与调用链追踪 / 失败恢复。

---

## 一、任务生命周期（API 实测字段）

`GET /api/v1/tasks/{task_id}` 返回的完整生命周期：

| 字段 | 来源 | 实测样例 |
|---|---|---|
| task_id / task_type / status | TaskStore | `task-7024f7105f15` / `pipeline` / `completed` |
| current_stage | **真实 emit 驱动**（见 §二） | `generate_summary` |
| stage_label_en | 双语标签表 | `Completed (Summary)` |
| progress | 工作流节点 emit（最近 200 行） | `[总结] 报告：data/reports/task-...md` |
| created_at / started_at / completed_at | TaskStore 生命周期 | 07:18:44 → 07:18:57 |
| **duration** | completed_at − started_at（秒） | `13.0` |
| result_summary | 按任务类型提取的稳定摘要 | `{"candidates": 1, "success_count": 0, "failure_count": 0, "needs_review": 0}` |
| error_message | 仅 failed 时填充 | `""` / `"PDF 解析失败：…"` |
| usage（result 内） | Phase 5 账本 | tokens/秒/资源采样 |

`result_summary` 按类型给出**成功数量/失败数量**（pipeline=入库/失败计数，download=ok/failed，
analyze=字段与证据计数），不含长文本——Dify 可直接展示。

**无虚假百分比**：进度只有两种形态——真实阶段键（status/current_stage）与工作流
节点输出的文字行（progress）。没有任何编造的百分比。

## 二、任务阶段（由真实执行驱动）

阶段映射 `_stage_of`（`app/api/services/api_service.py`）把工作流节点的真实 emit
文本映射为阶段键；实测映射表（单测断言，`tests/test_observability.py`）：

| emit 文本（真实输出） | stage | 英文标签 |
|---|---|---|
| `[检索] 开始…` / `[1/6]` / `[2/6]` | search_papers | Searching |
| `[3/6] 去重后…` | **deduplicating** | Deduplicating |
| `[4/6] 条件筛选…` / `[5/6] 排序…` | **filtering** | Filtering |
| `[下载] …` | download_papers | Downloading |
| `[解析] …`（含本地模型抽取） | analyzing | Analyzing |
| `[分类] …` | classify_papers | Classifying |
| `[入库] …` | save_to_library | Saving |
| `[总结] …` | generate_summary | Completed (Summary) |

异步子任务（analyze/reparse/reclassify/download）同样由各自 runner 的真实步骤 emit 阶段。

## 三、防重复提交与任务查询

- **显式幂等**：`POST /pipeline|/download|analyze|reparse|reclassify` 支持
  `Idempotency-Key` 请求头；同键返回原任务（`duplicate=true`）。
  实测：同键两次 reclassify → 同一 task_id。
- **双击防护**：未带键时，同类型+同参数（指纹含全部参数、排除 resume_of）
  且仍在 **60s 窗口内**的 pending/running 任务自动合并。实测：pipeline 提交后
  1s 内重复 POST → `duplicate=true, message="重复请求已合并到既有任务"`。
  （秒级完成的缓存任务重复提交会作为新任务执行——成本为 0 且语义正确。）
- **再次查询**：task_id 永久可查（SQLite 持久化 + 服务重启迁移保数据）。

## 四、轮询与 SSE（§四）

| 机制 | 建议 |
|---|---|
| 短任务（<5s） | 同步接口直接返回（/search、/qa、/papers） |
| 长任务 | 提交拿 task_id → 轮询 `GET /tasks/{id}`，**间隔 3–5s、指数退避至 10s**；`status ∈ {completed,failed,cancelled}` 即停止 |
| SSE（架构支持，已实现） | `GET /api/v1/tasks/{id}/events?interval=0.5`：`status` 事件（状态+双语阶段）、`progress` 事件（增量行）、终态 `done` 事件后连接关闭 |
| Dify Chatflow | HTTP 节点只做提交；Agent 用 task_status 工具轮询；页面直连可用 SSE |

## 五、结构化日志与调用链（§五）

**事件日志**：`data/api/logs/events.jsonl` + stdout（`app/api/observability.log_event`）。

```json
{"ts": "…", "event": "task.completed", "request_id": "req-02d897d1", "task_id": "task-9c42…",
 "task_type": "pipeline", "module": "TaskManager", "operation": "run",
 "duration_s": 13.168, "status": "completed", "error": "", "params_keys": ["limit", "query"]}
```

**调用链串联**（Dify → FastAPI → Service → LangGraph → Ollama）：

1. FastAPI 中间件为每个请求生成 `request_id`（响应头 `X-Request-ID` 回传），
   并输出 `http.request` 事件（方法/路径/状态码/耗时）；
2. 后台任务线程把 `current_task_id` 上下文设为 task_id；
3. Service 层通过 `current_caller` 标签（analysis/classification/qa/comparison/deep_reading/research）；
4. LangGraph 节点 emit → 任务 progress 行（同 task_id）；
5. Ollama 每次推理 → `usage.jsonl`（同 task_id + caller + tokens + 秒数）。

按 `request_id`/`task_id` 任一键即可检索完整链路（`grep task_id data/api/logs/events.jsonl` +
`grep task_id data/api/usage.jsonl`）。

**脱敏**：HTTP 事件只记路径/方法/状态/耗时，**不记查询串与请求体**；
任务事件只记 `params_keys`（键名列表），不记参数值与用户问题原文；
API Key 永不入日志（只在鉴权依赖中比对）。

## 六、失败恢复

| 场景 | 机制 | 入口 |
|---|---|---|
| 服务重启 | 启动时把遗留 pending/running 标为 failed（resumable 保留） | 自动 |
| pipeline 中断 | checkpoint（thread_id=task_id）保留 | `POST /tasks/{id}/resume` 从断点续跑 |
| download 协作取消 | 论文间隙检查取消标志 | `POST /tasks/{id}/cancel` |
| 失败原因可见 | `error_message` + `errors[]`（code/message）+ result_summary | 任务详情/列表/SSE done 事件 |

## 七、验证记录（本阶段实测）

- 生命周期字段：pipeline 任务 completed 后 `duration=13.0s`、`result_summary` 计数齐全（API 实测）；
- 阶段映射：11 条真实 emit → 阶段断言通过（单测）；
- 幂等：同键两次 reclassify → 同 task_id；无键双击 pipeline → 第二次 `duplicate=true`（API 实测）；
- SSE：`status`（双语阶段）+ `progress`（增量行）+ 终态关闭（curl 实测）；
- 结构化日志：`events.jsonl` 中 `http.request`（request_id/status/耗时）与
  `task.started/completed`（task_id/duration）成对出现（实测 grep）；
- 目标测试 11 项 + 受影响模块 389 项全部通过。

## 八、Dify 状态展示方案（已同步资产）

- Chatflow 任务中心渲染节点已升级（`dify/dsl/paperflow_chatflow.yml`）：
  状态+**英文阶段标签**+耗时+成功/失败计数+错误信息，离线渲染样例验证通过；
- 轮询建议（`dify/README.md`）：提交后每 3–5s 查询，指数退避到 10s，终态停止；
  页面直连场景优先用 SSE `/tasks/{id}/events`；
- 防重复：Dify 侧无需改造——API 的幂等键 + 60s 双击合并已兜底。
