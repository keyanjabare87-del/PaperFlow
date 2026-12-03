# PERFORMANCE_BENCHMARK.md — PaperFlow 完整性能基准（Phase 7）

- 测试日期：2026-12-03
- 原则：**所有数字来自本机真实测量**；无法测量的项明确标注原因与后续方法，不编造百分比。
- 原始数据：`data/eval/phase7/`（scenarios.json / d_resources.jsonl / quality_gate.json / gate 日志）、
  `data/eval/phase4/`（baseline.json / optimized.json / accuracy_gate.json）、`data/api/usage.jsonl`
- 测量工具：`tools/bench_phase7.py`（A/B/C/E）、`tools/sample_resources.py`（D 资源采样）、
  `curl -w time_total`（API 延迟）、`ollama ps` / `nvidia-smi`（显存与驻留）

---

## 一、测试环境（实测记录）

| 项 | 值 | 来源 |
|---|---|---|
| CPU | 11th Gen Intel Core i7-11800H @ 2.30GHz（16 逻辑核） | `Get-CimInstance Win32_Processor` |
| GPU | NVIDIA GeForce RTX 3060 Laptop GPU | `nvidia-smi` |
| 显存 | **6144 MiB**（驱动 610.62） | `nvidia-smi` |
| RAM | 15.8 GB 总量 | psutil |
| 操作系统 | Windows 10.0.26300 | platform |
| Python | 3.11.18（conda `local-agent`） | `sys.version` |
| Ollama | 0.40.19 | `ollama --version` |
| 生成模型 | `qwen3:4b`（ID `359d7dd4bcda`，2.5GB 文件） | `ollama list` |
| Embedding 模型 | `nomic-embed-text:latest`（ID `0a109f422b47`，274MB） | `ollama list` |
| Chroma | 1.5.9 | `chromadb.__version__` |
| SQLite | 3.54.1；`journal_mode=WAL`，page_size 4096，连接 busy_timeout 15000ms | PRAGMA 实测 |
| Dify | **本机未部署**（无 Docker/Dify 实例）。集成以 DSL/OpenAPI 资产 + API 冒烟验证；部署方式为官方 Docker Compose（`dify/README.md` §1）。Dify 端到端 UI 延迟**未测量**（见 §六） | 环境探测 |

---

## 二、场景 A：论文搜索

方法：`SearchService` 直调（禁用缓存后计时），每项重复 2–5 次取均值/区间。

| 指标 | 实测 | 备注 |
|---|---|---|
| 单数据源（OpenAlex，limit=5） | **1.55s**（0.96–2.14s，n=2） | 1 次 HTTP 请求，返回 5 篇 |
| 多数据源并行（OpenAlex+Crossref） | **2.01s**（1.06–2.97s，n=2） | 各源 0.72s/0.92s 并行执行；单请求/源 |
| 去重（10 条含 5 组重复） | **1ms** | 输出 5 条，合并 5 组 |
| 缓存命中率（10 次请求 / 5 个唯一查询） | **50%**（5 命中/5 未命中） | 命中 0.02ms，未命中 1.24s（均值） |
| API 请求耗时（`POST /search`） | 未命中 0.77–2.00s；命中 12–17ms | 5 次/组，API 层额外约 10–20ms |

说明：arXiv API 在本环境持续 403、Semantic Scholar 公共池 429——这是外部环境问题，
搜索服务按源隔离失败并回退其余源（场景 D 中 4 源查询 12.4s，含失败源的超时/退避）。

---

## 三、场景 B：论文分析（Attention is All you Need，11 页）

| 指标 | 实测 | 说明 |
|---|---|---|
| PDF 解析（PyMuPDF，含 page_texts 持久化） | 均值 **2.31s**（0.275–4.35s，n=2） | 首次含磁盘写入；热态 0.28s |
| LLM 推理（结构化抽取，16k 上下文） | **61.8s**（usage llm_seconds） | 1 次模型调用 |
| 端到端分析（wall） | **62.26s** | 解析 + 抽取 + 证据核验 + 落库 |
| 输入 Token | **4,777**（16k 字符预算） | usage.input_tokens |
| 输出 Token | **1,058** | usage.output_tokens |
| 模型调用次数 | **1**（无重试） | usage.model_call_count |
| 字段完整度 | 9/10 字段 | 与阶段 8 gold 一致（字段准确率 1.0） |
| 证据核验 | 9/9 通过 | 页码精确率见质量门禁 |

---

## 四、场景 C：论文下载

隔离环境（临时库/目录），真实网络。

| 指标 | 实测 | 说明 |
|---|---|---|
| 单篇下载 | **0.96s**（0.87MB，attempts=1） | 开放获取 PDF 直链 |
| 多篇（3 篇，workers=2） | **4.12s** | 其中 1 篇因已下载被跳过（duplicate），实际新增 2 篇 |
| 成功率 | **100%**（3/3 ok，含跳过 1） | 本批候选均可获取 |
| 重试次数 | **0**（attempts_total=3，每篇 1 次成功） | 未触发重试/退避 |

---

## 五、场景 D：论文自动处理（端到端，API 提交）

查询 "vision language model alignment survey 2025"，limit=1，全流程（检索→下载→解析→分析→分类→入库）。
真实论文：A Survey of State of the Art Large Vision Language Models（22 页）。

| 指标 | 实测 |
|---|---|
| **端到端耗时** | **85.0s** |
| 阶段：理解需求（规则短路） | **0.0s**（0 次模型调用） |
| 阶段：检索（4 源，含失败源退避） | 12.4s |
| 阶段：下载 | 1.4s |
| 阶段：解析+分析 | 58.9s |
| 阶段：分类 | 11.0s |
| 阶段：入库 | 0.2s |
| 阶段：总结 | 0.1s |
| 总 LLM 调用次数 | **2**（分析 1 + 分类 1；意图 0） |
| 输入/输出 Token | 6,356 / 1,179 |
| 总 Embedding 数量 | **0**（流水线入库不建向量，B-03 已知缺口；如实记录） |
| CPU 峰值 | **100%**（采样 81 次，均值 53%） |
| RAM 峰值 | **15,989 MB**（均值 15,265MB；系统总 15.8GB） |
| GPU 显存峰值 | **5,727 / 6,144 MB**（均值 5,539MB） |
| GPU 利用率峰值 | 58%（均值 16%，含解析/等待段） |
| 入库结果 | 成功 1 / 失败 0；需人工复核 1（分类置信度原因） |

---

## 六、场景 E：RAG 问答

问题："多头注意力使用了多少个注意力头？"（限定 Attention 论文，k=6）。

| 指标 | 实测 | 说明 |
|---|---|---|
| 检索耗时 | 冷 1.95s / 热 20–60ms / 缓存命中 0.0ms | 冷包含嵌入模型加载（1.9s）；热态为 Phase 5 实测 |
| LLM 生成耗时 | **6.60s**（2 次调用合计） | 翻译 1 次 + 回答 1 次 |
| 总响应时间（wall） | **7.18s** | 非流式接口 |
| **首字节时间** | **= 总响应（7.18s）** | **无法测 TTFT**：接口为一次性 JSON。后续方法：`generate(stream=true)` 后测首 chunk 时间（需新增流式接口） |
| 引用准确性 | 1/1 citation `verified=true`、`exact=true` | 全量 6 题门禁：引用有效率 1.0、检索召回 1.0 |
| 重复提问（翻译缓存命中） | API 实测 6.36s → **3.95s**（-38%） | 同问题第二次 |

---

## 七、质量门禁（真实 gold 评测，6 题 RAG + 2 篇 parse + 2 篇分类）

| 指标 | 结果 |
|---|---|
| 字段抽取准确率 | **1.0** |
| JSON 结构有效率 | **1.0** |
| 证据页码精确率 | 0.7778 |
| 证据可定位率 | 0.9444 |
| 分类一级准确率 | 1.0 |
| 分类二级准确率 | 0.5（体系缺节点，与优化无关） |
| 多标签合理率 | 1.0 |
| RAG 检索召回率 | **1.0** |
| RAG 引用有效率 | **1.0** |
| RAG 拒答准确率 | **0.5（本次实测）** |

**拒答 0.5 的根因（已定位，非优化回归）**：
问题"作者是如何处理视频输入的？"在 gate 序列中被回答（引用第 11 页 future-work 句
"plan to extend to video"），而**全新 QAService 实例连续 3 次均正确拒答**。
两期证据页完全一致（[1,2,3,6,9,11]），差异来自**中文翻译措辞随模型状态变化**
（"how authors handle video input" vs 另一种译法）→ 检索到的分块组成不同（是否包含
future-work 块）→ 边界问题判定翻转。检索召回、引用有效率均保持 1.0，
与 Phase 4–6 的缓存/优化无因果（缓存键含查询，无跨题污染）。
后续修复方向：对"计划/未来工作"类陈述增加意图一致性检查（超出本阶段范围）。

---

## 八、无法测量项与后续方法（如实声明）

| 项 | 原因 | 后续测量方法 |
|---|---|---|
| Dify 端到端 UI 延迟 | 本机无 Dify 实例 | 部署 Docker 后，用浏览器 DevTools/Playwright 记录提交→首 token→完成 |
| RAG TTFT | 接口非流式 | 新增 `/qa/stream`（SSE），测首 chunk 时间 |
| 优化前 GPU 显存 | Phase 1–3 未采集 GPU 采样 | 无法回溯；后续用 `tools/sample_resources.py` 基线化 |
| 并发吞吐（N 用户） | 单机单用户设计，未做压测 | 部署后用 locust 打任务队列（并发 2/5/10），记录排队与显存 |
| Dify 真实缓存命中率 | 无 Dify 流量 | 上线后从 `usage.jsonl` + 搜索缓存计数器统计 |

---

## 九、关键结论

1. **耗时结构**：端到端 85s 中 LLM 占 ~69s（81%）——分析 58.9s 是绝对瓶颈；
   检索 12.4s（含外部源失败退避）次之；IO/解析 <3s。
2. **搜索缓存**是唯一能"消除"网络耗时的优化：命中 12–17ms（API 层），未命中 0.8–2s。
3. **6GB 显存边界已被实测确认**：qwen3:4b 在 16k 上下文下 5.4GB、21% 溢出 CPU；
   8192 上下文可 100% GPU（3.8GB）但实测更慢（93.8s vs 62.3s，含 prompt cache 混杂），
   **不采纳**（不采用未验证的参数）。
4. **质量未因优化退化**：字段/JSON/分类一级/召回/引用全部保持或优于基线；
   唯一波动是边界拒答案例（根因见 §七）。
