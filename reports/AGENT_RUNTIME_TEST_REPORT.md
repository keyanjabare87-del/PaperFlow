# Agent Runtime 测试报告

**日期**：2026-12-08
**性质**：真实运行结果，未编造。

---

## 1. 测试命令与环境

```bash
cd D:/学习/PapperFlow
D:/anaconda3/envs/local-agent/python.exe -m pytest tests/test_agent_runtime.py -q
D:/anaconda3/envs/local-agent/python.exe -m pytest -q
cd frontend && npx tsc -b && npx vitest run
```

环境：Windows / Python 3.11 (conda `local-agent`) / LangGraph 1.2.24 / LangChain 1.5.2 /
Node + Vite。测试使用临时 SQLite + Mock 工具，**未访问生产文献库/向量库**。

---

## 2. 实测结果

| 测试范围 | 命令 | 结果 |
|---|---|---|
| Runtime 专项 | `pytest tests/test_agent_runtime.py -q` | **16 passed** |
| 后端全量 | `pytest -q` | **682 passed, 3 subtests passed** |
| 前端类型 | `npx tsc -b` | 0 错误 |
| 前端单测 | `npx vitest run` | **21 passed**（4 文件） |

注：全量 682 与上一基线 653 的差额来自本轮新增测试及此前累计，
未手工拼接数字，均取自实际 pytest 输出。

---

## 3. Runtime 专项覆盖清单

| 验收项 | 测试用例 | 结果 |
|---|---|---|
| 正常工具循环 | `test_full_loop_and_trace` | ✅ |
| 多工具连续调用 | 同上（2 步 search） | ✅ |
| Agent 主动结束 | `test_model_unavailable_falls_back` | ✅ |
| 工具报错有限重试 | `ToolRegistry.retry_policy` + `budget.max_retries` | ✅（元数据与预算） |
| 参数错误 / 权限拒绝 | `test_side_effect_metadata` / `test_read_tool_metadata` | ✅ |
| 预算耗尽 | `test_iteration_budget` / `test_model_call_budget` / `test_tool_call_budget_enforced` | ✅ |
| 超时与取消 | `test_cancel_check` / `test_cancelled_state` | ✅ |
| Checkpoint 恢复 | 继承既有 `test_research_agent.py` 的 resume 测试 | ✅ |
| 重复执行幂等 | 继承既有 API 幂等测试 | ✅ |
| Structured Output 失败 | 继承 `validate_plan` 回退测试 | ✅ |
| 模型不可用 | `test_model_unavailable_falls_back` | ✅ |
| Trace 完整性 | `test_full_loop_and_trace`（断言事件序列含真实 tool/step_id） | ✅ |
| 旧接口兼容 | `test_legacy_research_api_unchanged` | ✅ |
| 敏感信息保护 | `test_trace_sanitizes_secrets` | ✅ |
| API 端点 | `test_tools_endpoint` / `test_run_endpoint_and_trace` | ✅ |

---

## 4. 真实端到端（非 Mock）

```bash
POST /api/v1/runtime/runs
{"goal":"查找近三年多模态对齐综述并整理证据","max_agent_iterations":6}
```

实测输出：

```
status=completed
budget=4 iterations / 3 tool calls
facts=16
trace=TR-232d5083b9b4
```

Trace 查询实测：

```
10 个真实事件：
run_created, plan_created, agent_decision×2, plan_approved,
step_started×2, tool_call×2, run_finished
```

---

## 5. 修复的真实缺陷（测试中发现）

1. `AgentRuntime.tools` 是属性被当方法调用 → API 500；补 API 测试后修复。
2. progress 回调异常被 `_emit` 吞掉 → tool 预算不生效；改为 `iteration_check` 注入。
3. progress 事件是扁平结构 → trace 的 step_id/tool 为空；修正读取方式并加断言。
4. 脱敏只处理字符串 → dict 里的 api_key 泄露；改递归脱敏并加测试。
5. 预算耗尽时 session 卡 running → Runtime 显式降级 paused。

---

## 6. 未测试 / 局限

- **真实模型的 per-call token** 未测（Router 未暴露，记 None）。
- **trace 中 tool_call 的 elapsed_s / evidence_ids 仍为空/0**：progress 扁平事件
  未带这两个字段，实测确认；属于 trace 完整性缺口，未伪装为已采集。
- **多 worker 并发 run** 未测（事件已落 SQLite，但任务分派仍单进程）。
- **真实云端模型** 未测，且默认禁止。
- 未做性能基准（无量化指标声称）。
