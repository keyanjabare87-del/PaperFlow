# DISCOVERY.md — 论文搜索模块（阶段 1）

仅实现**搜索**：多源检索 → 元数据统一 → 去重 → 排序 → 筛选 → 保存候选。
**不下载 PDF、不解析全文、不写入 `papers` 表、不写入 Chroma。**

对应 `DEVELOPMENT_GAPS.md` 中的 A-1（搜索与数据源接入）、A-4（筛选）已初步闭环；
A-2（OA 解析）、A-3（下载器）仍待 Phase 2 后续任务。

---

## 1. 目录与文件

```
app/discovery/
├── __init__.py            包说明与职责边界
├── config.py              环境变量配置（Key / 超时 / 限流 / 目录），含 .env 轻量加载
├── http_client.py         统一 HTTP：超时、限流、429/5xx 退避、错误归一化
├── schemas.py             PaperMetadata / SearchQuery / SearchResult + 归一化工具
├── semantic_scholar.py    Semantic Scholar Graph API
├── openalex.py            OpenAlex REST（含摘要倒排索引还原）
├── arxiv_client.py        arXiv Atom API
├── crossref.py            Crossref REST（补充源）
├── deduplicator.py        四级去重 + 字段级合并
├── search_service.py      并发召回、筛选、可解释排序、本地库比对
├── candidate_store.py     候选论文持久化（data/candidates/）
└── run_search.py          命令行入口

tests/test_discovery.py    53 个离线单元测试（不联网）
requirements.txt           依赖清单（此前缺失）
.env.example               环境变量模板（不含真实 Key）
```

---

## 2. 运行命令

> 已验证环境：`D:\anaconda3\envs\local-agent\python.exe`（Python 3.11.18，`requests 2.34.2`）。
> 该环境下走 **requests** 后端；若无 requests，会自动回退标准库 `urllib`（行为一致，实测均可用）。

```bash
# 0) 准备（首次）
pip install -r requirements.txt
cp .env.example .env        # 填入 S2_API_KEY / OPENALEX_MAILTO 等（可不填，但会受限）

# 1) 基本检索（默认保存候选）
python -m app.discovery.run_search "multimodal alignment" --limit 20

# 2) 完整条件
python -m app.discovery.run_search "multimodal sentiment analysis" \
    --year-from 2022 --year-to 2026 \
    --author Zhou --author Huang \
    --venue CVPR \
    --type conference-paper \
    --oa-only --min-citations 5 \
    --sources arxiv,openalex,crossref \
    --sort citations --limit 30

# 3) 只看不写盘 / 输出 JSON
python -m app.discovery.run_search "transformer" --no-save --json

# 4) 查看历史候选
python -m app.discovery.run_search --list-runs
python -m app.discovery.run_search --show 20261201-212602-multimodal-alignment

# 5) 测试（离线，不联网）
python -m unittest discover -s tests -v
```

**参数说明**

| 参数 | 说明 |
|---|---|
| `topic`（位置参数） | 研究主题或关键词，必填 |
| `--year-from` / `--year-to` | 起止年份（含） |
| `--author` | 作者过滤，可重复；任一命中即保留（子串匹配，`Zhou` 可命中 `Wei Zhou`） |
| `--venue` | 期刊/会议（子串匹配，`CVPR` 可命中 `CVPR 2024`） |
| `--type` | `journal-article` / `conference-paper` / `preprint` / `review` / `book-chapter` / `thesis` / `dataset` / `other` / `unknown` |
| `--limit` | 返回条数（1~200） |
| `--sources` | `semantic_scholar,openalex,arxiv,crossref`，默认全部 |
| `--oa-only` | 仅保留**确认**开放获取（`is_open_access is True`），未知状态会被筛除 |
| `--min-citations` | 最小被引（未知视为 0） |
| `--sort` | `relevance`（综合）/ `citations` / `year` |
| `--no-save` | 不写候选文件 |
| `--json` | 输出完整 JSON（含 `rank_signals`、`merges`、`drops`） |

---

## 3. 统一数据结构 `PaperMetadata`

字段含义（实现见 `app/discovery/schemas.py`，每个字段都有行内注释）：

| 字段 | 类型 | 含义与约定 |
|---|---|---|
| `paper_id` | str | **候选 ID**，`C-{hash12}`，由 DOI 或「标准化标题+年份」派生，跨次检索稳定。与本地库的 `P-{hash12}` 明确区分 |
| `title` | str | 标题原文（仅折叠空白） |
| `authors` | list[str] | 作者列表，`Given Family` 形式，保持原文顺序 |
| `abstract` | str | 摘要纯文本（已去 JATS/HTML 标签与实体） |
| `year` | int \| None | 出版年 |
| `doi` | str \| None | DOI，归一化为小写、去 `https://doi.org/` 前缀 |
| `arxiv_id` | str \| None | arXiv ID，归一化为去版本号（`2401.12345v2` → `2401.12345`）；可由 arXiv DOI 反推 |
| `source` | str | **主来源**（提供最多有效字段者） |
| `sources` | list[str] | **全部命中来源**，去重合并后仍保留，不因重复搜索丢失 |
| `source_ids` | dict | 各源原始 ID，如 `{"openalex": "W123", "semantic_scholar": "abc"}` |
| `publication` | str \| None | 期刊/会议名（原文）；arXiv 记录填 `journal_ref` |
| `paper_url` | str \| None | 落地页/摘要页 |
| `pdf_url` | str \| None | 合法 OA PDF 直链；**只记录不下载** |
| `is_open_access` | bool \| None | 三态：`True` 是 / `False` 否 / `None` **未知** |
| `citation_count` | int \| None | 被引数，合并取最大值；各源口径不同，不可跨论文严格比较 |
| `publication_type` | str | 受控词表值（见上表 `--type`） |
| `keywords` | list[str] | 关键词。**口径不同**：OpenAlex=keywords、S2=fieldsOfStudy（学科）、arXiv=分类号、Crossref=subject |
| `in_library` | bool | 本地 `papers` 表是否已有**同标题**论文（只读比对，不代表已下载） |
| `rank_score` / `rank_signals` | float / dict | 排序得分及其分项（可解释），不参与入库 |
| `field_conflicts` | dict | 合并时的字段冲突留痕，如 `{"year": {"kept": 2017, "dropped": [2014]}}` |
| `fetched_at` | str | 首次聚合时间（UTC） |

> 所有字段允许为空。**`None` 表示「源未提供 / 无法确认」，不是「空字符串」**，下游应区别处理。

---

## 4. 去重策略

按优先级，命中即停：

| 优先级 | 规则 | 说明 |
|---|---|---|
| 1 | DOI 完全匹配 | DOI 归一化后比较（小写、去 URL 前缀） |
| 2 | arXiv ID 匹配 | 去版本号；arXiv 官方 DOI 会反推为 ID |
| 3 | 标准化标题匹配 | NFKC + 小写 + 去标点后完全相同 |
| 4 | 标题相似度 + 年份 | 相似度 ≥ 0.92，或「副标题扩展」（长标题以短标题为前缀且短标题 ≥ 40 字符）；年份差 ≤ 1 |

**强标识否决**：任何标题类规则命中的同时，若双方 DOI（或 arXiv ID）都有值且不相同，判定为不同论文，**拒绝合并**。

**合并时不丢元数据**（对应需求「不能因为重复搜索而丢失元数据」）：

- 标量字段：空则补；摘要取更长者；年份以权威源为准，差异写入 `field_conflicts`
- 列表字段：`keywords` 取并集；`authors` 取更完整的一份
- `citation_count` 取最大值；`is_open_access` 遵循 `True > False > None`
- `publication_type`：预印本可被「正式发表类型」升级（否则按 `--type conference-paper` 会漏掉已发表版本）
- `sources` / `source_ids`：全部保留

---

## 5. 排序公式（可解释，不使用模型打分）

```
score = 0.45 × relevance + 0.25 × citations + 0.20 × recency + 0.10 × accessibility
```

| 分项 | 计算 |
|---|---|
| `relevance` | 主题词命中：标题权重 0.7，摘要+关键词 0.3，归一化到 0~1 |
| `citations` | `log1p(c) / log1p(max_c)`，按本次结果集最大值归一化 |
| `recency` | `1 - age/15`，15 年后归零；年份未知给中性 0.3 |
| `accessibility` | 确认 OA 且有 PDF=1.0；仅 PDF 或仅 OA=0.5；否则 0 |

每篇论文的 `rank_signals` 均随结果输出，用户可复核「为什么这条排前面」。

---

## 6. 与本地文献库的边界（重要）

| 维度 | 候选（本模块） | 已保存论文（现有管线） |
|---|---|---|
| 位置 | `data/candidates/*.json` | `data/database/paper_registry_v2.sqlite` |
| PDF | 无 | `data/papers/*.pdf` |
| 向量 | 无 | `data/chroma/` |
| ID 前缀 | `C-` | `P-` |

- 检索结果**绝不会**自动进入 `papers` 表或 Chroma；入库必须显式执行下载 + 解析流程（Phase 2 后续）。
- `in_library` 只是只读比对标记（按标准化标题），不改变本地任何数据。
- 实测验证：连续 3 次检索后，`papers` 表仍 1 行、Chroma 仍 175 条、`data/papers/` 仍 2 个文件。

---

## 7. 各数据源的能力与限制（实测）

| 数据源 | 需要 Key | 服务端过滤 | 主要限制 |
|---|---|---|---|
| Semantic Scholar | 建议 | 年份（双端）、类型、最小被引 | **无 Key 时匿名池极易 429**（本机实测直接 429）；`fieldsOfStudy` 是学科不是关键词 |
| OpenAlex | 可选 | 年份、类型、OA、被引 | 摘要为倒排索引需还原；`type=article` 不区分期刊/会议，需结合 `source.type` 判定 |
| arXiv | 否 | 作者、分类 | **不支持服务端年份过滤**（本地过滤，故有年份时放大抓取量）；要求 3 秒/请求间隔；无被引数 |
| Crossref | 否 | 年份、类型 | 摘要为 JATS XML 需清洗；无统一 OA 字段（仅在 CC 许可时判 `True`，其余为 `None`）；常无摘要 |

**超时与限流**：默认超时 arXiv 45s、其余 25s；429/5xx 按 `Retry-After` 或指数退避重试（上限 30s）；
网络超时仅重试 1 次（避免单源卡住整体）。单源失败不影响其他源，错误在结果中逐源列出。

**代理**：`requests` 与 `urllib` 均读取 `HTTPS_PROXY` / `HTTP_PROXY` 环境变量，国内网络访问 arXiv/S2 时建议设置。

---

## 8. 已知限制（明确未做）

1. **不含下载**：`pdf_url` 仅记录，未校验可达性、未校验许可、未下载。
2. **无全文检索**：检索依赖各源自身的相关性排序，未做本地 rerank / 向量召回。
3. **作者过滤为本地子串匹配**：除 arXiv 外未使用源端作者过滤，因此作者条件较严时召回量依赖放大系数。
4. **本地库比对只按标题**：本地 `papers` 表没有 DOI/arXiv 字段，无法做标识级比对。
5. **`keywords` 口径跨源不一致**：S2 返回的是学科领域，做关键词统计时需注意。
6. **未做结果缓存**：重复检索会重复消耗配额。
