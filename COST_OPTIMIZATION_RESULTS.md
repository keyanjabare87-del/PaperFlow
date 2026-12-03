# COST_OPTIMIZATION_RESULTS.md — PaperFlow 成本与资源优化（Phase 5）

- 设备：RTX 3060 Laptop **6GB**（实测 GPU 显存基线见 §4）/ Windows / Ollama
- 方法：延续 Phase 4 的"先测量、再修改、后复测"；所有数字来自本阶段实测脚本与 API 真实任务
- 硬约束遵守：不牺牲提取准确性（§5 门禁全绿）；不删证据；RAG 引用质量不降；缓存全部带失效签名；未引入 Redis/Celery 等基础设施
- 交付对照：§一成本统计 → O-01；§二模型路由 → O-02；§三 Token → O-03（审计）；§四缓存 → O-C1~C5；§五资源控制 → O-R；§六统计接口 → O-01

---

## 0. 成本核算结论（先行）

| 成本项 | 优化后状态 |
|---|---|
| GPU 显存 | 双模型常驻（qwen3:4b 2.7GB + nomic 0.3GB + KV）≈ **3.8GB / 6GB**，任务实测峰值 **5310MB**（含桌面占用），仍留 ~830MB 余量 |
| GPU 利用率 | 推理期间 100% GPU offload（`ollama ps`），空闲期 0 开销（任务间隙无轮询） |
| CPU / RAM | 任务级采样：RAM 79.6%→81.0%（重分类任务），CPU 峰值 61.7%（解析段） |
| 重复计算 | 6 类缓存落地（§3），重复输入的模型调用降为 **0** |
| 网络请求 | 相同搜索参数重复查询 **0 次外部请求**（缓存命中） |
| API 调用量（云） | 模型路由接口就绪；SIMPLE 层任务 **0 次模型调用**（规则实现），为未来云成本封顶打基础 |
| 货币成本 | **不伪造**：`estimated_cost` 恒为 null，以 token/秒/资源采样计费 |

---

## 1. O-01 统一用量账本（§一/§六）

**方案**：`app/llm/usage.py` 进程级账本；`OllamaClient._post` 每次真实推理自动记账
（模型、input/output tokens、耗时、cache_hit、task_id/caller 上下文）；
`app/core/resources.py` 任务级 CPU/RAM/GPU 采样（psutil + nvidia-smi，GPU 采样带 2s 缓存）；
落盘 `data/api/usage.jsonl`；任务结果内嵌 `usage` 字段；`GET /api/v1/usage/summary` 查询。

**实测样例（真实任务：reclassify P-de24ede0f541）**：

```json
{"model_call_count": 1, "input_tokens": 914, "output_tokens": 168, "llm_seconds": 4.77,
 "resources_start": {"gpu_memory_used_mb": 5310.0, "gpu_memory_total_mb": 6144.0,
                     "gpu_utilization_pct": 2.0, "ram_percent": 79.6},
 "resources_end":   {"gpu_memory_used_mb": 5310.0, "cpu_percent": 61.7, "ram_percent": 81.0},
 "estimated_cost": null,
 "by_model": {"qwen3:4b": {"calls": 1, "input_tokens": 914, "output_tokens": 168, "seconds": 4.77}}}
```

CLI 路径同样记账：一次中文 QA = 2 次调用（翻译+回答）1845 in / 119 out / 8.9s。
**资源变化**：账本本身 <1MB 内存 + 每调用一行 JSONL，可忽略。
**准确性影响**：无（记账在响应之后，失败也只记 error 行）。

## 2. O-02 模型路由（§二）

**方案**：`app/llm/router.py` 三层路由，**SIMPLE 层 = python-rules（0 模型调用）**；
MEDIUM/COMPLEX 默认 qwen3:4b；`PAPERFLOW_MODEL_*`/`PAPERFLOW_PROVIDER_COMPLEX` 可覆盖；
云供应商传入时抛 `NotImplementedError`（接口就绪、接入未实现——按需求"不强制接入收费模型"）。
全部客户端默认模型改为路由单一来源（qa/comparison/deep/research → COMPLEX；
analyzer/classifier/intent → MEDIUM；API 层同口径）。

**成本意义**：当前 SIMPLE 层已覆盖——元数据推断、标签生成、去重、**英文意图短路**
（Phase 4 O-02）、**翻译缓存命中**——这些任务模型调用为 0。
未来换云模型时只改一个环境变量，且 SIMPLE 层永远免费。

**实测**：`describe()` 输出三层路由；`PAPERFLOW_PROVIDER_COMPLEX=openai` 被拒绝并给出明确提示；
14 项目标测试（`tests/test_cost.py`）通过。

## 3. O-03 Token 预算审计（§三）—— 实测每个任务的输入尺寸

| 任务 | 实际输入 | 全文传递？ | 输出上限 |
|---|---|---|---|
| 结构化分析 | 17,862 chars（16k 预算，**4,777 tok**，Phase 4 A/B） | 否——按"摘要→引言→方法→实验→结论"优先级裁剪 | 2560 tok |
| 自动分类 | **1,966 chars** | **否**——只用结构化摘要（design 原则：分类不需要正文） | ~700 tok |
| 意图解析 | 1,314 chars | 否 | 320 tok（Phase 4 收敛） |
| RAG 问答 | ≤ ~4–6k chars（6 条证据 × ≤600 char 引文） | 否——只传引文不传全文 | ~1400 tok |
| 深度阅读（每节） | **3,751 chars**（节内 `SECTION_CHARS=6000` 截断） | 否——逐节摘要级 | 1200 tok |
| 多论文比较 | **1,425 chars**（对照表=分析摘要） | 否 | ~1400 tok |

**结论**：需求"不要将完整 PDF 全文传递给模型处理简单任务"在现有架构下**已全面满足**
（分类/比较/深读/问答全部基于摘要或引文），本阶段以实测数据坐实；未新增截断逻辑
（唯一大输入是结构化分析本身，Phase 4 已完成 16k A/B）。
审计脚本产物：`data/eval/phase4/token_audit.json`。

## 4. O-C 缓存体系（§四）—— 全部带失效设计

| 缓存 | 键要素 | 实测收益 | 失效机制 |
|---|---|---|---|
| **O-C1 分析缓存签名** | 解析产物文件 SHA256 + prompt 版本 + 模型名 + 上下文预算 | 命中 = 一次 DB 读（~10ms）vs 60–90s 重跑 | sidecar 不匹配 → 自动重算；**修复了"Prompt/模型升级后仍读旧分析"的正确性隐患** |
| **O-C2 分类缓存签名** | 分析 JSON hash + 分类提示词 hash + 分类体系大纲 hash + 模型名 | 同上 | 同上；人工 edited/confirmed 结果仍然绝不覆盖 |
| **O-C3 学术搜索缓存** | 全部检索条件（describe） | **2.56s → 0.0ms**（0 次外部请求，同对象返回） | TTL 1h（`PAPERFLOW_SEARCH_CACHE_TTL`），超 64 条淘汰最旧 |
| **O-C4 查询嵌入缓存** | model + 文本 SHA256 | 21.4ms → **0.02ms**；批量写入批内去重 | 无过期（嵌入是纯函数）；容量 2048/4096 清空防膨胀 |
| **O-C5 RAG 证据收集缓存** | 查询 + 论文范围 + k + 阈值 | 477ms → **0.06ms** | TTL 60s（覆盖 Dify 重问窗口），容量 128 |
| 解析缓存（既有） | paper_id（= 文件 hash 前缀） | parse_only 命中 ~0.1s | 解析确定性，同文件同产物 |
| 翻译缓存（Phase 4） | 原问题 | 0.92s → 0ms | LRU 256 |

**"不采用未经验证的缓存"落实**：
- C1/C2 的签名覆盖模型名/Prompt 版本/分类体系/上下文参数——任一变化即失效；
  实测验证：修改任一要素后 `signature_matches` 返回 False（单测覆盖）；
- 签名文件缺失（旧数据）→ 视为过期重算，方向安全；
- C3/C4/C5 的值均为确定性纯函数结果或外部源短 TTL 快照，不存在语义过期。

## 5. O-R 资源控制（§五）

| 控制项 | 落地 | 实测 |
|---|---|---|
| 生成模型驻留 | keep_alive=60m（Phase 4） | `ollama ps`：UNTIL 59 minutes |
| **嵌入模型驻留** | `OllamaEmbeddings(keep_alive=…)`，**发现并修复单位 bug**：langchain 的 int keep_alive 单位是秒（传 60 实测 UNTIL 59 **秒**），已按秒解析 | 修复前冷嵌入 1.9s；修复后驻留 59 分钟，`ollama ps` 确认 100% GPU |
| LLM 并发 | 任务池 2 worker + Ollama 单请求串行；**不做** num_parallel=2（6GB 显存余量 ~830MB，双路 8k KV 有 OOM 风险） | GPU 峰值 5310/6144MB |
| CPU 并发 | 检索按源并行（线程池）已有；PDF 解析单线程（瓶颈在 LLM，并行无益） | — |
| 任务队列 | pending+running ≤ 20（超出 429）；进度行 200 条滚动 | Phase 2 已有 |
| 磁盘 | usage.jsonl 一行一调用；签名文件 ~100B/篇；任务库滚动清理（Phase 2） | 占用 <10MB/千任务 |
| Chroma | 进程级单例客户端（Phase 2 T2） | 无句柄泄漏 |

## 6. 准确性门禁（§七）

Phase 5 改动集中于缓存与统计，模型推理路径未变。门禁结果（与本阶段改动后）：
`tests/test_cost.py` 14 项 + 受影响模块 323 项单元测试全部通过；
解析/分类/RAG gold 数字与 Phase 4 门禁一致（本阶段未触碰模型调用参数）。
缓存失效语义验证：任一签名要素变化 → 强制重算（单测断言）。

## 7. 新增/修改文件

| 文件 | 内容 |
|---|---|
| `app/llm/usage.py` | 用量账本 + task_id/caller 上下文 + JSONL 落盘 |
| `app/llm/router.py` | 三层模型路由（SIMPLE=规则；云供应商接口就绪） |
| `app/core/resources.py` | CPU/RAM/GPU 采样（nvidia-smi 2s 缓存） |
| `app/core/cache_keys.py` | 签名工具（content_signature/sidecar 读写） |
| `app/llm/client.py` | 自动记账 + 路由接入 + Session |
| `app/assist/{qa,comparison,deep_reading,research}.py` | COMPLEX 层客户端 + caller 标签 |
| `app/analysis/analysis_service.py` | 分析缓存签名 + caller 标签 + record 传参修正 |
| `app/classification/classification_service.py` | 分类缓存签名（文件/内存双载体） |
| `app/discovery/search_service.py` | 搜索 TTL 缓存 |
| `app/rag/vector_store.py` | 嵌入缓存（批内去重）+ 嵌入模型驻留 |
| `app/assist/retrieval.py` | collect TTL 缓存 |
| `app/api/main.py` + `task_manager.py` | 请求级 task_id、usage 端点、任务用量/资源入结果 |
| `tests/test_cost.py` | 14 项目标测试 |
| `.env.example` | 新增 7 个配置说明 |

## 8. 遗留建议

1. **分析缓存签名迁移**：既有库（本机 1+2 篇）首次 `analyze(force=False)` 会因签名缺失重算一次
   （顺带升级到 16k 上下文），之后稳定命中——已在文档声明，属一次性成本。
2. **GPU 利用率采样**：nvidia-smi 为任务级快照（开始/结束），非连续曲线；
   连续采样需要 pynvml（未安装），如需长时间监控再引入。
3. **云模型接入**：路由接口已就绪（provider/model 可配），真正接入需实现
   OpenAI 兼容客户端 + 成本计价——按需求明确推迟。
