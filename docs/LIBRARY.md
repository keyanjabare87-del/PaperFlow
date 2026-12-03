# 阶段 6：个人文献库（app/library/）

把「论文存进来了」变成「论文能被找回来、改得动、删得干净」。

复用关系（本阶段没有新建任何数据库或向量库）：

| 能力 | 复用对象 |
|---|---|
| 论文元数据 | `data.database.PaperRegistry`（`papers` 表） |
| 结构化分析 | `app.analysis.AnalysisStore` + `AnalysisService`（重解析） |
| 分类与标签 | `app.classification.ClassificationStore` + `ClassificationService`（重分类） |
| 向量库 | `app.rag.vector_store`（`data/chroma` 下 `paperflow_papers` 集合） |
| PDF 切块 | `PaperIngestionService._read_pdf` / `_build_chunks` |

新增的只有"把它们对起来"的那一层：

| 文件 | 职责 |
|---|---|
| `app/library/query.py` | 12 类筛选条件 → 一条 SQL（纯函数，可离线测试） |
| `app/library/vector_index.py` | Chroma 一致性封装：多键删除、稳定 ID、元数据回填 |
| `app/library/library_service.py` | 查 / 看 / 改 / 删 / 重解析 / 重分类 / 体检 |
| `app/library/run_library.py` | 命令行 |

---

## 1. 检索能力

### 1.1 元数据筛选（`--list` 或与检索组合）

| 条件 | 参数 | 匹配方式 |
|---|---|---|
| 标题 | `--title` / `--title --exact` | 模糊 `LIKE` / 精确（忽略大小写与首尾空格） |
| 作者 | `--author` | 部分姓名，大小写不敏感 |
| 年份 | `--year` / `--year-from` / `--year-to` | 起止写反自动对调 |
| 研究领域 | `--category` | 分类一/二/三级名称，**或** `papers.category` 自由文本 |
| 方法 | `--method` | `paper_tags` 中 `tag_type='method'` |
| 关键词 | `--keyword` | `papers.keywords` **或**任意类型标签（宽松） |
| 分类 | `--category`（同上） | 见上 |
| 标签 | `--tag` | 任意类型标签 |
| 全文 | `--text` | 标题 / 摘要 / 关键词 |
| 索引状态 | `--status` | `pending` / `processing` / `indexed` / `failed` |
| 是否已分析 | `--no-analysis` | `paper_analysis.analysis_status != 'ok'` |
| 待确认 | `--needs-review` | 分类置信度低或层级越界 |

语义：**不同条件之间 AND，同一条件内多值为 OR**。标签用 `EXISTS` 子查询而不是
`JOIN paper_tags`——`JOIN` 会让一篇多标签论文出现多行，分页与总数随之失真。

`--keyword` 故意比 `--method` 宽松：用户搜「contrastive」时，不该因为它被内部归到
`method` 标签就搜不到。需要严格按方法筛选请用 `--method`。

### 1.2 语义检索（`--search`）

`Chroma` 相似度检索 → 分块归属到论文 → 按论文去重（保留最高分）→ 返回最佳片段与页码。

**分块归属**同时看三样：`paper_id` → `file_path`（规范路径）→ `source`（唯一文件名）。
原因见 §2.1，这一条直接决定「一半语料搜不到」还是「都搜得到」。

### 1.3 混合检索（`--hybrid`）

元数据检索与语义检索取并集：

- 双通道都命中 → `matched_by=["metadata","semantic"]`，取语义分，排在前面；
- 只有元数据命中 → 分 0，排在后面（保证"条件完全匹配但措辞不同"的论文不丢）；
- 排序键 `(命中通道数, 语义分)`：可解释、不引入第三套打分模型。

---

## 2. 一致性：本阶段真正的工作量

### 2.1 为什么删除必须"认多键"（实测数据）

`paperflow_papers` 集合当前 175 条向量：

| 来源 | 条数 | 元数据 |
|---|---|---|
| 新管线（`PaperIngestionService`） | 53 | 有 `paper_id` + `file_path` |
| 旧管线（`app/rag/library_manager.py`） | 122 | **没有 `paper_id`**，只有 `source` / `file_path` |

所以 `delete(where={"paper_id": ...})` 对那 122 条**完全无效**：删了论文，向量还在；
重新索引再写一份，内容就重复了。文献库里实测确实已经发生了这件事（见 §3）。

`:meth:`ChromaVectorIndex.delete_paper`` 因此按 `paper_id` + 每个 `file_path`（原样 /
`Path` 规范化 / `resolve()`）逐条删除，取并集，并返回真实删除条数。

### 2.2 为什么先删向量、后删数据库

`PaperManagementService.delete_paper` 已经是这个顺序，本阶段沿用并加强了原因：
向量删除失败时**必须保留数据库记录**。否则记录没了，就再也找不到 `file_path`
去定位那些残留向量——变成不可修复的状态。因此：

```
删除请求
  ├─ 向量删除失败 → 直接返回失败，数据库一行不动（stage="vectors"）
  ├─ 成功 → 单事务删 5 张表（paper_tags → paper_classification → paper_analysis
  │        → paper_downloads → papers）
  ├─ 解析产物 JSON（data/parsed/<pid>.json）
  └─ PDF 文件（仅当 --delete-file）
```

跨表删除放在**一个连接、一个事务**里，没有分别调用各 store 的删除方法：
各自开连接就失去原子性，中途失败会留下"论文没了但标签还在"的孤儿行。

### 2.3 为什么 chunk ID 必须稳定

`make_chunk_id = sha256(paper_id + page + chunk_index + text)`，与
`PaperIngestionService._write_vectors` 同一公式。相同内容 → 相同 ID → 重复索引只会
命中同一条；内容变了（换了 PDF 版本）才会产生新 ID。

`add_chunks` 在写入前还会查重（`get(ids=...)` 后跳过已存在的），这样即便
"先删后建"那一步没删干净，也不会成倍膨胀。

### 2.4 `index_status` 不被误用

`papers.index_status` 的语义是**向量索引状态**（`pending/processing/indexed/failed`，
由 `PaperRegistry.update_index_status` 校验）。本阶段：

- `--reindex` 会把它推进 `processing → indexed`（本就是它的用途）；
- **不会**用 `indexed` 表示"已分析"或"已入库"——那是阶段 5 的教训
  （`app/analysis/store.py` 的注释明确写着"不改 index_status"）。

### 2.5 `--repair-vectors` 与 `--gc-orphans` 分开

老向量有两种命运，工具不替你选：

| 情况 | 建议 | 命令 |
|---|---|---|
| 文件已在磁盘、论文也已登记 | 回填 `paper_id`，之后删除/检索都能精确定位 | `--repair-vectors --apply` |
| 文件还在、但论文**没登记** | 先走入库（登记 + 分析），再回填；或者直接清理 | `--repair-vectors` 会跳过它 |
| 文件已不在、也查不到归属 | 清理 | `--gc-orphans --apply` |

两者默认都是 **dry-run**（只报告不执行）。

---

## 3. 真实数据体检结果（本机）

对生产库执行 `--health`（只读）：

```
论文 1 篇｜向量 175 条（可归属 96，无法归属 79）

文件丢失     0
向量缺失     0
状态错位     0
孤儿分块     1（同一文件 79 条：Zhou_UNIALIGN_..._CVPR_2025_paper.pdf）
重复分块    43（P-d87d482d5ae7 的 p1c0…c3、p2c0…c5 等各出现 2 次）
```

两个结论：

1. **43 组重复**：Attention 那篇有 96 条向量，其中 53 条来自新管线、43 条来自旧管线
   （同一文件被两套代码各索引了一次）。这正是需求里"重新索引时避免重复数据"要防的事，
   而且它已经发生了。
2. **79 条孤儿**：UNIALIGN 那篇有向量、有 PDF，但 `papers` 表里没有登记记录。

**我没有直接修改生产库。** 修复动作在副本上完整验证过（§4），命令列在 §6 末尾。

---

## 4. 副本上的完整修复验证（真实数据 + 真实嵌入模型）

做法：复制 `paper_registry_v2.sqlite` 与 `data/chroma` 到临时目录，
用 `--db` / `--chroma-dir` 指过去，逐条执行。**生产库全程未变**（验证后仍是 1 篇论文、
175 条向量、2 个 PDF）。

| 步骤 | 命令 | 结果 |
|---|---|---|
| 基线 | `--health` | 175 条｜可归属 96｜孤儿 79｜重复 43 |
| 1. 回填 | `--repair-vectors --apply` | 可回填 43 个分块，已更新 43；跳过 79 |
| 2. 重建索引 | `--reindex P-d87d482d5ae7` | 清理旧向量 **96** 条，写入 **53** 条，重复 0 |
| 3. 体检 | `--health` | 132 条｜可归属 53｜孤儿 79｜**重复 0** |
| 4. 清孤儿 | `--gc-orphans --apply` | 删除 79 条 |
| 5. 体检 | `--health` | **通过**：53 条，全部可归属，无重复无孤儿 |

另在副本上验证了真实业务动作：

| 动作 | 结果 |
|---|---|
| `--search "multi head attention mechanism"` | 命中 P-d87d482d5ae7，score 0.63，定位到第 5 页公式段 |
| `--update --set year=2017` | 年份从错误的 2014 修正为 2017，`--year 2017` 可检出 |
| `--reparse` | 解析 11 页 + 结构化分析 **9 字段 / 证据 9/9**，93s |
| `--reclassify` | `Natural Language Processing / Language Modeling`，conf 0.95 |
| `--show` | 详情含分析摘要、分类路径、三类标签、向量分块数、结构化要点 |
| `--delete` | 删向量 53 条、数据行 13 行、解析产物；**PDF 按默认保留** |
| 删除后 `--health` | 通过（论文 0、向量 0） |

---

## 5. 命令

```bash
# 浏览与筛选
python -m app.library.run_library --list
python -m app.library.run_library --list --author Zhou --year-from 2023 --category "Machine Learning"
python -m app.library.run_library --list --method Transformer --keyword attention
python -m app.library.run_library --list --title "attention is all you need" --exact
python -m app.library.run_library --list --needs-review

# 检索
python -m app.library.run_library --search "多模态对齐与融合" --k 5
python -m app.library.run_library --search "alignment" --category "Machine Learning"
python -m app.library.run_library --hybrid "attention mechanism" --year-from 2017

# 详情与修改
python -m app.library.run_library --show P-d87d482d5ae7
python -m app.library.run_library --update P-d87d482d5ae7 --set year=2017 --set keywords="transformer,attention"

# 重解析 / 重分类 / 重建索引
python -m app.library.run_library --reparse P-xxx            # 解析 + 结构化分析
python -m app.library.run_library --reparse P-xxx --parse-only
python -m app.library.run_library --reclassify P-xxx
python -m app.library.run_library --reindex P-xxx

# 删除（默认保留 PDF）
python -m app.library.run_library --delete P-xxx
python -m app.library.run_library --delete P-xxx --delete-file

# 一致性
python -m app.library.run_library --stats
python -m app.library.run_library --health
python -m app.library.run_library --repair-vectors            # 只报告
python -m app.library.run_library --repair-vectors --apply
python -m app.library.run_library --gc-orphans                # 只报告
python -m app.library.run_library --gc-orphans --apply
```

隔离运行（不动生产库与生产向量库）：

```bash
python -m app.library.run_library --health --db /tmp/x/t.sqlite --chroma-dir /tmp/x/chroma
```

**修复生产库的建议顺序**（先备份 `data/chroma` 与 `paper_registry_v2.sqlite`）：

```bash
python -m app.library.run_library --repair-vectors        # 看会动哪些
python -m app.library.run_library --repair-vectors --apply
python -m app.library.run_library --reindex P-d87d482d5ae7  # 消掉 43 组重复
python -m app.library.run_library --health
```

孤儿那 79 条请先决定「补登记」还是「丢弃」，再决定是否 `--gc-orphans --apply`。

---

## 6. 已知限制

1. **语义检索会扫全部分块**（`iter_rows` 分页拉元数据）。几千条量级无问题；
   十万条以上应改成按 `paper_id` 预筛或建 ID 映射表。这是有意的取舍：
   为了兼容没有 `paper_id` 的老向量，不能用 `where` 过滤。
2. **`--repair-vectors` 只认文件路径，不认内容**。同名不同目录的文件不会被强行认领
   （多个候选时直接跳过），避免张冠李戴。
3. **删除不检查向量是否真的删干净**：删除后未再核对数量。若要严格，可加
   "删除后 `count(where=paper_id)` 必须为 0，否则回滚"。当前依赖 Chroma 的删除语义。
4. **`--reindex` 用 `PaperIngestionService` 的私有方法**（`_read_pdf` / `_build_chunks`）。
   这样能保证与首建索引切法一致；代价是这两个方法改名会连带失效。
5. **不做批量的"全部重建"**：`--reindex` 一次一篇。全库重建更适合放在后台任务里做，
   避免一次命令跑几十分钟且中途失败无法回滚。
6. **`--gc-orphans` 不可撤销**。它删的是向量，没有回收站。所以默认 dry-run。
7. **搜索不跨库**：只查 `paper_registry_v2.sqlite` 与 `paperflow_papers` 集合。
   `app/rag/registry.py` 那套旧表（`source_path/tags/status`）没有纳入——
   阶段 0 审计已确认它是空库，纳入只会多一套语义。
8. **`--needs-review` 只能配合 `--list` 或 `--search` 使用**，语义检索时会先放大
   `k` 再过滤，可能少于请求条数。

---

## 7. 本阶段修掉的 4 个自身缺陷

1. **关键词筛选过窄**：初版 `--keyword` 只匹配 `tag_type='keyword'` 与
   `papers.keywords`，导致「contrastive」这类被归到 `method` 的标签搜不到。
   测试先失败，改成"关键词文本或任意标签"，`--method` 仍保持严格。
2. **只读命令会建表**：`LibraryService` 初版在构造时初始化 `AnalysisStore` /
   `ClassificationStore`，于是 `--list` 这种纯查询也会在生产库里
   `CREATE TABLE paper_analysis`。改为惰性构造，并让 `--show` / `--delete`
   用独立的 `parsed_path_of()` 计算解析产物路径。
3. **逐分块查库**：详情与体检最初对每个分块调用一次 `registry.get_paper`，
   175 条向量就是 175 次 SQL。改为把 `paper_id` 集合放进 `_PathIndex`，
   一次 `list_papers` 解决。

4. **"隔离验证"其实碰了生产向量库**：`--reindex` 复用
   `PaperIngestionService` 的切块方法，而这个类在 `__init__` 里就构造 Chroma 客户端
   指向 `data/chroma`——即使只用它的 `_read_pdf` / `_build_chunks`。
   结果是：即便用 `--chroma-dir` 指向副本，生产 `chroma.sqlite3` 的 mtime 仍被改动
   （数据未变，实测仍是 1 个集合 / 175 条向量 / 相同 segment）。
   修法是把该类的 `vector_store` 改成惰性属性；修完后重跑同一命令，
   生产向量库 mtime 保持不变（已实测）。

   这条缺陷值得单独记一笔：**"我以为的隔离"不等于"实际隔离"**，
   只有把被改动文件的 mtime 拿出来对比才能发现。
