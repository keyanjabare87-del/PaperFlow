# PERFORMANCE_AUDIT.md — 性能与资源现状审计（只读引用，非本次重测）

> **重要声明**：本次审计为只读，未执行任何压测、未启动/停止服务、未重新测量。以下性能数字**全部引用 Phase 7 既有报告**（`PERFORMANCE_BENCHMARK.md`、`API_LATENCY_REPORT.md`、`RESOURCE_USAGE_REPORT.md`、`OPTIMIZATION_RESULTS.md`）中的真机实测结果，并标注来源。本次新增的只读探测仅限：API 路径与缓存签名源码核对、DB/Chroma 只读查询、依赖导入检查。

---

## 一、测试环境（引用 Phase 7 实测，非本次测量）

| 项 | Phase 7 记录值 |
|---|---|
| CPU / RAM | 15.8 GB 总量 RAM（psutil） |
| GPU | 6 GB 显存（NVIDIA，nvidia-smi） |
| Python | conda `local-agent` |
| 生成模型 | `qwen3:4b`（ID `359d7dd4bcda`，2.5GB 文件） |
| Embedding 模型 | `nomic-embed-text:latest`（ID `0a109f422b47`，274MB） |
| SQLite | 3.54.1，`journal_mode=WAL`，page_size 4096，busy_timeout 15000ms |

---

## 二、场景耗时（引用 Phase 7，非本次测量）

| 场景 | 实测值 | 来源 |
|---|---|---|
| A 搜索去重 | 1ms（10 条含 5 组重复） | PERFORMANCE_BENCHMARK |
| A 搜索缓存 | 命中率 50%；命中 0.02ms，未命中均值 1.24s | 同上 |
| A API `/search` | 未命中 0.77–2.00s；命中 12–17ms | 同上 |
| B 单篇分析（11 页） | 62.3s（LLM 主导） | 同上 |
| C 单篇下载 | 0.96s（0.87MB） | 同上 |
| D 端到端 pipeline | 85.0s，其中 LLM ~69s（81%） | 同上 |
| E RAG 检索 | 冷 1.95s / 热 20–60ms / 缓存命中 0.0ms | 同上 |
| E 重复问答 | 6.36s → 3.95s（翻译缓存命中，-38%） | 同上 |

---

## 三、API 延迟（引用 Phase 7 API_LATENCY_REPORT，非本次测量）

| 接口 | P50 / 典型 | 备注 |
|---|---|---|
| `GET /health` | 49ms | 含 Ollama `/api/tags` 探测 |
| `GET /papers` | 36ms | 3 篇规模 |
| `GET /papers/{id}` | **230ms** | **唯一热点**：多次独立 SQL 聚合 |
| `GET /tasks` | 19ms | |
| `GET /tasks/{id}` | 14ms | |
| `POST /search`（缓存命中） | 12–17ms | |
| `POST /qa`（第二次） | 3.95s | |
| 异步任务提交 | <20ms（返回 task_id） | 执行在后台 |
| 错误路径 | 8–14ms | 统一信封 |

---

## 四、资源占用（引用 Phase 7 RESOURCE_USAGE_REPORT，非本次测量）

- CPU 峰值 100%（均值 53%，采样 81 次）。
- RAM 峰值 15,989MB（均值 15,265MB，系统总 15.8GB）。
- GPU 显存峰值 **5,727 / 6,144 MB**（均值 5,539MB）。
- GPU 利用率峰值 58%（均值 16%，含解析/等待段）。
- 上下文实验：`num_ctx=8192` 可 100% GPU（3.8GB）但分析 93.8s，慢于 16k 的 62.3s → **不采纳，保持默认**。

结论：**6GB 显存已触顶，无并发 LLM 推理余量**。多模型接入若上云端，可缓解本地显存压力，但须默认不切换、显式绑定才调用。

---

## 五、缓存与签名现状（本次源码只读核对）

- 分析缓存签名要素（本次核对 `analysis_service.py:544-560`）：`parsed_sha256 + prompt_version + model + context_chars`。
- 分类缓存签名（`classification_service.py:508-515`）：分析 JSON + taxonomy + `model`。
- 搜索 TTL 缓存、翻译缓存、RAG collect 60s TTL 缓存、Embedding 查询/文档缓存 + 批内去重均已实现。
- 缺口：**签名不含 provider/config_id**（见 `MODEL_INTEGRATION_AUDIT.md` §五）；切换多模型时需扩展，否则错误复用。

---

## 六、质量门禁（引用 Phase 7，非本次测量）

- 6 题 RAG + 2 篇 parse + 2 篇分类真实 gold 评测通过。
- RAG 边界拒答存在模型判定波动（"作者如何处理视频输入的？"被回答）；经排查非缓存回归，属模型边界问题；新实例 3/3 正确拒答。
- 优化未牺牲准确性：缓存签名不匹配即重算，宁多算一次不复用过期结果。

---

## 七、对增量开发的性能启示

1. 多模型接入的**默认行为必须保持本地 qwen3:4b**，否则 Phase 7 基准失效、行为不兼容。
2. 云端调用记账须记录 `provider/model/config_id/tokens/耗时/失败原因`；拿不到 usage 记 `unavailable`，不估算（复用 `usage.jsonl`）。
3. 超时与重试：连接 10s / 读 120s（可配）；429/5xx/超时指数退避 ≤2 次。
4. 缓存签名扩展 provider/config_id/prompt 版本；搜索/翻译缓存不动。
5. `paper_detail` 230ms 热点若在增量中触及，可考虑合并 SQL，但本阶段**不修改**。

---

## 八、不可测量项声明

本次未执行压测，以下均**未测量**：多模型/云端调用的延迟与成本、并发吞吐提升、Embedding 切换后的质量变化、Dify 真机端到端耗时。这些需在用户确认实施后、且 Docker/Dify 可用时另行基准。本报告不以估算填充数字。
