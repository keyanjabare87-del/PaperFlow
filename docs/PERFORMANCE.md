# 性能说明

> 完整实测数据：[`reports/PERFORMANCE_BENCHMARK.md`](../reports/PERFORMANCE_BENCHMARK.md)
> 历史基线（Phase 7）：`PERFORMANCE_BENCHMARK.md`、`API_LATENCY_REPORT.md`、
> `RESOURCE_USAGE_REPORT.md`（项目根目录）。

---

## 一、当前结论（本轮实测，2026-12-03）

| 项 | 数值 | 出处 |
|---|---|---|
| `paper_detail` P50 | 77–86ms（3 篇） | 本轮 TestClient，n=15/篇 |
| 分块计数（旧→新） | 112.7ms → 3.84ms（**29.4×**） | 同轮 A/B，n=45 |
| 向量库构造（热） | 9–10ms → **0ms** | 进程级复用 |
| Dashboard（缓存命中） | P50 7.2ms / P95 9.0ms | n=10 |
| 文献库列表 | P50 17.3ms / P95 23.4ms | n=10 |
| 自动索引（23 页 / 185 块） | 6.07s；第二次 0 嵌入 | 隔离副本 |
| LLM 单篇分析 | **未测**（历史 62.3s） | 本轮未重跑 |
| 端到端 pipeline | **未测**（历史 85s） | 本轮未重跑 |

---

## 二、优化点与依据

1. **`paper_detail` 不再全量扫描向量元数据**
   - 旧：`iter_rows()` 拉取全部 175 条 metadata，再逐条按路径归属；
   - 新：`count_for_paper()` 用 Chroma `where` 在库内过滤（paper_id → file_path → 文件名三层回退）；
   - 兼容：替代向量实现无该方法时自动回退旧扫描。

2. **Chroma 客户端复用**
   - 旧：每次 `get_vector_store()` 新建客户端（热 9–10ms）；
   - 新：进程级单例（首次 117ms，后续 0ms）；
   - 影响 RAG 检索与详情查询的固定开销。

3. **Dashboard 聚合缓存**
   - 3 秒 TTL；避免轮询触发 Ollama 探测与多次 SQL；
   - 首次约 163ms（含 `/api/tags`），缓存命中约 7ms。

4. **本地生成串行闸门**
   - `PAPERFLOW_LOCAL_LLM_CONCURRENCY` 默认 1；
   - 目的不是提升吞吐，而是避免 6GB 显存并发 OOM；
   - 排队超时返回明确错误，不触发重试风暴。

5. **自动索引幂等**
   - 稳定 chunk id + 先查后写；重复入库 0 次嵌入；
   - 非破坏：已有分块跳过，不删除旧向量。

---

## 三、如何复现

```bash
# paper_detail 端到端 + 新旧分块计数 A/B
python tools/bench_paper_detail.py --iterations 15

# 索引一致性（只读）
python tools/check_index_consistency.py

# 全量测试
python -m pytest tests -q
```

基准输出写入 `reports/benchmark-data/paper_detail.json`。
测试使用生产库的**只读路径**；自动索引基准在临时副本上执行。

---

## 四、未测量 / 不可比项

- LLM 推理耗时、显存峰值、并发吞吐：本轮未重跑，不能与历史数字直接比较；
- 云端模型延迟与成本：无真实 Key；
- 真实网络下的 API 延迟（TestClient 走进程内 ASGI，绝对值偏低）；
- 大规模语料（当前 3 篇 / 175 向量）下的扩展性。

需要这些数据时，按"同一硬件、同一输入、同一模型、同一参数"单独基准，
不引用估算值。
