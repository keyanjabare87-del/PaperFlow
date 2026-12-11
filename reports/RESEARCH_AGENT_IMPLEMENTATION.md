# Phase 1 实施报告：文献库智能报告

> 实施日期：2026-12-08  
> 阶段范围：中文总结 / 技术报告 / 分章节分析 / 证据引用 / 版本管理 / 重新生成 / 定制要求 / 任务状态  
> 前置：`reports/RESEARCH_AGENT_UPGRADE_AUDIT.md`、`reports/FEATURE_IMPLEMENTATION_MAPPING.md`  
> 约束：增量实现，未重建数据库、未清空 Chroma、未重写既有模块。

---

## 1. 交付结论

Phase 1 已完成。两类报告的结构化生成、分章节分析、证据核验、版本化存储、重新生成、定制分析要求与任务化执行均已接通；后端 666 项测试、前端 21 项测试通过，并完成 **2 次真实 Qwen3:4B 生成验证**（中文总结与技术报告各 1 次）。

真机验证过程中发现并修复了 3 个 4B 模型的真实可靠性问题（详见第 6 节），未将 Mock 通过冒充真机通过。

---

## 2. 实际修改文件

### 2.1 新增文件

| 文件 | 用途 |
|---|---|
| `app/reports/__init__.py` | 模块入口与设计说明 |
| `app/reports/schemas.py` | `ChineseSummary`(10 维) / `TechnicalReport`(15 维) / `ReportEvidence` / `ReportVersion` / `ReportOutcome` / `SectionAnalysis` |
| `app/reports/store.py` | 独立 SQLite 版本库；追加式写入、失败不覆盖成功、章节中间结果落盘 |
| `app/reports/generator.py` | 分阶段章节编排器；预算控制、有限重试、结构归一化、证据核验、内容完整性门槛 |
| `app/reports/service.py` | 门面：生成/重生成/历史/恢复/用户编辑/版本对比/批量补跑 |
| `app/api/routers/reports.py` | 7 个报告 API |
| `prompts/report_section_analysis.txt` | 章节级分析 Prompt |
| `prompts/report_chinese_summary.txt` | 中文总结整合 Prompt |
| `prompts/report_technical.txt` | 技术报告整合 Prompt |
| `frontend/src/api/reports.ts` | 报告 API 客户端 |
| `frontend/src/components/ReportPanel.tsx` | 报告展示、定制生成、版本选择、恢复、编辑、对比、Markdown 下载 |
| `tests/test_reports.py` | 12 项 Mock LLM 测试 |

### 2.2 修改文件

| 文件 | 修改内容 | 理由 |
|---|---|---|
| `app/api/main.py` | 注册 `reports.router` | 接入报告 API |
| `app/api/services/api_service.py` | 新增 `self.reports` 单例、`submit_report`、`_run_report`；`_run_import` 传入报告服务；`submit_import` 增加 `generate_reports` 参数 | 生成走既有 TaskManager，复用取消/进度/幂等语义 |
| `app/api/routers/imports.py` | `ImportStartRequest` 增加 `generate_reports` 开关 | 导入后默认自动触发两类报告，可关闭 |
| `app/library/folder_import.py` | 增加 `report_service` / `generate_reports` 参数；入库后生成两类报告；**修复 `getattr(..., "error")` → `error_message`**；返回值增加报告统计 | 导入触发；修复 Phase 0 审计发现的真实缺陷 |
| `frontend/src/api/types.ts` | 追加报告相关类型 | 类型契约与后端一致 |
| `frontend/src/components/PaperDetailDrawer.tsx` | 新增「中文总结」「技术报告」两个 Tab | 文献库内直接查看与操作 |
| `tests/conftest.py` | 将 `report_versions.sqlite` 与章节目录纳入临时隔离 | 全量测试不写生产报告库 |

---

## 3. 新增功能

1. **分阶段章节分析**：解析复用 → 论文类型规则判定 → 章节有界选择（`quick/standard/deep` = 3/6/10 节）→ 逐章 LLM 分析 → 关键内容抽取 → 跨章节整合 → 证据核验 → 完整性检查。
2. **中文总结**：固定 10 维（研究背景/问题/目标/方法/创新点/数据集/实验结果/结论/局限/适用场景），无信息显式写"未说明"并置 `missing=true`。
3. **技术报告**：15 维（8 核心 + 7 条件），按论文类型动态适用；公式以文字解释变量、算法以编号步骤描述；不适用维度写 `skip_reason`。
4. **证据引用**：每条证据含引文、页码、章节、`verified`；核验复用 `analysis_service` 的 NFKC/跨页/剥离页眉规则；**核验失败标记而不删除**。
5. **版本管理**：`report_id / paper_id / report_type / generation_version / source / status / content / evidence / model / prompt_version / user_instruction / focus_sections / template_id / depth / signature / error`。新版本永远 INSERT，失败记录独立保留，`latest()` 只取成功版本。
6. **重新生成与定制**：`force` 强制新版本；`user_instruction` 进入签名与 Prompt；`focus_sections` 指定重点章节；`depth` 控制章节数；`template_id` 预留模板切换。
7. **恢复与用户编辑**：均以新版本追加，`source` 区分 `model / user_edit / restored`，模型原始版本保留。
8. **去重**：签名含解析产物 hash、报告类型、Prompt 版本、模型/配置/Provider、用户指令 hash、重点章节、模板、深度；未变化直接复用，`from_cache=true`。
9. **任务化**：生成走 TaskManager，支持进度、取消、幂等去重；`force` 时禁用幂等合并。
10. **批量补跑**：`POST /reports/generate-pending` 为库中尚无报告的论文批量生成。

---

## 4. 复用的既有能力（未重写）

| 既有模块 | 复用点 |
|---|---|
| `app/analysis/pdf_parser.py` | `parse_pdf`、`ParsedPaper`、章节切分、页码锚点、`[[PAGE n]]` |
| `app/analysis/analysis_service.py` | `normalize_for_match`、`strip_page_furniture`（证据核验规则单一来源） |
| `app/analysis/store.py` | 解析产物缓存，不重复解析 PDF |
| `app/core/cache_keys.py` | `content_signature` / `file_sha256` |
| `app/core/schema_version.py` | `apply_migrations` 版本化迁移 |
| `app/llm/model_router.py` | 统一 LLM Router，任务类型 `report`，本地优先 |
| `app/llm/base.py` | `ModelResponse`、`parse_json_object`、`LLMError` |
| `app/api/task_manager.py` | 异步任务、取消、心跳、幂等、SSE |
| `data/database/paper_registry.py` | 论文登记与 hash 去重 |
| `frontend` 既有组件 | `QueryState`、`Markdown`、`TaskStatusTag` 体系 |

---

## 5. 数据库与 API 变化

### 5.1 数据库

- **新增独立库** `data/api/report_versions.sqlite`（表 `report_versions`，含 3 个索引），删除该文件即可回滚。
- **新增目录** `data/reports/sections/`（章节中间结果 JSON，按 `paper_id + 章节签名` 命名）。
- **未改动** `paper_registry_v2.sqlite`、`api_tasks.sqlite`、`research.sqlite`、Chroma 索引；未删除任何旧报告或用户数据。

### 5.2 API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/papers/{paper_id}/reports` | 提交生成任务（异步，返回 task_id） |
| GET | `/api/v1/papers/{paper_id}/reports` | 版本列表（含失败记录） |
| POST | `/api/v1/reports/generate-pending` | 批量补跑 |
| GET | `/api/v1/reports/{report_id}` | 单版本详情（内容与证据） |
| PUT | `/api/v1/reports/{report_id}` | 用户编辑（新版本） |
| POST | `/api/v1/reports/{report_id}/restore` | 恢复（新版本） |
| GET | `/api/v1/reports/{report_id}/diff` | 版本内容差异 |
| POST | `/api/v1/import/start` | 新增 `generate_reports` 字段（默认 true） |

全部沿用统一响应信封与 `X-API-Key` 鉴权。

### 5.3 前端

- 论文详情抽屉新增「中文总结」「技术报告」Tab；
- 支持定制要求输入、深度选择、生成/重新生成、版本下拉、恢复、编辑、对比、下载 Markdown；
- 生成中的 pending 版本会触发 2.5s 轮询自动刷新，进度来自真实任务状态。

---

## 6. 真机验证发现的问题与修复（Qwen3:4B）

| # | 现象 | 根因 | 修复 |
|---|---|---|---|
| 1 | 首次真机中文总结失败：`JSONDecodeError: Expecting ',' delimiter` | `num_predict=1024` 下中文输出被截断，JSON 缺闭合括号 | 章节输出预算提到 2048；加入 1 次**修复重试**（附错误与上次输出末尾）；失败时保留原始片段 |
| 2 | 技术报告返回 ok 但 15 维全"未说明"、0 证据 | 模型把 `sections` 输出为**以 key 为键的对象**，甚至直接放在顶层；解析器只认数组 | 三层结构归一化：数组 / 容器对象 / 顶层对象；兼容 `key` 缺失时从键名补全 |
| 3 | 空报告被当作成功 | 只校验 JSON 合法性，未校验业务完整性 | 增加确定性内容门槛：至少 2 个维度有实质内容；理论类覆盖不足时显式 warning |

上述修复均为**规则层兜底**，没有要求模型"必须一次写对"，符合任务书对 4B 可靠性不足时的处理原则。

---

## 7. 测试结果

详见 `reports/RESEARCH_AGENT_TEST_REPORT.md`。摘要：

- 后端：**666 passed**（含新增 12 项报告测试），1 FutureWarning（PyMuPDF API 弃用提示，非失败）。
- 前端：TypeScript 类型检查通过；**21 passed**（4 个测试文件）。
- 真机：中文总结与技术报告各 1 次真实 Qwen3:4B 生成成功，数据见测试报告。
- 生产数据保护：报告库与章节目录已纳入 pytest 隔离，全量测试未写生产报告库。

---

## 8. 未完成问题 / 风险

1. **手动上传 PDF 入口仍缺失**：Phase 0 已标记；本阶段通过本地文件夹导入与既有下载链路覆盖入库，未新增上传 UI。
2. **下载入库后未自动触发报告**：目前仅文件夹导入触发；下载→入库走的是 pipeline 的 `save_to_library` 节点，本阶段未改 workflow 以避免风险。可用"批量补跑"API 覆盖。
3. **模板系统仅有 `template_id` 参数**：Prompt 模板文件已拆分为 3 个，但尚无多套报告模板与切换 UI。
4. **用户编辑以 JSON 文本方式提交**：功能可用但对非技术用户不友好；后续应做逐维度表单编辑。
5. **前端未做浏览器 E2E 点击验证**：类型检查与单元测试通过，但未实际在浏览器点选报告 Tab。
6. **真机耗时**：单篇约 2–3.5 分钟（4 次调用）；批量导入 N 篇会线性增加，需关注任务队列与 6GB 显存串行限制。
7. **4B 输出结构仍可能变化**：已加三层兜底，但未来模型版本升级后需重跑真机验证。
8. **新库备份策略**：`report_versions.sqlite` 需纳入项目备份清单（本阶段未改备份脚本）。

---

## 9. 下一阶段建议（Phase 2：智能适配度分析）

1. 先落 `research_preferences` 与 `paper_relevance_evaluations` 两个独立库/表，定稿七维评分 Schema 与权重规则；
2. 评分计算中的综合指数与推荐等级用**确定性规则**实现，不让模型自由加权；
3. CCF/SCI 判定继续走本地目录，禁止改为模型判断；
4. 复用 `content_signature` 做评分缓存，偏好/权重/Prompt 任一变化触发重评；
5. 建议沿用本阶段的"真机小样本验证 + Mock 全量回归"模式，尤其是 4B 结构化输出仍不稳定。

**请确认后再进入 Phase 2。**
