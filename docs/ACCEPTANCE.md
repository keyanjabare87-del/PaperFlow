# PaperFlow 验收流程

## 离线回归（默认）

```powershell
D:/anaconda3/envs/local-agent/python.exe tools/run_acceptance.py
```

入口按阶段运行已有 pytest 测试：检索、下载、PDF 解析与元数据、分析/分类、入库/索引、问答以及长任务恢复。重复导入、损坏 PDF、没有下载源、索引失败、取消/恢复等边界由对应服务测试覆盖。测试夹具把注册库、任务库、分析数据、日志、checkpoint 和 Chroma 路径重定向到临时目录；该流程不会访问真实检索服务或模型。

每阶段报告测试文件、预期、pytest 实际摘要、耗时和失败输出。汇总写入 `reports/acceptance/latest.json`，含通过率、Python/OS 环境、复现命令和人工验收项。失败阶段会保留末尾诊断输出，进程退出码为 1。

## 本地模型与外部服务验收

离线流程刻意不把 mock 结果冒充真实模型/网络验收。需要检查真实检索、开放 PDF 下载、本地 Qwen 与真实进程崩溃后 checkpoint 回放时，使用：

```powershell
D:/anaconda3/envs/local-agent/python.exe tools/verify_resume_e2e.py --keep
```

此验证需要 Ollama、本地模型和外网检索/下载源，结果依赖当时服务状态。脚本自身使用临时隔离目录；报告应记录运行日期、模型名/版本、检索源状态、各阶段耗时及失败原因。它不覆盖云端模型真实密钥验收；云端模型需在单独的测试配置和测试凭证下手动验证，避免密钥写入报告。

运行本地模型预检（只确认服务可用，不代表生成质量）：

```powershell
curl http://127.0.0.1:8600/api/v1/llm/preflight
```

## 人工验收仍需完成

- 真实写操作的界面确认、API 权限和恢复路径；仅在可丢弃的沙箱库执行。
- 本地模型输出质量、显存/内存峰值和长文分析稳定性。
- 外部数据源的限流、授权信息及开放 PDF 下载可用性。
- 云端供应商真实凭证下的认证、超时、费用和输出格式。

## 元数据来源与冲突规则

每个字段单独保存来源、置信级别、人工锁定状态和最近更新时间；手动修改另写不可变历史行，包含修改前后值与来源。人工确认优先级最高且锁定后，自动同步不能覆盖。自动来源更新仅填空字段；已有非空值不同则持久化双方值与来源，详情页显示待处理冲突。用户保存该字段后，相关冲突标记为已处理。

来源优先级按字段执行：

| 字段 | 优先级（高到低） |
|---|---|
| 标题、作者 | 人工确认 → OpenAlex/Crossref/Semantic Scholar/arXiv 的结构化记录 → PDF 元数据 → 首页文本 |
| 年份 | 人工确认 → 权威来源正式出版年 → arXiv 提交年 → PDF 首页会议/版权线索 → PDF creationDate |
| 期刊/会议 | 人工确认 → 结构化正式出版来源 → PDF 首页明确出处；`venue_hint` 只作线索 |
| DOI | 人工确认 → Crossref/OpenAlex/Semantic Scholar DOI → arXiv DOI |
| arXiv ID | 人工确认 → arXiv 标识或其他权威源的明确 ID → DOI 反推 |
| ISSN | 人工确认 → 来源结构化 ISSN → 可验证目录匹配；PDF 文本不自动作为确定值 |

来源值不一致时保留当前值并返回冲突；不以“优先级”静默覆盖已有记录。旧数据未做回填，来源显示为 `legacy_unknown` 或为空，不猜测历史来源。

## 迁移与回滚

PaperRegistry 初始化会以幂等 DDL 扩展 `papers`（DOI、arXiv ID）并创建 `paper_metadata_provenance`、`paper_metadata_history`。重启/重复初始化不会重复增加列或丢历史。迁移不改旧字段、不重写旧行。

回滚前停止 PaperFlow 并备份 `data/database/paper_registry_v2.sqlite`。旧版本可忽略新增列和表；若必须恢复迁移前的精确数据库状态，停止服务后恢复该文件备份。新版本启动时会再次幂等创建扩展结构。不要直接删除来源/历史表，除非明确放弃该追溯数据。
