# MODULE_MAPPING.md — 已有模块与目标功能对应关系

> 配套文档：`PROJECT_AUDIT.md`（现状）、`DEVELOPMENT_GAPS.md`（缺口）、`UPDATED_ROADMAP.md`（顺序）
> 本文只做**映射与归属判定**，不含实施动作。

---

## 1. 总览：目标主线 9 步 ↔ 现有模块

图例：`✔ 完整` / `◐ 部分` / `✘ 缺失`；「归属建议」= 该功能最终应落在哪个模块（不表示已实现）。

| # | 目标功能 | 现有承接模块 | 状态 | 归属建议 | 判定说明 |
|---|---|---|---|---|---|
| 1 | 按主题搜索论文 | — | ✘ | `app/collectors/`（新建） | `app/collectors/` 为空目录，全库无任何 HTTP 数据源调用 |
| 2 | 元数据获取与统一格式 | `services/paper_ingestion_service._extract_metadata`<br>`data/database/paper_registry` | ◐ | `app/collectors/normalizer` + `app/core/models` | 字段有、Schema 有，但**来源是 PDF 内嵌信息**而非权威 API；`year` 实测错（Attention → 2014，实际 2017） |
| 3 | 自动去重与筛选 | `paper_registry.register_paper`（`file_hash` UNIQUE） | ◐ | `app/collectors/dedup` | 只做"同文件"去重；无 DOI/arXiv ID/标题归一化去重；**"筛选"完全不存在** |
| 4 | 合法 OA PDF 获取 | — | ✘ | `app/collectors/oa_resolver` | 无 Unpaywall / OA 状态 / 许可证判断 |
| 5 | 下载并保存 | 仅目录约定 `data/papers/` | ✘ | `app/collectors/downloader` | 无下载器；现有 2 个 PDF 为人工放入 |
| 6 | PDF 解析提取内容 | `paper_ingestion_service._read_pdf`（376行文件内）<br>`rag/library_manager.extract_pdf`<br>`rag/pdf_loader.load_pdf` | ✔ | `app/parser/`（新建，合并 3 份） | **三套重复实现**，能力为"逐页纯文本 + 页码"，无 OCR/版面/公式 |
| 7 | Qwen 结构化分析 | `app/analysis/paper_analyzer.py`（孤儿）<br>`graph/nodes.analyze_paper_node`（demo）<br>`prompts/paper_analysis.txt` | ◐ | `app/analysis/`（复用 prompt，重写执行层） | 三处实现**都不读全文**，输入只有 title+abstract；输出为自由文本，无 schema |
| 8 | 自动分类与标签 | `graph/nodes.classify_paper_node`<br>`papers.category`（CLI 手填）<br>`papers.keywords`、v1 的 `tags` | ◐ | `app/analysis/classifier` + 新增标签表 | 分类节点 **键名 typo（`research_fild`）→ 结果必丢**；分类不落库；无标签体系 |
| 9 | 存入本地文献库 | `paper_registry_v2.papers`<br>`Chroma(papers)`<br>`data/notes/*.md` | ◐ | `data/database`（统一）+ `app/storage` | 元数据可存；**分析结果无字段/无表**；向量库混装两套元数据（122/175 无 `paper_id`） |

**主线覆盖率：完整 1/9，部分 5/9，缺失 3/9。**

---

## 2. 现有模块 → 目标角色映射

### 2.1 可复用地基（保留，改造后作为主线的执行层）

| 模块 | 现有职责 | 目标角色 | 处置 |
|---|---|---|---|
| `data/database/paper_registry.py`（v2，268行） | `papers` 表 CRUD、hash 去重、`index_status` 状态机 | **唯一论文主表** | 作为基线保留；需扩展字段（DOI/arXiv/OA/来源）、统一 `paper_id` 规则 |
| `app/services/paper_ingestion_service.py`（376行） | 解析→元数据→切块→向量→登记（含失败回滚） | 解析后的"入库原子操作" | 拆分为 `parser` + `indexer` + `store` 三段；**解析与元数据抽取要挪走**，避免继续兼任 |
| `app/rag/`（约 900 行） | 检索、证据编号、引用校验、修复重试 | **下游问答/证据溯源** | 整体保留，定位为"主线完成后的消费端"；不得反向侵入主线 |
| `app/llm/client.py`（33行） | Ollama `/api/generate` 直连 | 统一定义"模型调用"接口 | 保留但需配置化、加超时/重试/JSON 模式 |
| `app/memory/`（约 400 行） | 长期记忆的存/取/提取 | 与主线无关的旁路能力 | 保留代码，**从启动路径摘除**（当前每轮空转） |

### 2.2 需迁移/合并的重复实现

| 重复项 | 三处实现 | 合并目标 | 合并依据 |
|---|---|---|---|
| PDF 解析 | `_read_pdf` / `extract_pdf` / `load_pdf` | `app/parser/pdf.py` 单一实现 | 只有 `_read_pdf` 保留空页与完整元数据，能力最强 |
| 元数据抽取 | `_extract_metadata` / PDF meta only / 无 | `app/collectors/normalizer.py` | 需从"猜"改为"查 + 校"（见 GAPS D-3） |
| 切块 | 800/150、800/150、1000/200 | `app/parser/chunker.py` 单套参数 | 参数必须唯一，否则检索不可比较 |
| 向量写入 | `Chroma.add_texts`（2 个模块级实例）+ `add_documents` | `app/storage/vector_store.py` 单例 | 目前 3 处写同一 collection，ID 规则三套 |
| 论文 ID | `P-{hash12}` / `paper_{hash16}` | 统一为 `P-{hash12}`（沿用 v2 现网数据） | 避免大规模迁移现有 1 条记录与 53 条向量 |
| 注册表 | `app/rag/registry.py`（v1，165行）+ `data/database/paper_registry.py`（v2） | 仅保留 v2 | v1 库实测 0 行，可安全弃用 |

### 2.3 与主线无关、应隔离的模块

| 模块 | 性质 | 位置建议 |
|---|---|---|
| `app/tools/paper_tools.py` 中的笔记三件套（`list_saved_papers`/`search_local_papers`/`save_paper_note`） | 操作 `data/notes/*.md`，与 `papers` 表零关联 | 隔离到"笔记工具"分组，不参与主线 |
| `app/memory/*` | 长期记忆 | 主线外，暂不启用 |
| `app/graph/agent_workflow.py` + `run_agent.py` | 聊天式 ReAct 循环 | 主线外；主线稳定后再决定是否作为"人机入口"保留 |
| `app/graph/debug.py`/`run.py`/`run_persistent.py`/`run_human_review.py` | 5 个 demo 脚本 | 属学习验证脚本，**保留但不作为产品入口** |
| `app/rag/run_qa.py`/`run_library.py`/`test_retrieval.py`/`init_registry.py`/`ingest.py` | 命令行/实验脚本 | 同上 |

---

## 3. 目标管线与现有模块的"接线图"

```
【目标】用户主题
   │
   ├─(1)(2)(4)  app/collectors/            ✘ 全新
   │              query_builder → source_client(arXiv/OpenAlex)
   │              → normalizer(PaperMeta) → oa_resolver(Unpaywall)
   │
   ├─(3)        app/collectors/dedup        ✘ 全新
   │              DOI / arXiv ID / 标准化标题三元组 → 三级去重 + 规则筛选
   │
   ├─(5)        app/collectors/downloader   ✘ 全新
   │              → data/papers/{paper_id}.pdf + 校验（可解析、非空）
   │
   ├─(6)        app/parser/                 ◐ 合并现有 3 套 → 1 套
   │              page-level text + 页码 + 结构（章节）→ data/parsed/{paper_id}.json
   │
   ├─(7)(8)     app/analysis/               ◐ 复用 prompts/，重写执行层
   │              Qwen 结构化分析(JSON Schema) + 分类 + 多标签 → 写入 DB
   │
   └─(9)        data/database + app/storage
                  papers（主表）+ paper_sections + paper_analysis + paper_tags
                  + Chroma(chunk, 统一 metadata: paper_id 必填)

【下游·主线外】app/rag/  → 基于以上统一数据做问答 / 证据溯源 / 多论文对照
```

**关键判断**：现有 `app/rag/` 处在管线的**下游终点**，而 `app/services/` 处在**中段**，`app/collectors/` **完全空白**。因此主线建设必须**逆着现有代码的重心往上补**（先补采集，再统一中段，最后把 `rag` 当作消费端）。

---

## 4. LangGraph 定位映射

| 现有图 | 承载的函数 | 与目标主线关系 | 定位建议 |
|---|---|---|---|
| `graph/workflow.py` 论文分析图（analyze→quality→classify→report→human_review） | ⑦⑧ 的雏形 | **结构正确、接线错误**：接的是硬编码抽象，未接 DB/PDF | 保留其"并行 + 重试 + 人工中断"骨架；后续作为**分析段的图**，输入改为 `paper_id` |
| `graph/agent_workflow.py` 工具图（memory→agent⇄tools） | 无（聊天） | 不承载主线任何步骤 | 主线外；不建议把采集流程塞进 ReAct 循环（不可复现、不可重试） |

**原则**（对应任务约束"不要为了用 LangGraph 强行加节点"）：
- 图只用于**有状态转移、失败重试、可中断恢复**的环节；
- 单次确定性调用（如"取一页文本"）不建节点；
- 目标图规模建议 **≤ 6 个节点**，而非 9 步 9 节点。

---

## 5. 映射结论

1. **主线真正缺的是"入口"**：1/4/5 三步零实现，3/8 基本为零。已有代码集中在入口之后的"处理与消费"。
2. **已有资产可复用率高（约 60% 的代码可留在主线上）**，但**必须先合并重复实现**，否则新功能会被复制成第 4、第 5 套。
3. **`app/rag/` 是全项目唯一"可对抗幻觉"的能力**，应作为主线完成后的**验收工具**（用校验通过的引用去检查分析结果是否忠于原文），而不是当前阶段的主战场。
4. **不需要推倒重建**：`papers` 主表、`Chroma`、`PyMuPDF` 解析、`Ollama` 封装四件套可直接沿用。
