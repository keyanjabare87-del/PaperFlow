# TBD-01 端到端验证：进程崩溃后的 checkpoint 回放

**结论**：**PASS**（真实检索 + 真实下载 + 真实 Qwen3:4B 分析 + `os._exit` 崩溃 + 同 thread_id 恢复）
**执行时间**：2026-12-04 18:44
**验证脚本**：`tools/verify_resume_e2e.py`
**原始数据**：`reports/acceptance/resume-e2e/phase-crash.json`、`phase-resume.json`

---

## 1. 要回答的问题

契约测试（`tests/test_task_resume.py`）只能证明"任务管理层把 `thread_id` 传对了"。
它不能回答：**进程死掉之后，LangGraph 会不会从头再跑一遍？**

本验证用两个独立进程回答这个问题：

| 进程 | 做什么 |
|---|---|
| `--phase crash` | 真实检索 → 真实下载 → 真实 LLM 结构化分析；在 `classify_papers` 节点入口 `os._exit(9)`（模拟被杀，不给 `finally` / 异常处理任何机会） |
| `--phase resume` | 重新构造服务与图，用**同一 `thread_id`** `graph.invoke(None)`，记录恢复前后 `next` 与各节点调用次数 |

隔离：registry / PDF / parsed / Chroma / checkpoint 全部在 `reports/acceptance/resume-e2e/`，
不触碰生产库与生产向量库（实测生产 Chroma 条目数 527 前后一致）。

## 2. 节点调用次数（核心证据）

| 节点 | 崩溃进程 | 恢复进程 | 判定 |
|---|---|---|---|
| `parse_query` | 1 | **0** | ✅ 未重跑 |
| `search_papers` | 1 | **0** | ✅ 未重跑 |
| `download_papers` | 1 | **0** | ✅ 未重跑 |
| `analyze_papers` | 1 | **0** | ✅ 未重跑 |
| `classify_papers` | 1（进入即崩溃） | **1** | ✅ 从断点继续 |
| `save_to_library` | 0 | 1 | 正常收尾 |
| `generate_summary` | 0 | 1 | 正常收尾 |

**为什么这能证明"从断点继续"而不是"重跑一遍"**：恢复进程是一个全新的 Python 进程，
如果 checkpoint 没有生效，`parse_query` 与 `search_papers` 的计数必然 ≥1。实测为 **0**，
说明图直接从 `classify_papers` 开始执行。

## 3. 状态与结果

| 项 | 崩溃进程 | 恢复进程 |
|---|---|---|
| 恢复前 `next` | — | `['classify_papers']` |
| 恢复后 `next` | — | `[]` |
| 候选 / 下载 / 分析 | 3 / 1 / 1 | 3 / 1 / 1（来自 checkpoint） |
| 分类 / 入库 | — | 1 / 1 |
| 耗时 | 45.7s | **9.9s** |
| 执行总结 | （未生成） | 候选 3｜下载 1｜分析 1｜入库 1 |
| 阶段状态 | parse/search/download/analyze = ok | 全部 7 个阶段 = ok |

恢复耗时 9.9s vs 全流程 45.7s，从侧面印证没有重跑检索/下载/分析（分析单步就要数十秒）。

## 4. 这次验证发现了什么

1. **checkpoint 是耐久的**：`os._exit` 后 SQLite WAL 仍能恢复出完整状态
   （`next=['classify_papers']`，前 4 个阶段的产物都在）。
2. **节点副作用没有重复**：恢复进程没有重新下载 PDF、没有重新调用分析模型。
3. **一个真实缺陷（已修）**：验证过程中发现，8 线程并发首次初始化同一个库时，
   `PRAGMA journal_mode=WAL` 会返回 `attempt to write a readonly database`。
   已在 `app/core/schema_guard.py` 增加 `serialized_init` 并接入 4 个 store，
   回归测试见 `tests/test_schema_concurrency.py`（详见 `reports/CONCURRENCY_STRESS.md`）。

## 5. 边界（诚实说明）

| 项 | 说明 |
|---|---|
| 崩溃方式 | **注入式**（`os._exit(9)`），不是真实断电/蓝屏/OOM kill。二者对 checkpoint 的语义相同（已提交的 superstep 落盘），但断电还涉及磁盘缓存，未验证 |
| 外网依赖 | 检索/下载走真实网络，具体论文与数量随当时结果变化；本验证只关心"节点是否重跑" |
| 人工确认分支 | 本次用 `require_review=False`；`interrupt` + `Command(resume=...)` 的人工确认路径由 `run_workflow.py` 既有逻辑覆盖，未在本脚本中重复验证 |
| API 层 | 验证的是 graph + checkpointer；`TaskManager.resume` 的契约由 `tests/test_task_resume.py` 覆盖，两者合起来构成完整链路 |

## 6. 复现

```bash
D:/anaconda3/envs/local-agent/python.exe tools/verify_resume_e2e.py \
  --workdir reports/acceptance/resume-e2e \
  --thread-id e2e-resume-004
```

前置条件：Ollama 已启动且 `qwen3:4b` 可用、网络可访问 arXiv。全程约 1 分钟。
