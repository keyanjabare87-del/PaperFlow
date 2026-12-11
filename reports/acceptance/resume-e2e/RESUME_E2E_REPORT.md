# TBD-01 端到端验证：进程崩溃后的 checkpoint 回放

**结论**：**PASS**
**执行时间**：2026-12-04 18:44:37
**工作目录**：`D:\学习\PapperFlow\reports\acceptance\resume-e2e`
**thread_id**：`e2e-resume-004`

## 1. 场景

真实检索 → 真实下载 → 真实 Qwen3:4B 结构化分析 → 在 `classify_papers` 节点入口
`os._exit(9)`（模拟进程被杀），随后用**同一 thread_id** `invoke(None)` 恢复。

## 2. 节点调用次数

| 节点 | 崩溃进程 | 恢复进程 | 判定 |
|---|---|---|---|
| `analyze_papers` | 1 | 0 | ✅ 未重跑 |
| `classify_papers` | 1 | 1 | ✅ 从断点继续 |
| `download_papers` | 1 | 0 | ✅ 未重跑 |
| `generate_summary` | 0 | 1 | — |
| `parse_query` | 1 | 0 | ✅ 未重跑 |
| `save_to_library` | 0 | 1 | — |
| `search_papers` | 1 | 0 | ✅ 未重跑 |

## 3. 状态与结果

| 项 | 崩溃进程 | 恢复进程 |
|---|---|---|
| 恢复前 `next` | — | `['classify_papers']` |
| 恢复后 `next` | — | `[]` |
| 候选 / 下载 / 分析 | 3 / 1 / 1 | 3 / 1 / 1 |
| 分类 / 入库 | — / — | 1 / 1 |
| 耗时（秒） | 45.7 | 9.9 |
| 执行总结 | （未生成） | 候选 3｜下载 1｜分析 1｜入库 1 |

## 4. 判定明细

- ✅ 崩溃前的 4 个节点（parse/search/download/analyze）在恢复进程中没有重跑
- ✅ 未完成的 `classify_papers` 从断点重新执行且只执行一次
- ✅ 恢复后流程正常收尾（save → summary），`next` 为空

## 5. 边界说明

- 崩溃是**注入式**的（`os._exit`），不是真实的断电/OOM kill；但两者对 checkpoint 的
  语义相同：已提交的 superstep 落盘，未完成的节点不落盘。
- 检索/下载依赖外网，结果数量与具体论文由当时的检索结果决定；本验证只关心
  **节点是否重跑**，不关心论文内容。
- 运行数据全部在临时目录（registry / papers / parsed / chroma / checkpoint），
  不触碰生产库与生产向量库。

## 6. 原始数据

- `D:\学习\PapperFlow\reports\acceptance\resume-e2e\phase-crash.json`
- `D:\学习\PapperFlow\reports\acceptance\resume-e2e\phase-resume.json`
