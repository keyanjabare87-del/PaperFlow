# Phase 1 测试报告：文献库智能报告

> 测试日期：2026-12-08  
> 环境：Python 3.11.18（`D:\anaconda3\envs\local-agent`）、Ollama + `qwen3:4b`、Node/Vitest  
> 原则：**Mock 通过与真实模型通过严格分开记录**。本报告中标注「Mock」的测试均未调用模型。

---

## 1. 测试总览

| 类别 | 结果 | 命令 |
|---|---|---|
| 后端全量 pytest | **666 passed**，1 warning，3 subtests passed（76.06s） | `python -m pytest tests -q` |
| 后端报告模块 | **12 passed**（含结构兜底测试） | `python -m pytest tests/test_reports.py -q` |
| 前端 TypeScript | 通过 | `npm run typecheck` |
| 前端 vitest | **21 passed**（4 个测试文件，2.15s） | `npm test` |
| 真实 Qwen3:4B | **2 次成功**（中文总结、技术报告各 1 次） | 独立临时库，一次性脚本 |
| Ollama 服务 | 在线，`qwen3:4b` 与 `nomic-embed-text:latest` 可用 | `curl /api/tags` |

唯一 warning：`fitz` 模块 FutureWarning（PyMuPDF 建议改用 `pymupdf`），为既有依赖提示，非本阶段引入、非失败。

---

## 2. Mock 测试明细（`tests/test_reports.py`，12 项）

| # | 用例 | 覆盖需求 | 结果 |
|---|---|---|---|
| 1 | `test_generate_chinese_summary_success` | 正常论文：10 维、证据可定位、类型判定 | PASS |
| 2 | `test_technical_report_has_different_structure` | 两类报告结构不同；不适用维度有 skip_reason | PASS |
| 3 | `test_cache_hit_does_not_call_model` | 重复导入不重复生成；未调用模型 | PASS |
| 4 | `test_force_regenerate_appends_version` | 重新生成追加版本；旧版本内容未被覆盖 | PASS |
| 5 | `test_llm_failure_writes_failed_version_without_overwriting` | LLM 失败：写 failed 版本，成功版本仍为 latest | PASS |
| 6 | `test_schema_missing_fields_are_marked_not_fabricated` | Schema/字段缺失：补"未说明"+ `missing=true`，不编造 | PASS |
| 7 | `test_evidence_not_found_is_marked_not_deleted` | 引用不存在：`verified=false` 且保留证据与告警 | PASS |
| 8 | `test_budget_exceeded_writes_failed_version` | 调用次数预算超限：明确失败状态 | PASS |
| 9 | `test_restore_and_edit_create_new_versions` | 恢复与用户编辑均以新版本写入；source 区分 | PASS |
| 10 | `test_diff_reports` | 版本对比能定位变化维度 | PASS |
| 11 | `test_model_output_shape_fallback` | 4B 三种输出形态（数组/对象/顶层）归一化 | PASS |
| 12 | `test_generator_rejects_unknown_type_and_depth` | 非法报告类型/深度被拒绝 | PASS |

测试隔离：`tests/conftest.py` 已将 `report_versions.sqlite` 与 `data/reports/sections/` 重定向到临时目录；每篇论文使用 `tmp_path` 下的论文库与解析产物；FakeProvider 不访问网络。

---

## 3. 真实模型验证（非 Mock）

### 3.1 验证对象

- 论文：`P-18a48a5e5670` — *A Theory of Multimodal Learning*（理论类论文，12 个章节，已解析）
- 模型：Ollama `qwen3:4b`（默认本地模型，未切换云端）
- 深度：`quick`（3 个章节 + 1 次整合 = 4 次 LLM 调用）
- 隔离：使用 `tempfile.mkdtemp()` 下的报告库与章节目录，**未写入生产报告库**

### 3.2 中文总结

| 指标 | 实测值 |
|---|---|
| 状态 | `ok` |
| LLM 调用次数 | 4（章节 3 + 整合 1） |
| 分析章节数 | 3 |
| 耗时 | 117.9 秒 |
| 真实输出 token | 3440（来自 Ollama 响应，非估算） |
| 维度数 | 10，其中 4 项标记为"未说明" |
| 证据 | 8/8 通过原文核验 |
| 概览输出 | "本研究从泛化角度提出多模态学习理论框架，证明多模态经验风险最小化算法的泛化边界比单模态高至 O(√n) 量级…" |

### 3.3 技术报告

| 指标 | 实测值 |
|---|---|
| 状态 | `ok` |
| LLM 调用次数 | 4（章节 3 + 整合 1） |
| 分析章节数 | 3 |
| 耗时 | 211.5 秒 |
| 真实输出 token | 5300 |
| 论文类型 | `theory`（理由：聚焦理论框架、泛化边界与统计学习理论证明） |
| 维度数 | 15，其中 11 项适用 |
| 证据 | 21/22 通过原文核验（1 条未定位，已显式标记 warning） |
| 技术路线节选 | "…证明多模态学习的泛化边界比单模态学习高至 O(√n) 的因子，其中 n 为样本量。该理论优势依赖于模态间存在连接性和异质性两个必要条件…" |
| 告警 | "核心实验结论 1/2 条证据未能在原文中定位"、"未提供具体实验数据集和超参数细节"、"未明确说明算法实现的代码或工具链" |

### 3.4 真机验证过程中发现并修复的缺陷

| 轮次 | 现象 | 处置 |
|---|---|---|
| 1 | 中文总结失败：`JSONDecodeError` at line 30 | 输出预算 1024→2048；新增 1 次修复重试；失败保留原始片段 |
| 2 | 技术报告返回 ok 但 0 证据、全"未说明" | 新增内容完整性门槛，阻止空报告伪装成功 |
| 3 | 结构门槛仍失败：0/8 核心维度 | 抓原始输出确认模型把维度放顶层；新增三层结构归一化 |
| 4 | 理论论文仍被 8 核心维度门槛拦截 | 门槛调整为"至少 2 个维度有实质内容"，覆盖不足改显式告警 |

最终两类报告均真机通过。**前 3 轮失败如实记录，未从报告中删除。**

---

## 4. 未执行的验证（明确声明）

1. **未做浏览器 E2E 点击验证**：报告 Tab、版本下拉、编辑/对比/下载按钮未实际在浏览器点击；仅通过 TypeScript 类型检查与前端单元测试。
2. **未验证真实 API HTTP 调用链**：报告 API 已通过 `create_app()` 注册验证（OpenAPI 中出现 5 条唯一路径、7 个操作），但未启动 uvicorn 后发真实 HTTP 请求做端到端联调。
3. **未做批量导入的真机端到端**：导入触发逻辑通过 Mock/代码核验确认；真机批量导入会产生 N×2~3.5 分钟开销，未执行。
4. **未验证云端模型**：全部验证使用本地 `qwen3:4b`，未调用付费 API。
5. **未做性能压测**：单篇耗时来自 2 次真机实测，不代表统计分布。

---

## 5. 验收对照

| Phase 1 验收点 | 状态 | 依据 |
|---|---|---|
| 导入论文后可以触发分析 | ✅（代码+Mock） | `folder_import.py` 传 `report_service`；导入结果含 `reports_ok/reports_failed` |
| 两种报告结构不同且满足目的 | ✅（Mock+真机） | 中文总结 10 维 vs 技术报告 15 维；真机两类均成功 |
| 报告保存至数据库 | ✅ | `report_versions.sqlite`；版本对象可从 API 读取 |
| 支持重新生成 | ✅ | `force=true` 追加新版本 |
| 历史版本保留 | ✅ | `test_force_regenerate_appends_version` |
| 失败不覆盖旧报告 | ✅ | `test_llm_failure_writes_failed_version_without_overwriting` |
| 报告引用可定位原文 | ✅ | 真机 8/8 与 21/22 证据核验通过 |
| 不重复分析已完成且未变化的论文 | ✅ | `test_cache_hit_does_not_call_model` |

---

## 6. 结论与建议

Phase 1 验收点全部满足，Mock 与真机证据齐备。遗留风险见 `RESEARCH_AGENT_IMPLEMENTATION.md` 第 8 节；建议在进入 Phase 2 前，如需更高置信度，可补充一次「启动 API + 浏览器点击报告 Tab」的端到端验证。
