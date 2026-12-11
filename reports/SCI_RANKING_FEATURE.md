# 论文分区识别：CCF + SCI（JCR / 中科院）功能报告

**日期**：2026-12-05
**状态**：已实现并通过测试（后端 524+ 项，详见文末）

---

## 1. 目标与边界

用户要求："加入论文是 SCI 几区识别，保证可以识别是来自 CCF-多少和 SCI 几区"。

实现为**两套独立的目录判定**，与既有 CCF 模块对称：

| 体系 | 目录 | 输出 |
|---|---|---|
| CCF | 官方推荐会议/期刊目录（2019 / 2022 / 2026） | `CCF-A/B/C`、`NOT_LISTED`、`UNKNOWN`、`AMBIGUOUS` |
| JCR | 用户提供的 `JCR2025-UTF8.csv` | `Q1/Q2/Q3/Q4` + 每个 WoS 类别的分区与排名 |
| 中科院 | 用户提供的 `FQBJCR2025-UTF8.csv`（分区表 2025） | 大类 1~4 区、小类分区、`Top` 标记 |

**不做的**：不把两套体系合成一个数字；不用模型猜分区；不给会议论文编造期刊分区。

## 2. 数据来源与可追溯性

原始文件位于 `data/sci/raw/`（用户提供，2026-12-05 放入项目）：

| 文件 | 行数 | 说明 |
|---|---|---|
| `JCR2025-UTF8.csv` | 22,643 | 列：`Journal, ISSN, EISSN, Web of Science, IF(2025), Category_N, IF Quartile(2025)_N, IF Rank(2025)_N` |
| `FQBJCR2025-UTF8.csv` | 21,772 | 列：`Journal, 年份, ISSN/EISSN, 大类, 大类分区, Top, 小类N, 小类N分区` |

`tools/build_sci_catalog.py` 做三件事：

1. 校验表头与行数（防错文件/截断文件）；
2. 复制到 `resources/sci/`（**入库**，换机器可用）；
3. 生成 `resources/sci/sci_catalog_2025.json`：版本 `SCI-2025`、适用年份 2025、
   源文件名 + **SHA256**、条目数、口径说明。

`python tools/build_sci_catalog.py --check` 可逐字节复核（实测两个文件哈希与行数均一致）。

**诚实边界**：我核对的是文件内部一致性与字段取值，没有访问 Clarivate / 中科院官方站点
逐条验证其权威性；文件由用户提供，视为可信来源。若后续拿到官方新版，按第 6 节命令替换即可。

## 3. 判定引擎（`app/discovery/sci.py`）

匹配优先级（Fail-Closed）：

1. **ISSN / EISSN 精确匹配**（归一化去连字符、大写）；
2. **期刊名归一化完全匹配**（复用 CCF 的 `normalize_venue`）；
3. **名称包含匹配**：目录名关键词必须是候选串的子集且覆盖率 ≥0.6
   （否则会议全名里的 "Information Systems" 会误命中同名期刊）。

关键规则：

- 一篇期刊在 JCR 中有多个 WoS 类别时，`quartile` 取**最优类别**，完整类别保留在 `evidence`，
  **不算歧义**（例如 2D Materials：Q2/Q3/Q2 → 显示 Q2）；
- 只有**不同目录条目**给出不同最优分区时才返回 `AMBIGUOUS`；
- 会议论文（venue 含 conference/proceedings/NeurIPS/CVPR 等）→ `NOT_LISTED`；
- 年份策略：同年 → `exact`；早于目录 → 用最新目录并标注 `latest-available`；
  比目录新 **1~2 年**（JCR 发布滞后，如 2026 年论文用 2025 表）→ 用最新目录并标注
  `latest-available-lag`，同时在结果里写明"并非发表当年的分区"；再新 → `UNKNOWN`、
  `no-catalog`，不拿旧目录硬套；
- 无 venue 也无 ISSN → `UNKNOWN`（区别于"有出处但目录里没有"的 `NOT_LISTED`）；
- **本地 PDF 出处推断**：没有检索元数据时，从解析产物首页文本里找目录中**原样出现**
  的期刊名（2~10 词连续短语 + 大小写像刊名），命中才作为出处参与判定；
  结果里 `venue_inferred=true` 且给出 `inferred_venue`，提示用户核对。
  这个启发式刻意保守：摘要里的 "cognitive science" / "machine translation" 不会误判为期刊。

## 4. 接入点

| 位置 | 改动 |
|---|---|
| `app/api/routers/sci.py`（新） | `GET /api/v1/sci/catalog`、`POST /api/v1/sci/check`、`GET /api/v1/sci/paper/{id}` |
| `app/api/main.py` | 注册 `sci.router` |
| `app/api/services/api_service.py` | 详情与列表均附带 `ranking`（CCF + JCR + 中科院摘要）；实时计算，目录更新后自动刷新 |
| `data/database/paper_registry.py` | `papers` 表增量补列 `publication` / `issn` / `eissn`（老库自动补齐）；`register_paper` 接收这些字段 |
| `app/download/download_service.py` | 下载入库时从检索候选写入 `publication` |
| `app/library/library_service.py` | `EDITABLE_FIELDS` 增加三个字段（本地 PDF 可手工补录） |
| `app/tools/paper_tools.py` | 新增 Agent 工具 `check_sci_quartile` |
| `app/graph/agent_nodes.py` | Agent 提示词规则 6.4：问分区必须查工具，不凭记忆 |
| `frontend/src/pages/Library.tsx` | 列表新增「分区」列（三个徽标） |
| `frontend/src/components/PaperDetailDrawer.tsx` | 详情新增「分区等级」项，Tooltip 显示目录版本、匹配说明、年份依据 |
| `frontend/src/components/PaperEditModal.tsx` | 可编辑期刊/会议出处、ISSN、EISSN |

## 5. 实测样例

| 输入 | JCR | 中科院 | 匹配方式 |
|---|---|---|---|
| NATURE（ISSN 0028-0836，2025） | Q1 | 1 区 | ISSN |
| IEEE TPAMI（2025） | Q1 | 1 区 | 期刊名精确 |
| 2D Materials（2025） | Q2（Q2/Q3/Q2，多类别） | 3 区 | 期刊名精确 |
| Advances in Neural Information Processing Systems | NOT_LISTED | NOT_LISTED | 会议论文 |
| NATURE（2026，滞后 1 年） | Q1 | 1 区 | `latest-available-lag`，结果注明非当年分区 |
| NATURE（2030） | UNKNOWN | UNKNOWN | 年份越界（超过 2 年滞后上限） |
| 本地 PDF 首页印有 "Nature Communications" | 从文本推断出处 → Q1 | → 1 区 | `venue_inferred=true`，UI 提示核对 |

注意：**当前文献库里的 3 篇论文都是会议论文**（CVPR / NeurIPS），因此显示 `NOT_LISTED`
是正确结果，不是识别失败。要验证期刊分区，可用 `/api/v1/sci/check` 输入期刊名+ISSN。

## 6. 更新目录

```bash
D:/anaconda3/envs/local-agent/python.exe tools/build_sci_catalog.py \
  --jcr data/sci/raw/JCR2026-UTF8.csv \
  --cas data/sci/raw/FQBJCR2026-UTF8.csv --year 2026
```

新版本会生成 `resources/sci/sci_catalog_2026.json` 与 `jcr_2026.csv` / `cas_2026.csv`；
引擎优先加载最新的 `sci_catalog_*.json`。重启服务后生效，或在进程内调用
`app.discovery.sci.reload_registry()`。

## 7. 验证

| 项目 | 结果 |
|---|---|
| 目录校验（`--check`） | ✅ JCR 22,643 行 / CAS 21,772 行，SHA256 一致 |
| `tests/test_sci.py` | ✅ 14 passed / 1 skipped（skip 为隔离库中无论文） |
| 全量后端 | 见 `reports/DEVELOPMENT_STATUS.md` 最新基线 |
| 前端 `tsc --noEmit` | ✅ 0 错误 |
| 前端 `vitest` | ✅ 16 passed |

## 8. 局限

- 分区是**目录事实**，不是对单篇论文质量的评价；同一期刊在不同 WoS 类别可能分区不同。
- 年份滞后最多容忍 2 年且始终显式标注；更晚的年份需更新到新年度 CSV。
- 本地导入的 PDF 若首页没有印出期刊名，推断会失败，需在编辑元数据中手工补录期刊名/ISSN。
  推断出的出处也会在 Tooltip 中显示，请用户核对（启发式不是事实来源）。
- 中科院分区表的 `小类` 字段含中英文混排，按原文展示，未做术语标准化。
