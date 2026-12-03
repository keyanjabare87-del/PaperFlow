# OPTIMIZATION_ROADMAP.md — 优化路线图（Phase 1 设计稿，**待确认后执行**）

- 前置：`BOTTLENECK_ANALYSIS.md`（B-xx 编号）、`PERFORMANCE_AUDIT.md`（实测数据）、`API_DESIGN.md`（M0–M4）
- 本文件只规划，不实施。执行顺序：**先 API 化（Dify 前置），再优化**——API 上线后才能拿到真实并发/延迟数据，避免过早优化。
- 约束映射：所有条目不改数据库表结构、不删功能、不重建项目；
  与"删除/替换"相关的条目（R-10/R-11）一律改为"转调/收编"，保留原入口签名。

---

## 0. 总原则

1. **先测后改**：每项优化必须在隔离副本（`data/eval/stage8` 语料）上跑 A/B，指标回退即回滚。
2. **收益分层**：先做"确定收益、低风险"（R1–R3、R8），再做"高收益、需验证"（R4、R5），
   最后做"依赖压测数据"（R6、R7、R9）。
3. **不动业务语义**：涉及模型输出的优化（R4/R5）必须绑定 gold 验收
   （`app/eval/gold.py`：字段关键词命中 + 证据核验率不得下降）。

---

## 1. 分层路线

### Tier 1 — API 化必做项（Dify 前置，与优化无关但顺带消除固定开销）

| 编号 | 内容 | 依据 | 预期收益 | 工作量 |
|---|---|---|---|---|
| T1 | 常驻 FastAPI 进程（DIFY_INTEGRATION_PLAN M0） | 冷启动 import 4–5.5s [实测 B-10] | 每请求 -4~5.5s（子进程模式对比） | 1 天 |
| T2 | ServiceBundle/ChromaVectorIndex/Retriever 按 `(db_path, chroma_dir)` 单例化 | PaperManagementService 129ms/次 [实测 B-08] | 高频轻操作 -129ms/次；对象不堆积 | 0.5 天 |
| T3 | pipeline 自动 reindex（**B-03 功能补全**：save_to_library 成功后调 `LibraryService.reindex`） | nodes 无向量写入 [静态] | 功能闭环；+2–3s/篇（嵌入 97 块 ~1s + PDF 读 ~1s） | 0.5 天 |
| T4 | DELETE 统一走 `LibraryService.delete`（`PaperManagementService.delete_paper` 内部转调，签名不变） | 弱删除留 3 表孤儿 [静态 B-11] | 消除脏数据 | 0.5 天 |

> T3/T4 属于"补全/收编"，不是删除功能；两者都是 Dify 上线的前置质量项。

### Tier 2 — 低风险确定性优化（Phase 2 第一批，合计节省 ≈8–12s/工作流）

| 编号 | 内容 | 根因/证据 | 做法 | 验收 | 预期收益 |
|---|---|---|---|---|---|
| R1 | 意图解析规则短路 | `intent.py:451` 规则已算好但仍调 LLM；5.67s/次 [历史] | 规则能确定 topic+year+limit（`notes` 为空）时跳过 LLM；歧义才调 | 工作流 e2e 指标不变；意图字段与 LLM 版一致（20 条查询对拍） | **-5.7s/工作流**（-7%） |
| R2 | 翻译查询 LRU 缓存 | 每个中文问句无条件翻译 [实测 0.52–3s] | `functools.lru_cache(maxsize=256)` 包 `_translate_query`；命中直接用 | 拒答/召回指标不变 | 重复问 -0.5~3s |
| R3 | 混合问句跳过翻译 | `qa.py:_has_cjk` 粗粒度 | 问句含 ≥3 个连续英文技术词（如 attention/transformer/BERT）时只走英文单路检索 | 6 题 gold：召回/拒答不变 | 中文问 -0.5~2s |
| R4 | `EvidenceRetriever.papers()` 会话级缓存 | 每次 collect 全量 `list_papers`+PathIndex [静态] | Retriever 内缓存 papers+PathIndex，论文增删时失效（注册表写操作打版本号） | health/删除/新增后缓存失效正确 | 每次检索 -5~10ms（并发下更多） |
| R5 | downloader 复用 `requests.Session` | `downloader.py:309` 裸 get [静态] | 实例级 Session（下载线程各自持有） | 下载指标不变 | 每请求 -2~5ms（占比小，顺手做） |
| R6 | Chroma 写入前跳过已存在块 | `_write_vectors` 无条件 add [静态] | 复用 `ChromaVectorIndex.add_chunks` 的查重逻辑（reindex 已这么做） | 重复入库不重嵌入 | 重复导入场景省 1–2s |

### Tier 3 — 高收益、需 gold 验证（Phase 2 第二批）

| 编号 | 内容 | 依据 | 做法 | 验收标准 | 预期收益 |
|---|---|---|---|---|---|
| R7 | 分析上下文 24k→16k 字符（A/B） | prefill 与页数线性相关 [历史 93–102s] | `build_llm_context(max_chars)` 参数化 + CLI/配置默认值切换 | `PARSE_GOLD` 字段 7/7、证据可定位率 ≥94.4%、JSON Schema 2/2 | **分析 -20~25%**（≈-15~25s/篇） |
| R8 | 分析+分类合并为一次 LLM 调用 | 分类输入=分析摘要，现单独 19s [历史] | 扩展 `paper_structured_analysis` prompt 增加 classification 段；`AnalysisService.analyze` 产出后直接调 `ClassificationService.ingest_result`；保留独立分类 CLI（不删） | 分类 L1 2/2、L2 语义对齐、`needs_review` 判定与现行为一致；证据核验不回退 | **-19s/篇**（-23%）；风险：单次输出 JSON 更大，4B 易截断 → 必须调 `num_predict` 并保留独立分类作为回退 |
| R9 | 深度阅读分节并行 | 5 次串行 44.7s [历史] | ThreadPoolExecutor(2~3) 跑 `_read_section`；Ollama 侧需 `OLLAMA_NUM_PARALLEL` 支持并压测 | 事实/推断条数与串行版一致（temperature=0 逐条比对） | 45s→~15–25s（单 GPU 折扣待测） |
| R10 | RAG 答案缓存（证据指纹键） | 同问重复全成本 [静态] | key = sha256(问题+检索到的 evidence ids+页码)；命中直接返回；库变更失效 | 拒答/事实渲染一致 | 重复问 5s→<50ms |

### Tier 4 — 部署/资源层（Phase 2 与 M4 同步）

| 编号 | 内容 | 依据 | 做法 | 风险 |
|---|---|---|---|---|
| R11 | Ollama `OLLAMA_KEEP_ALIVE=-1`（或 ≥30m）+ 压测 `OLLAMA_NUM_PARALLEL` | 首调加载 4.3s/1.45s [实测]；默认 keep_alive 5m | 纯服务端环境变量，不改代码 | 显存占用上升；8GB 卡需实测两模型+Dify 意图模型共存 |
| R12 | SQLite WAL 重验证 | 阶段 2 因受管 FS 移除 [历史] | 在**部署盘**执行 `PRAGMA journal_mode=WAL` 试写；只改 PRAGMA 不改表结构 | 受管 FS 可能仍报错 → 保留回退（关闭 WAL） |
| R13 | 写操作应用层串行队列 | 单写者本质 [静态] | API job 队列已串行；管理写接口也进同一队列 | 无 |
| R14 | `memory.store`/`library_service._connect` 连接关闭修复 | `LibraryService._connect` 裸连接 [静态]（阶段 8 同款 bug 已修 registry） | 改 contextmanager，与 registry 一致 | 无 |

---

## 2. 不做清单（明确排除，避免范围蔓延）

| 提案 | 不做理由 |
|---|---|
| 换更大/量化模型（qwen3:8b、AWQ） | 阶段 8 已证 4B 在字段质量边缘；换模型要重跑全部 gold 与阶段 3–7 结果，收益不确定 |
| 向量库换 Qdrant/Milvus | Chroma 单机够用；迁移会破坏 chunk id/元数据兼容（B-12 两套公式尚未统一） |
| async 重写 service 层 | 185+ 同步调用点，收益集中在 Ollama IO（本地回环，占比极小），风险极高 |
| 多进程并行分析 | 单 Ollama 实例串行推理，并行只加排队；除非部署多实例 |
| 删除 `app/graph`、`app/rag`、`app/memory` 遗留栈 | 用户约束"不删功能"；改为 Phase 3 提案（迁移工具到 v2 后再评估下线） |
| Dify 侧实现业务规则 | 违反"不迁移核心业务逻辑" |

---

## 3. 执行顺序建议（确认后）

```
Phase 2a（API + 质量，~2.5 天）: T1 → T2 → T3 → T4 → R14
Phase 2b（确定性优化，~1 天）  : R1 → R2 → R3 → R4 → R5 → R6
   —— 每项独立提交，跑 374 单测 + eval gold，任何回退即单独回滚
Phase 2c（gold 验证优化，~2 天）: R7（A/B）→ R8（A/B）→ R9（压测）→ R10
Phase 2d（部署层，~0.5 天）    : R11 → R12 → R13（与 DIFY M4 并行）
```

累计预期（全部落地、按单篇全流程）：

```
现状           82s
- R1 意图短路    -5.7s
- R7 上下文16k  -15~25s
- R8 合并调用   -19s
- T3 reindex    +2~3s
─────────────────────
预期           ~35–45s/篇（-45%~55%）
```

RAG 单次问答：8.1s → R2/R3 命中缓存后 4–5s；重复问题 <0.1s。

---

## 4. 每项的回滚方案

| 项 | 回滚方式 |
|---|---|
| T1/T2 | 下线 uvicorn、还原单例装饰器（纯新增文件） |
| T3 | 移除 save_to_library 后的 reindex 调用（一行） |
| T4 | `PaperManagementService.delete_paper` 恢复原实现（保留旧代码在注释/分支） |
| R1 | 恢复 `parse_intent` 无条件调 LLM（一行） |
| R2/R3 | 移除 lru_cache / 条件分支 |
| R7 | `max_chars` 默认值改回 24000 |
| R8 | 分类走独立 CLI/service（保留原路径，合并调用加开关 `PAPERFLOW_MERGE_CLASSIFY=0`） |
| R11/R12 | 还原环境变量 / `journal_mode=DELETE` |

---

## 5. 需要用户确认的决策点

1. **T3**：同意"pipeline 入库后自动 reindex（+2–3s/篇）"作为默认行为吗？
   （替代方案：不自动，Dify 界面提供"建立索引"按钮调 `/papers/{id}/reindex`。）
2. **R8**：合并分析+分类会改变 `paper_analysis` 之外的行为路径（不改表结构），
   接受"合并为默认、独立分类保留为回退"吗？
3. **R11**：`OLLAMA_KEEP_ALIVE=-1` 会让两个模型常驻显存（合计 ~2.8GB 权重 + KV cache），
   本机显存是否允许常驻？
4. **Phase 2 是否现在启动**，还是先只做 T1（API 骨架）供 Dify 联调、优化放联调之后？
