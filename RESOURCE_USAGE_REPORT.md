# RESOURCE_USAGE_REPORT.md — 资源占用报告（Phase 7）

- 全部为本机真实采样；无法回溯的项标注 N/A。
- 采样工具：`tools/sample_resources.py`（psutil + nvidia-smi，1.5s 间隔）
- 采样窗口：Phase 7 场景 D 端到端任务（85s）+ 空闲段，共 81 个样本
- 原始数据：`data/eval/phase7/d_resources.jsonl` / `d_resources_summary.json`

---

## 一、设备上限

| 资源 | 总量 |
|---|---|
| GPU | RTX 3060 Laptop，**6,144 MiB** 显存 |
| RAM | 15.8 GB |
| CPU | i7-11800H，16 逻辑核 |

## 二、场景 D 采样结果（含任务 + 空闲）

| 指标 | 最小 | 平均 | 峰值 |
|---|---|---|---|
| GPU 显存占用 | 5,488 MB | 5,539 MB | **5,727 MB / 6,144 MB（93%）** |
| GPU 利用率 | — | 16% | **58%** |
| RAM 占用 | 15,104 MB | 15,265 MB | **15,989 MB（~101% 物理内存，含系统缓存）** |
| CPU 使用率 | — | 53% | **100%** |

说明：
- GPU 显存高位的构成（`ollama ps` 实测）：qwen3:4b 加载后 5.4GB（16k 上下文，**21% 溢出到 CPU**）
  + nomic 335MB（100% GPU）+ 桌面/其他进程。**6GB 卡上 qwen3:4b 无法全量驻留 GPU**。
- GPU 利用率峰值仅 58%：任务包含检索/下载/解析等 CPU 段，GPU 空闲；纯生成阶段才会打满。
- RAM 接近物理上限：Windows 内存压缩/缓存占比较高，未出现换页导致的失败（任务 completed）。

## 三、模型驻留状态（`ollama ps` 实测）

```
NAME                 SIZE     PROCESSOR        CONTEXT   UNTIL
qwen3:4b             5.4 GB   21%/79% CPU/GPU  16384     58 minutes from now
nomic-embed-text     335 MB   100% GPU         2048      58 minutes from now
```

- keep_alive=60m 生效（两个模型均驻留，UNTIL 约 58 分钟）。
- **重要发现**：16k 上下文下 qwen3:4b 的 KV 使总占用达 5.4GB，超出 6GB 卡的可用余量，
  21% 层被放到 CPU。这是分析 ~60s 的硬件根因之一。
- 对照实验（Phase 7 实测）：`num_ctx=8192` 时模型 3.8GB、**100% GPU**，但分析耗时
  **93.8s**（热态）vs 16k 的 62.3s——更慢（含 prompt cache 混杂），**不采纳**。
  结论：当前硬件下"全 GPU 但更小上下文"并未带来净收益，保持默认。

## 四、按任务类型的资源快照（Phase 5 账本实测）

| 任务 | GPU 显存（起→止） | RAM | CPU |
|---|---|---|---|
| reclassify（单篇分类，1 次 LLM） | 5,310 → 5,310 MB | 79.6% → 81.0% | 峰值 61.7% |
| pipeline（22 页综述，2 次 LLM） | 5,515 → 5,638 MB | 15.3GB 均值 | 峰值 100% |
| 采样器全程（81 样本） | 峰值 5,727MB | 峰值 15,989MB | 峰值 100% |

## 五、磁盘占用（实测）

| 目录 | 大小 |
|---|---|
| `data/papers`（PDF） | 4.3 MB（3 篇） |
| `data/chroma`（向量库） | 2.7 MB（175 条向量） |
| `data/parsed`（解析 JSON + 签名） | 0.4 MB |
| `data/database`（SQLite） | 0.7 MB |
| `data/api`（任务库 + 日志 + 账本） | 0.1 MB |
| `data/reports` / `data/candidates` | 0.0 / 0.1 MB |

**合计 <10MB**（不含模型权重与 PDF 增量）。单篇论文增量：PDF 0.9–2.2MB +
解析 JSON 0.3–0.6MB + 向量 ~0.5MB。

## 六、资源限制与余量评估（6GB 卡）

| 约束 | 现状 | 余量 |
|---|---|---|
| 显存 | 峰值 5,727/6,144MB | **~417MB**（紧张） |
| 并发 LLM | 1（Ollama 单请求串行） | 无法提升（双路 KV 必 OOM） |
| 任务并发 | 2 worker（GPU 段串行） | CPU 段可并行，GPU 段排队 |
| RAM | 峰值 15.99/15.8GB | 接近上限；长时间批量任务建议关闭浏览器等 |

**结论**：当前配置在 6GB 卡上处于"能跑但无并发余量"状态；任何并行化（深读并行、
双任务同时推理）都会触发 OOM 或严重换页。若需吞吐，唯一可行路径是升级显存或换更小模型
（后者有准确性风险，已否决）。

## 七、无法测量项

| 项 | 原因 | 后续方法 |
|---|---|---|
| 优化前 GPU 基线 | Phase 1–3 未采集 | 无法回溯；后续改动前后都用本采样器 |
| 长时间稳定性（>1h） | 本阶段未做长跑 | 连续跑 20 篇流水线，采样 1h，观察显存泄漏/碎片 |
| Dify 容器资源 | 未部署 Dify | 部署后 `docker stats` + 本采样器并列 |
