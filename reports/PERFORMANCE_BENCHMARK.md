# PERFORMANCE_BENCHMARK.md — 本轮性能实测（阶段 5）

> 测试时间：2026-12-03 18:58–19:05（GMT+8）
> 环境：同一台机器，`D:/anaconda3/envs/local-agent/python.exe`（Python 3.11.18），
> 数据：生产文献库 3 篇论文 / 175 条向量（未复制、未重建）。
> 原则：**只报告本轮实测值**；历史 Phase 7 的数字单独标注来源，不做拼接。

---

## 一、测试方法

| 项 | 方法 |
|---|---|
| `paper_detail` 端到端 | `TestClient` 调用 `GET /api/v1/papers/{id}`，先预热 1 次，再测 15 次/篇 |
| 分块计数微基准 | 同一进程内直接调用两条路径，各 45 次（3 篇 × 15） |
| 向量库构造 | `get_vector_store()` 连续 5 次计时（缓存前/后） |
| Dashboard | 预热 1 次后连续 10 次 |
| 文献库列表 | 连续 10 次 |
| 自动索引 | **隔离副本**（临时 registry.sqlite + 临时 chroma 目录），不触碰生产向量 |

统计口径：P50/P95 用最近秩法；`n` 为有效样本数。

---

## 二、paper_detail：历史热点

### 2.1 端到端（本轮实测）

| 论文 | n | mean | P50 | P95 | min | max |
|---|---|---|---|---|---|---|
| A Survey of SOTA LVLM（P-a629…） | 15 | 88.52ms | 85.56ms | 122.83ms | 52.44ms | 142.06ms |
| GNN Survey（P-de24…） | 15 | 79.55ms | 77.28ms | 101.11ms | 70.25ms | 102.10ms |
| Attention is All you Need（P-d87d…） | 15 | 80.54ms | 79.28ms | 95.85ms | 65.66ms | 96.08ms |

历史基线（Phase 7 `API_LATENCY_REPORT.md`）：**230ms**。
本轮 P50 约 **77–86ms**，但两者不是同一轮 A/B（历史报告的采集脚本、机器负载未完全复现），
因此只作为**方向性对比**；真正的同轮证据见 2.2 的微基准。

### 2.2 分块计数：旧路径 vs 新路径（同轮 A/B，n=45）

| 路径 | mean | P50 | P95 | 说明 |
|---|---|---|---|---|
| 旧：`iter_rows()` 全量扫描 + `PathIndex.resolve` | **112.70ms** | 109.77ms | 143.99ms | 每次详情扫描全部 175 条向量元数据 |
| 新：`count_for_paper()` Chroma `where` 过滤 | **3.84ms** | 3.85ms | 5.97ms | 库内过滤，只返回匹配 id |
| 提升 | **29.4×** | — | — | 同一进程、同一数据、同一轮 |

改动位置：`app/library/vector_index.py::count_for_paper`、
`app/library/library_service.py::detail`。
兼容性：注入的替代向量实现若无 `count_for_paper`，自动回退旧扫描（测试桩仍可用）。

---

## 三、向量库客户端复用

| 场景 | 实测 |
|---|---|
| 改动前：每次 `get_vector_store()` | 冷 117.7ms；热 8.8–10.4ms |
| 改动后：进程级复用 | 冷 117.1ms；热 **0.0ms**（5 次采样均为 0.0） |

影响面：RAG 检索（`app/rag/retriever.py`）与 `paper_detail` 都会调用。
按每查询节省约 9ms 计，属于固定开销消除，不改变检索结果。

---

## 四、自动索引（阶段 6）

隔离副本上对一篇 23 页、此前 `pending` 的论文执行 `ensure_indexed`：

| 指标 | 实测 |
|---|---|
| 切块数 | 185 |
| 新增向量 | 185（复用 0） |
| 耗时 | **6.07s** |
| 第二次调用 | `skipped=true`，`already_indexed`，0 次嵌入 |
| 生产库影响 | 无（registry 状态与向量数均未变化） |

结论：索引耗时由 embedding 主导（约 185 次嵌入）。这是一次性成本；
重复入库不会重复生成（稳定 chunk id + 先查后写）。

---

## 五、其他接口（本轮实测）

| 接口 | n | P50 | P95 | 说明 |
|---|---|---|---|---|
| `GET /api/v1/dashboard`（缓存命中） | 10 | 7.2ms | 9.0ms | 首次 163ms（含 Ollama `/api/tags` 探测） |
| `GET /api/v1/papers?page_size=20` | 10 | 17.3ms | 23.4ms | 3 篇规模 |

Dashboard 采用 3 秒进程内缓存，避免轮询时反复探测 Ollama / 多次聚合 SQL。

---

## 六、本地并发控制

- 新增进程级闸门：`PAPERFLOW_LOCAL_LLM_CONCURRENCY` 默认 **1**，
  队列等待上限 `PAPERFLOW_LOCAL_LLM_QUEUE_TIMEOUT` 默认 600s。
- 单元测试断言：两个线程同时调用时，实际并发峰值为 **1**；排队超时返回
  `RATE_LIMITED` 且 `retryable=false`（不触发重试风暴）。
- 依据：Phase 7 实测 6GB 显存峰值 5727/6144MB，无并发推理余量。
  本轮**未重新测量显存**，也未做并发吞吐压测。

---

## 七、未测量项（明确声明）

| 项 | 状态 |
|---|---|
| LLM 单篇分析耗时（历史 62.3s） | **未测**（本轮未重跑 60s 级 LLM 基准） |
| 端到端 pipeline 85s | **未测** |
| 云端模型延迟/成本 | **未测**（无真实 Key） |
| 并发吞吐 / 峰值显存 | **未测**（只做了单进程串行闸门的功能测试） |
| Embedding 切换后的检索质量 | **未测** |

以上项目不以估算填充；需要时按同一硬件、同一输入、同一参数单独基准。

---

## 八、误差与限制

1. `TestClient` 走的是进程内 ASGI 调用，不含真实网络栈；绝对值会低于 `curl`，
   但相对差异（新旧路径）仍有效。
2. 生产库仅 3 篇论文 / 175 条向量；向量规模增大后，`count_for_paper` 的
   `where` 过滤仍需扫描索引，但不会随论文数线性放大到"全量元数据回传"。
3. Dashboard 的 P50 是缓存命中值；冷启动首次包含 Ollama 探测，约 163ms。
4. 自动索引耗时与 PDF 页数、分块数、embedding 批大小相关；6.07s 仅为该样本。
