# FINAL_SYSTEM_REPORT.md — PaperFlow 最终系统报告（Phase 7）

- 日期：2026-12-03
- 范围：Phase 1–7（审计 → FastAPI → Dify 资产 → 延迟/成本优化 → 可观测性 → 基准验收）
- 结论先行：**系统可交付使用**（API + Dify 资产 + 任务/日志/缓存齐备），
  400 项测试通过；核心质量指标保持或优于基线；存在 4 项已知边界（见 §五），
  均不影响主链路，且有明确后续路径。

---

## 一、系统构成（最终形态）

```
Dify（Chatflow/Agent，界面与路由；本机未部署，资产已交付）
   │  HTTP + X-API-Key（可选）
   ▼
PaperFlow FastAPI（app/api/，15 个端点，单进程常驻）
   ├─ 同步：search / papers / qa / health / usage
   ├─ 异步任务：pipeline / download / analyze / reparse / reclassify（task_id + SSE）
   └─ 可观测：request_id/task_id 结构化日志 + usage.jsonl 账本
   ▼
业务层（复用，零重写）：SearchService / DownloadService / AnalysisService /
ClassificationService / LibraryService / QAService / LangGraph 8 节点工作流
   ▼
存储与模型：SQLite（WAL）+ Chroma 1.5.9 + Ollama（qwen3:4b + nomic-embed-text）
```

## 二、能力清单（交付物索引）

| 能力 | 交付 | 验证 |
|---|---|---|
| 论文搜索/下载/解析/分析/分类/入库 | 既有 CLI + 全部 API 化 | 场景 A–D 实测 |
| RAG 证据问答（引文+页码） | `POST /qa`，引用核验 1.0 | 场景 E + gold |
| 任务系统（生命周期/阶段/进度/取消/恢复） | `app/api/task_manager.py` | Phase 6 实测 + 400 测试 |
| 防重复提交 | Idempotency-Key + 60s 双击合并 | Phase 6 实测 |
| 结构化日志与调用链 | `app/api/observability.py` + `docs/OBSERVABILITY.md` | events.jsonl 实测 |
| 缓存体系（6 类，带失效签名） | `app/core/cache_keys.py` 等 | Phase 5/7 实测 |
| 模型路由（SIMPLE/MEDIUM/COMPLEX） | `app/llm/router.py` | 14 项测试 |
| 用量/资源账本 | `app/llm/usage.py` + `/usage/summary` | 任务级实测 |
| Dify 资产 | `dify/`（OpenAPI 14 工具 + Chatflow DSL 30 节点 + 部署手册） | 结构校验 + 代码节点离线验证 |
| 报告 | 本文件 + BENCHMARK / OPTIMIZATION / RESOURCE / API_LATENCY | 数据可回溯 |

## 三、性能结论（详见 PERFORMANCE_BENCHMARK.md）

| 维度 | 结果 |
|---|---|
| 端到端（1 篇 22 页综述） | 85.0s；LLM 占 81%（分析 58.9s） |
| 单篇分析 | 62.3s（16k 上下文，1 次调用，4777→1058 tokens） |
| 搜索 | 1.55s 单源 / 2.01s 双源；缓存命中 12–17ms |
| RAG | 7.18s（2 次调用）；重复提问 3.95s |
| API 快接口 | 13–49ms；`paper_detail` 230ms 为唯一热点 |
| 质量 | 字段 1.0 / JSON 1.0 / 分类 L1 1.0 / 召回 1.0 / 引用 1.0 |

## 四、质量检查（需求 §四 九项，逐项实测）

| # | 检查项 | 结果 | 证据/说明 |
|---|---|---|---|
| 1 | 搜索结果质量下降 | **未发现** | 检索/去重/排序算法未改；候选集与 focus 词对齐 LLM 行为。去重无 gold 标注（precision/recall 为 None），无法量化——如实声明 |
| 2 | 论文元数据丢失 | **未发现** | 生产库 3 篇元数据完整；已知 PDF 元数据抽取弱（GNN 论文标题取自 LaTeX 页眉），属阶段 2 既有问题，非本阶段回归 |
| 3 | PDF 解析错误 | **未发现** | 解析 11 页/24 节，JSON 结构 1.0；扫描件路径未变 |
| 4 | 结构化提取质量下降 | **未发现** | 字段 1.0、JSON 1.0；16k A/B 证据精确率 0.778→0.889（提升） |
| 5 | 分类质量下降 | **未发现** | L1 1.0 不变；L2 0.5 为分类体系缺节点（阶段 4 既有） |
| 6 | RAG 引用错误 | **未发现** | 引用有效率 1.0、检索召回 1.0；**拒答 0.5** 为边界案例（future-work 句被当作答案），根因已定位为翻译措辞→分块组成差异，非缓存回归（新实例 3/3 正确拒答） |
| 7 | 数据库不一致 | **SQL 层无异常** | 三库 `integrity_check=ok`、0 孤儿行；**向量层遗留**：79 条无法归属（UNIALIGN 语料残留）+ 43 条重复分块（旧 chunk-id 公式），阶段 6 已知，可用 `--gc-orphans` / `--reindex` 修复 |
| 8 | 任务重复执行 | **未发现** | 11 个任务无重复 ID；幂等键 + 60s 合并生效（实测） |
| 9 | 任务丢失 | **未发现** | 任务持久化 + 重启恢复（11 条全在，4 failed 为主动中断/取消） |

## 五、已知边界（如实声明，均不影响主链路）

1. **B-03 流水线不建向量**：入库后 `index_status=pending`，新论文立即 `/qa` 会拒答。
   修复方案已就绪（`save_to_library` 后调 `LibraryService.reindex`，+2–3s/篇），
   需产品决策（Phase 1 决策点 T3）。
2. **向量层遗留**：79 条孤儿（UNIALIGN 语料残留）+ 43 条重复分块（旧公式）。
   `run_library --gc-orphans` / `--reindex` 可清理；不影响新论文检索。
3. **边界拒答案例**：翻译措辞影响检索分块 → future-work 陈述被误当答案（1/6 题）。
   建议增加"计划/未来工作"意图一致性检查（需改 QA 提示词/校验，另立任务）。
4. **6GB 显存无并发余量**：qwen3:4b@16k 占用 5.4GB、21% 溢出 CPU；
   `num_ctx=8192` 实测更慢（已否决）。任何 LLM 并行都会 OOM。
5. **Dify 未部署**：DSL/OpenAPI 资产经结构校验与代码节点离线验证，
   但真实导入/UI 延迟未测（方法见 BENCHMARK §八）。

## 六、测试与回归

- 全量单测：**400 项通过**（374 既有 + 14 成本/缓存 + 11 可观测性 + 1 新增回归）。
- 真机冒烟：搜索/下载/分析/分类/问答/流水线/任务/SSE/幂等/日志全链路通过。
- 质量门禁：parse/classification/RAG gold 与基线逐项对比（见 §四）。

## 七、下一步建议（按优先级）

| 优先级 | 事项 | 预期收益 | 风险 |
|---|---|---|---|
| P0 | 落地 B-03：pipeline 尾部自动 reindex | 功能闭环（+2–3s/篇） | 低 |
| P0 | 清理遗留向量（gc-orphans + reindex Attention） | 健康检查归零、检索去重 | 低（先备份） |
| P1 | 修 `paper_detail` 230ms（单 JOIN 查询） | 详情接口 -80% | 低 |
| P1 | QA 增加"未来工作/计划"意图校验 | 拒答准确率 0.5→1.0 | 中（改提示词需 gold 验证） |
| P2 | 部署 Dify 并实测 UI 延迟/导入 DSL | 真实体验数据 | 低 |
| P2 | 并发压测（locust）确定 429 阈值 | 容量边界 | 低 |

## 八、最终判断

- **性能**：受限于 6GB 显存与 4B 模型，端到端 85s/篇是当前硬件下的合理值；
  软件侧已消除可消除的等待（意图 5.7s、缓存命中、模型重载），剩余 81% 是模型推理本身。
- **成本**：本地零货币成本；以 token/秒/资源采样计量（不伪造费用），
  SIMPLE 层任务 0 模型调用为未来云化封顶。
- **可靠性**：任务不丢、不重、可恢复、可观测；数据库完整性通过。
- **质量**：核心指标未因优化退化；一处边界拒答与两处数据残留已定位并给出修复路径。
