# 并发与显存压力验证

**结论**：**PASS**
**执行时间**：2026-12-04 18:46
**脚本**：`tools/stress_concurrency.py`
**原始数据**：`reports/acceptance/concurrency-stress/stress-20261204-184600.json`

---

## 1. 本地推理闸门与显存峰值

| 项 | 结果 |
|---|---|
| 并发请求 | **12**（6 线程 × 2 轮） |
| 闸门上限（`LOCAL_SLOTS`） | 1 |
| **实测最大同时推理** | **1** |
| GPU 峰值 | **5170 / 6144 MiB（84.1%）** |
| 失败请求 | **0** |
| 总耗时 | 24.1s |

单次耗时（含排队）：`[6.23, 7.79, 9.39, 10.96, 12.48, 14.05, 15.74, 17.42, 19.11, 20.76, 22.42, 24.1]`

**怎么读这组数字**：12 个请求的完成时间呈**等差数列**（约每 1.6s 一个），而不是同时
在 3s 左右结束——这就是"排队串行"的直接证据。配合 `max_active=1`，可以确认
`OllamaClient` 与 `ChatOllama` 共享的进程内信号量确实生效。

**显存**：从干净基线（977 MiB）起测，加载 qwen3:4b 后峰值 5170 MiB，距 6144 MiB
还有约 970 MiB 余量。这与代码注释中的历史实测（16k 上下文峰值 5727 MiB）一致：
**8k 上下文下串行推理是安全的，并发推理没有余量**——闸门是正确性要求，不是性能缺陷。

## 2. 并发初始化 store（POT-02 补强）

| 项 | 结果 |
|---|---|
| 线程 × 轮次 | 8 × 3（96 次 `initialize`） |
| 错误 | **0** |
| 表检查 | `papers` / `paper_analysis` / `paper_classification` / `paper_downloads` 全部存在 |
| 耗时 | 0.9s |

### 这次压测发现并修复了一个真实缺陷

**现象**：修复前，同一场景必现 1 次
`sqlite3.OperationalError: attempt to write a readonly database`。

**根因**：`build_services` 每个 pipeline 任务都会构造 4 个 store，首次运行同一个库时
它们会并发执行 DDL。`PRAGMA journal_mode=WAL` 需要短暂的**排他锁**，并发下 SQLite
直接返回 `SQLITE_BUSY` 的变体（"readonly database"），而原来的兜底
`except DatabaseError: conn.execute("PRAGMA journal_mode=DELETE")` 本身也可能失败，
异常最终冒泡成初始化失败。

**影响**：全新部署（库还是空的）时，两个 pipeline 任务同时启动有小概率失败。
库建好之后不会触发（`_schema_ready()` 短路）。

**修复**：
- `app/core/schema_guard.py` 新增 `init_lock(db_path)` / `serialized_init(db_path)`，
  按库路径串行化首次初始化；
- `PaperRegistry` / `AnalysisStore` / `ClassificationStore` / `DownloadManager`
  的 `initialize()` 改为"加锁 → 锁内二次检查 → DDL"；
- WAL 切换的兜底再包一层 `try`：初始化不因日志模式切换失败而中断。

**回归**：`tests/test_schema_concurrency.py`（8 线程 + Barrier 同时冲进 `initialize`）。

## 3. 任务管理器并发提交

| 项 | 结果 |
|---|---|
| 提交 / 接受 / 拒绝 | 8 / 8 / 0 |
| 终态分布 | `{'completed': 8}` |
| 进度行完整（≥2 行） | 是 |
| 队列上限触发（`queue_max=2`） | 4 次（返回 `TASK_QUEUE_FULL`，不是静默排队） |
| 耗时 | 0.8s |

## 4. 判定边界

| 项 | 说明 |
|---|---|
| 闸门范围 | **进程内**。多 worker 部署需要跨进程信号量；代码注释已声明该限制，本次未改 |
| 显存采样 | `nvidia-smi` 0.3s 间隔，可能略低于真实瞬时峰值；但"同时推理数=1"是直接计数，不依赖采样 |
| 未做对照组 | 关闭闸门的并发推理在 6GB 显存下有 OOM 风险，不做破坏性验证 |
| 副作用隔离 | 用量账本与事件日志已重定向到临时目录，不污染生产 `usage.jsonl` / `events.jsonl` |
| 压测规模 | 12 个请求足以验证闸门行为；不是吞吐基准（未测 tokens/s、未做长稳测试） |

## 5. 复现

```bash
# 全量（会加载本地模型，约 30s）
D:/anaconda3/envs/local-agent/python.exe tools/stress_concurrency.py --llm-workers 6 --rounds 2

# 只跑库/任务并发（不占显存）
D:/anaconda3/envs/local-agent/python.exe tools/stress_concurrency.py --skip-llm
```
