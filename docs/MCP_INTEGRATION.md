# MCP 集成说明：paper-search-mcp

**日期**：2026-12-07
**状态**：已安装、已配置、**默认禁用**（需要时在 WorkBuddy 连接器面板启用）

---

## 1. 为什么装它

项目自带 4 个检索源（arXiv / OpenAlex / Crossref / Semantic Scholar）。
`paper-search-mcp` 覆盖 21 个源，能补上项目没有的：PubMed、PMC、Europe PMC、
dblp、OpenReview、IACR、CORE、DOAJ、Zenodo、HAL、bioRxiv、medRxiv 等。

**定位**：只做「更广的召回」。CCF / JCR / 中科院判定仍留在项目内，不随 MCP 走。

## 2. 安装位置与配置

- 隔离 venv：`.workbuddy-ai/venvs/paper-search-mcp/`（该目录已在 `.gitignore`）
- 版本：`paper-search-mcp 0.1.4`（GitHub 最新源码），`mcp==1.30.0`
- MCP 配置：`C:\Users\obullo\.workbuddy-ai\mcp.json` 中的 `paper-search-mcp`
- 默认 `disabled: true`

### ⚠️ 兼容性坑（已修）

`paper-search-mcp 0.1.4` 的依赖**没有约束 mcp 主版本**，直接 `pip install` 会装到
`mcp 2.x`，启动时报：

```
ModuleNotFoundError: No module named 'mcp.server.fastmcp'
```

修复：必须钉住 `mcp<2`。已在该 venv 中固定为 1.30.0。

## 3. 能力边界（实测）

| 项 | 结果 |
|---|---|
| 数据源 | 21 个（见 `python -m paper_search_mcp.cli sources`） |
| MCP 工具 | 63 个 `@mcp.tool`（含 `search_papers`、各源专用搜索、下载、章节抽取） |
| **期刊字段** | **不返回** venue / journal / comment |
| `source` 字段 | **只是数据源名**（arxiv / openalex），**不是期刊名** |
| CCF / JCR / 中科院 | 不支持（也没有项目所需的目录版本与证据链） |

因此：MCP 召回的论文进入项目后，`publication` 为空，CCF/SCI 会返回
`UNKNOWN` / `NOT_LISTED`。期刊名要靠项目自己的 LLM 抽取器从论文原文补
（`app/discovery/venue_extractor.py`）。

**绝不能把 `source` 映射成 `publication`**——那会把"arXiv 预印本"误判成名为
"arxiv" 的期刊。验证脚本里已明确规避，并有注释说明。

## 4. 验证脚本

```bash
python tools/verify_mcp_pipeline.py --query "graph neural network" --limit 3 --sources arxiv,openalex
```

它做三件事：
1. 调 MCP 的 `search_papers`（等价于 MCP 工具调用，但省掉 stdio 子进程）；
2. 把返回字段保守映射成项目 `PaperMetadata` 的形状；
3. 喂给 `evaluate_ccf` / `evaluate_sci`，确认数据契约可用。

实测输出：6/6 条成功进入双判定；期刊字段覆盖 0/6（能力边界，非 bug）。

## 5. 启用方式

在 WorkBuddy 左下角连接器面板找到 `paper-search-mcp`，点启用。
启用后 agent 会看到 63 个工具——建议只在需要 PubMed/dblp/IACR 等特定源时开启，
平时保持禁用，避免工具列表过长干扰工具选择。

无需 API Key 即可用大部分源。可选 key：
- `PAPER_SEARCH_MCP_OPENALEX_API_KEY`：提升 OpenAlex 配额
- `PAPER_SEARCH_MCP_SEMANTIC_SCHOLAR_API_KEY`：缓解 S2 429
- `PAPER_SEARCH_MCP_UNPAYWALL_EMAIL`：启用 Unpaywall fallback

## 6. 未做

- 未把 MCP 接进 `app/discovery/search_service.py`（保持项目运行时不变）；
- 未启用 OCR 类 MCP（按用户要求）；
- 未启用 Playwright / Context7 / filesystem / sequential-thinking（保持原状）。
