# API_LATENCY_REPORT.md — API 延迟报告（Phase 7）

- 服务：`uvicorn app.api.main:app --host 127.0.0.1 --port 8600`（单进程常驻）
- 方法：`curl -w time_total`，每端点 5 次；下表为**中位数（第 3 快）与最快值**
- 机器状态：Ollama 双模型已驻留（keep_alive 60m）；采样脚本并行运行（轻微负载）
- 原始数据：本报告表格为当次实测输出；服务日志 `data/api/logs/events.jsonl`（含每请求耗时）

---

## 一、同步接口延迟

| 端点 | 中位数 | 最快 | 说明 |
|---|---|---|---|
| `GET /api/v1/health` | **49ms** | 38ms | 含 Ollama `/api/tags` 探测（3s 超时上限） |
| `GET /api/v1/papers?page=1&page_size=20` | **36ms** | 32ms | 3 篇规模；全表 + Python 分页 |
| `GET /api/v1/papers/{id}` | **230ms** | 218ms | **热点**：详情聚合（元数据+分析行+分类+标签+下载记录+文件状态），多次独立 SQL |
| `GET /api/v1/tasks?limit=10` | **19ms** | 16ms | 任务库（SQLite，11 条） |
| `GET /api/v1/tasks/{id}` | **14ms** | 13ms | 含生命周期字段与阶段标签计算 |
| `POST /api/v1/search`（未命中缓存） | **1.11s** | 0.77s | OpenAlex 单源；外部网络主导 |
| `POST /api/v1/search`（命中缓存） | **12–17ms** | 11.7ms | 0 外部请求；API 层开销 ~12ms |
| `POST /api/v1/qa`（首次） | **6.36s** | — | 翻译 + 检索 + 生成（2 次 LLM） |
| `POST /api/v1/qa`（同问题第二次） | **3.95s** | — | 翻译缓存命中（-38%） |

## 二、异步任务接口（提交即返回）

| 端点 | 行为 | 实测 |
|---|---|---|
| `POST /pipeline` | 202 风格：返回 `task_id` | 响应 ~10–20ms（不等待执行）；端到端 85.0s 后台完成 |
| `POST /papers/{id}/analyze` | 同上 | 提交 <20ms；执行 62.3s |
| `POST /papers/{id}/reclassify` | 同上；缓存命中时秒级完成 | 提交 <20ms；缓存任务 ~0.5s |
| `GET /tasks/{id}/events`（SSE） | 首事件即返回当前状态 | 设计轮询 0.5s；实测首个 `status` 事件在连接建立后立即推送（<100ms），后续按间隔 |

## 三、错误路径延迟（统一信封，均 <20ms）

| 场景 | HTTP | 实测 |
|---|---|---|
| 参数校验失败（空 query） | 422 | 8–12ms |
| 论文不存在 | 404 | 9–14ms |
| 任务不存在 | 404 | 8–12ms |
| 非法开关组合（auto_analyze=true + auto_classify=false） | 422 | 9–13ms |

## 四、延迟结构与结论

1. **快接口全部 <250ms**，其中 `paper_detail` 230ms 是唯一值得优化的热点
   （建议：一次 JOIN 查询替代 5 次独立查询；当前 3 篇规模无感，千篇级会线性放大）。
2. **搜索缓存把重复查询从 1.11s 压到 12–17ms**（API 层），是 Dify 会话体验的关键。
3. **QA 6.36s → 3.95s（同问题）**：翻译缓存生效；剩余为答案生成（~3–4s）。
4. **长任务全部异步**：提交 <20ms，执行期间 API 不阻塞；SSE/轮询均可实时看到阶段。
5. **API 层固定开销 ~10–20ms**（中间件 + 序列化 + 单例查找），相对模型耗时占比 <1%。

## 五、超时与限流配置（当前生效值）

| 配置 | 值 | 来源 |
|---|---|---|
| 搜索同步超时 | 90s | `PAPERFLOW_API_SEARCH_TIMEOUT` |
| QA 客户端超时 | 180s | `PAPERFLOW_API_QA_TIMEOUT` |
| 任务队列上限 | 20（超出 429） | `PAPERFLOW_API_TASK_QUEUE_MAX` |
| 任务并发 | 2 worker | `PAPERFLOW_API_TASK_WORKERS` |
| SSE 推送间隔 | 0.5s（可调 0.2–5s） | `/tasks/{id}/events?interval=` |

## 六、无法测量项

| 项 | 原因 | 后续方法 |
|---|---|---|
| Dify 侧端到端 UI 延迟 | 本机无 Dify 实例 | 部署后浏览器 Performance/Playwright 记录 |
| 并发用户下的 P95/P99 | 单用户设计，未压测 | locust 并发 2/5/10，记录排队时间与 429 比例 |
| QA 首 token（TTFT） | 接口非流式 | 新增 SSE 流式问答后测首 chunk |
