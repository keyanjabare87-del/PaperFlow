# PaperFlow 工程质量报告（阶段 8）

- 审计日期：2026-12-02
- 审计范围：`app/`（101 个模块，26,651 行）+ `data/database/` + `tests/`
- 方法：AST 静态分析（非正则）、SQL 一致性检查、覆盖率实测、关键路径人工复核
- 结论：**可维护性 B（良好）**。分层清晰、无循环依赖、无裸 `except`；
  主要短板是**日志体系缺失**、**数据库无迁移机制**、**新旧两套栈并存**。

---

## 一、总览

| 维度 | 结果 | 评级 | 说明 |
|---|---|---|---|
| 模块划分 | 13 个业务包 + 2 个基础设施包 | A | 每个阶段一个包，职责边界清楚 |
| 循环依赖 | **0** | A | Tarjan SCC 扫描 101 个模块 |
| 重复代码 | 64 个跨文件 8 行块 | B | 以 CLI/连接样板为主；2 处语义重复有风险 |
| 工具注册 | 15 个 `@tool`，**0 重名** | A | 历史名字撞车已用别名修复 |
| 异常处理 | 188 个 handler，**0 裸 except** | B+ | 78 个 `except Exception`，25 个静默（多为清理/关闭，1 处状态回写有风险） |
| 日志 | **1 个模块**用 logging，335 处 `print` | C | 核心模块也直接 print，无法按级别过滤/落盘 |
| 配置管理 | 环境变量 + dataclass，集中度高 | B | 两处重复实现 `_env_*` 辅助函数；Chroma 目录无环境变量 |
| 数据一致性 | 评测库 0 孤儿；生产库有历史遗留 | B | 生产 43 重复 + 79 孤儿（阶段 6 遗留，未处置） |
| 数据库迁移 | 无版本号、无迁移脚本 | C | 仅 `memory.store` 有一处 `ALTER TABLE` 兜底 |
| 文件路径 | 21 处 `PROJECT_ROOT` 定义；DB 存绝对路径 | B- | 路径一致但项目不可整体搬移 |
| API 限流 | 源级间隔 + 429 退避 + 域名节流 | A | arXiv 3s、S2 3.5s（无 Key）、下载 3s/域名 |
| 内存占用 | 解析峰值 69.9MB；问答 0.52MB | A | 11 页论文，线性可接受 |
| 测试 | 374 用例全通过；覆盖率 58% | B | 核心模块 76–96%；CLI 入口 0%（由端到端覆盖） |
| 文档 | 11 份阶段文档 + 5 份交付报告 | A | 设计取舍与实测数据都有记录 |

---

## 二、重复代码

### 2.1 量化

- 归一化后（去空白/注释）统计 **≥8 行**的跨文件重复块：**64 组**。
- 聚类后主要集中在 5 类：

| 类别 | 涉及模块 | 行数量级 | 评价 |
|---|---|---|---|
| CLI `build_parser` 样板 | 7 个 `run_*.py` | 每处 ~20 行 | 可接受；argparse 样板统一收益低 |
| SQLite 连接上下文 | `analysis.store` / `classification.store` / `download.download_manager` | 每处 ~12 行 | **建议抽取**（见 2.2） |
| HTTP 客户端构造 | 4 个 discovery 源客户端 | 每处 ~10 行 | 可接受；各源参数不同 |
| 旧图 `initial_state` | `app/graph/` 4 个入口 | 每处 ~15 行 | 遗留栈，随旧栈下线一并删除 |
| `PaperMetadata` 导入/字段搬运 | 4 个源客户端 | — | 不是重复逻辑，是契约导入 |

### 2.2 两处"语义重复"需要关注

**(1) 分块 ID 有两套公式（数据一致性风险）**

| 位置 | 公式 | 使用者 |
|---|---|---|
| `app/services/paper_ingestion_service.py::_write_vectors` | `sha256(paper_id + page + chunk_index + text)` | 新入库管线 |
| `app/library/vector_index.py::make_chunk_id` | 同上 | 库重建索引 |
| `app/rag/vector_store.py::make_chunk_id` | `sha256(source + page + chunk_index + text)` | 旧 RAG 管线 |

前两者一致，第三者用 `source`（文件名）而不是 `paper_id`。同一段内容经两条管线
写入会得到两个不同 ID，**无法靠 ID 去重**——这正是生产库 43 条重复分块的来源之一。
处置建议：旧栈下线时统一，或写一次性迁移把旧 ID 重算为新 ID（需同时改元数据）。
本阶段**未改**，因为改了会让旧向量变成"新 ID + 旧 ID"两份，反而扩大重复。

**(2) 两个编排栈并存**

- `app/graph/`：单篇论文的分析图（analyze → quality_check → classify → keywords → report），
  输入只有 `title/abstract`，是早期 demo。
- `app/workflow/`：当前主链路（8 节点、断点、人工确认、入库闸门）。

两者都叫"工作流"，但职责不同。`app/graph/` 仍被 `run_graph.py` 等入口引用，
没有测试覆盖其真实运行。建议在文档中明确标为 legacy，后续删除或迁移。

---

## 三、重复工具注册

`@tool` 共 **15 个**，全部在 `app/tools/paper_tools.py`，**无重名**：

```
rag_paper_qa, list_saved_papers, search_local_papers, save_paper_note,
import_paper_pdf, list_knowledge_papers, delete_knowledge_paper,
reindex_knowledge_paper, update_paper_tags, list_papers, get_paper_details,
search_papers_by_metadata, update_paper_metadata, delete_paper, reindex_paper
```

历史问题：`list_papers` / `update_paper_metadata` 既是导入的 registry 函数，
又是 `@tool` 函数名，后者覆盖前者，导致 `list_knowledge_papers`、
`update_paper_tags` 调用时把"工具对象"当函数用而抛 `TypeError`。
当前已改为显式别名（`registry_list_papers` / `registry_update_paper_metadata`），
并用 `.invoke()` 实测两个工具均正常返回。

**但仍有"功能重复"**：`list_papers` 与 `list_knowledge_papers` 查的是两个不同的库
（v2 / v1），`delete_paper` 与 `delete_knowledge_paper` 同理。这不是注册重名，
是**双栈并存**，见 §七。

---

## 四、模块依赖

### 4.1 循环依赖：0

用 AST 抽取 `app.*` / `data.*` 导入边，Tarjan 求强连通分量，结果为空。
关键原因：底层（`data.database`、`app.llm`）不反向导入业务包；
`app/assist` 对 `app/analysis` 的依赖是单向的。

### 4.2 扇入/扇出

| 模块 | 扇入 | 解读 |
|---|---|---|
| `data.database.paper_registry` | 19 | 论文登记是全局中心；改动需跑全量测试 |
| `app.llm.client` | 10 | 所有 LLM 调用的唯一出口（好） |
| `app.analysis.store` | 6 | 分析结果读取被多处复用 |
| `app.eval.harness` | 扇出 17 | 评测器天然依赖多，属预期 |

扇出最高的业务模块是 `app/library/library_service`（6），仍在可控范围。
`paper_registry` 被 19 个模块直接导入，是**耦合热点**：它同时承担"表结构定义 +
连接管理 + 业务查询"。建议后续拆为 `registry_store`（连接/DDL）与
`registry_service`（业务），但本阶段不做（影响面大、收益中等）。

### 4.3 分层规则（实际存在的约定）

```
CLI (run_*.py)  →  Service  →  Store / Client  →  SQLite / HTTP / Ollama
      ↓                ↓
   argparse        纯函数校验（schema/dedup/citation）
```

违规点：`app/services/paper_ingestion_service.py` 同时做 PDF 解析、元数据提取、
切块、写向量、登记数据库（386 行，5 个职责）。这是历史遗留的"上帝类"，
建议拆为 `PdfMetadataExtractor` + `ChunkWriter` + `IngestionService`。
本阶段只做了构造注入，未拆职责。

---

## 五、异常处理

- `except` 总数 **188**，其中：
  - 裸 `except:`：**0**
  - `except Exception`：78（41%）
  - 静默处理（`pass` / `continue`）：25

### 5.1 静默处理的分类

逐条检查 25 处，均为**局部清理或可选逻辑**，未发现吞掉业务错误；
唯一需要关注的是"状态回写失败"（见下表最后一行）。

| 场景 | 示例 | 评价 |
|---|---|---|
| 关闭资源 | `document.close()` / `response.close()` / `path.unlink()` | 合理 |
| 终端编码重配置 | `stream.reconfigure(...)` | 合理（失败就用默认编码） |
| 解析可选值 | `int(value)` / `float(match)` 失败返回 None | 合理 |
| 读取可选 JSON | 候选文件损坏时跳过 | 合理，但**建议加 debug 日志** |
| 状态回写失败 | `update_index_status(..., "failed")` | **有风险**：状态写不进去会留下不一致，建议至少 print 到 stderr |

### 5.2 宽泛捕获

78 个 `except Exception` 中，大多数在边界层（CLI、下载、模型调用），
目的是"单篇失败不中断整批"，并在返回值里带 `error_message`。这符合项目
"批量处理隔离失败"的设计。风险在于**没有日志**：异常被转成字符串返回后，
如果调用方只打印摘要，堆栈就丢了。这与 §六 的日志问题同源。

---

## 六、日志记录（主要短板）

| 指标 | 数值 |
|---|---|
| 使用 `logging.getLogger` 的模块 | **1**（`app/eval/harness.py`） |
| `print(...)` 调用 | **335 处，分布在 27 个模块** |
| 核心业务模块中的 print | analysis 30、classification 42、library 45、workflow 40、rag 36 |

现状判断：

- **CLI 入口用 print 是合理的**（面向用户的进度/表格输出）。
- **核心模块用 print 不合理**：`paper_ingestion_service` 在向量清理失败时
  `print(f"向量清理失败: {e}")`；`download_service`、`library_service` 也有类似输出。
  这些信息在库被当模块调用时会直接打到 stdout，无法按级别过滤，也无法落盘。
- 没有请求 ID / paper_id 上下文，跨阶段排障只能靠时间戳猜。

建议（按收益排序）：

1. 新增 `app/core/logging.py`：`get_logger(name)` + 统一格式
   `%(asctime)s %(levelname)s [%(name)s] %(message)s`，默认 WARNING，
   CLI `--log-level` / `PAPERFLOW_LOG_LEVEL` 控制。
2. 先改 5 个核心模块（ingestion / download_service / library_service /
   analysis_service / workflow.nodes），把 `print` 换成 `logger.info/warning`；
   CLI 的表格输出保留 print。
3. 异常返回处补 `logger.exception(...)`，保留堆栈。
4. 预计改动 60–80 处，不动业务逻辑，风险低。

本阶段**未实施**：这是一次跨 5 个模块的改造，属于"基础设施升级"，
不适合与测试评估混在同一次提交；已在 KNOWN_ISSUES 立项。

---

## 七、配置管理

### 7.1 现状

- 配置来源：环境变量 > `.env` > dataclass 默认值，优先级明确。
- `.env` 解析在 `app/discovery/config.py::load_env_file`，只补位不覆盖；
  `download/config.py` 复用同一函数（避免两套解析）。
- 三份 dataclass 配置：`DiscoveryConfig`、`DownloadConfig`、`WorkflowConfig`，
  都有 `from_env()` 与显式路径参数。

### 7.2 问题

| 问题 | 证据 | 影响 |
|---|---|---|
| 环境变量解析函数重复 | `discovery/config.py` 1 个 + `download/config.py` 3 个，逻辑相同 | 修改默认值行为要改两处 |
| Chroma 目录无环境变量 | `CHROMA_DIR` 是模块常量；只有 CLI `--chroma-dir` | 容器/多实例部署不便 |
| 路径默认值分散 | 21 处 `PROJECT_ROOT = Path(__file__).resolve().parents[2]` | 目前全部正确，但新增模块容易写错层级 |
| 无配置校验汇总 | 非法值静默回退默认（如 layout 非法 → year） | 用户写错配置不会得到提示 |

建议：抽 `app/core/config.py`（`env_str/env_int/env_float` + `PROJECT_ROOT` +
`CHROMA_DIR`），三个 config 复用；`PAPERFLOW_CHROMA_DIR` 纳入 `.env.example`。

---

## 八、数据一致性

### 8.1 评测库（隔离副本）

```
PRAGMA integrity_check → ok
PRAGMA foreign_key_check → []
papers 2 / paper_analysis 2 / paper_classification 2 / paper_tags 19
跨表孤儿：analysis 0 / classification 0 / tags 0
library --health：文件丢失 0、向量缺失 0、状态错位 0、孤儿 0、重复 0
```

### 8.2 生产库（历史遗留，未处置）

```
papers 1（Attention，year 已修正 2017）
paper_registry.sqlite（v1）papers 0
Chroma：175 条向量
  · 43 条重复分块（Attention 被新旧两条管线各索引一次）
  · 79 条孤儿分块（UNIALIGN 有向量、有 PDF，但 papers 表无登记）
  · 53 条正常（Attention 新管线）
```

处置顺序（**破坏性，需用户确认**）：

```bash
# 1) 回填 43 条旧分块的 paper_id（dry-run 先看）
python -m app.library.run_library --repair-vectors
# 2) 重建 Attention 索引：清 96 写 53
python -m app.library.run_library --reindex P-d87d482d5ae7 --apply
# 3) 清理 79 条孤儿（或先补登记 UNIALIGN，再决定是否保留向量）
python -m app.library.run_library --gc-orphans --apply
```

注意：如果先 `--gc-orphans` 再补登记，UNIALIGN 的向量已删，需要重新入库；
如果先补登记，79 条孤儿可以通过 `--repair-vectors` 认领，但需确认它们是否
与新管线切块重复。**两条路都不可逆，必须先备份 `data/chroma` 与 sqlite。**

### 8.3 状态语义

- `papers.index_status`：向量索引状态（pending/processing/indexed/failed）。
- `paper_analysis.analysis_status`：结构化分析状态（ok/failed/needs_ocr）。
- `paper_classification.needs_review`：分类是否需要人工确认。
- `data/library/index.json`：工作流的"入库视图"，不是权威库。

四者语义不同，没有互相复用，这是正确的；但**没有一张总览表**告诉用户
"这篇论文现在到底处于哪一步"，只能分别查。建议后续加只读视图
`v_paper_pipeline`（JOIN 四表），不改现有表。

---

## 九、数据库迁移

- 无 `schema_version` / `user_version`，无迁移脚本目录。
- 建表全部是 `CREATE TABLE IF NOT EXISTS`（8 个模块），
  加字段只能靠"代码里先 `PRAGMA table_info` 再 `ALTER TABLE`"——
  目前只有 `app/memory/store.py` 这么做（`long_term_memory.embedding`）。
- 历史教训：`paper_registry.sqlite` 与 `paper_registry_v2.sqlite` 两套表结构
  同名不同列（`source_path/tags/status` vs `file_path/total_pages/index_status`），
  阶段 0 审计时导致新版 INSERT 报 "no column named file_path"。这不是迁移，
  是"换库绕开"，代价是双库并存。

建议：

1. 每个库加 `schema_meta(version INTEGER, applied_at TEXT)`；
2. 迁移脚本放 `migrations/NNN_description.sql`，启动时按版本顺序执行；
3. 新字段一律走迁移，不再用 `ALTER TABLE` 兜底；
4. 双库合并：v1 目前 0 行，可直接删表/归档，把旧栈工具指到 v2（见 §十）。

---

## 十、文件路径管理

- 21 处重复定义 `PROJECT_ROOT`，层级全部是 `parents[2]`，当前**没有错误**。
- 数据库里存的是**绝对路径**（`papers.file_path`、`paper_downloads.pdf_path`、
  向量 metadata 的 `file_path`）。项目一旦移动目录（例如从 `D:\学习\PapperFlow`
  换到别的盘），所有历史记录都会指向旧路径，PDF 打不开、向量归属失效。
- 缓解机制已有：`library.PathIndex` 支持按 `source`（文件名）兜底认领，
  `--repair-vectors` 可按 file_path 回填；但没有"批量重定位根目录"的命令。
- 建议：新增 `--relocate-root OLD NEW`（dry-run 默认），批量改写三处路径；
  长期方案是存相对路径 + 根目录配置。

---

## 十一、API 限流

| 层 | 机制 | 参数 |
|---|---|---|
| 检索 | 每源最小请求间隔 | arXiv 3.0s、S2 无 Key 3.5s、OpenAlex 0.25s、Crossref 1.0s |
| 检索 | 429/5xx 指数退避 + `Retry-After` | 基数 1.6，上限 30s，带抖动 |
| 检索 | 单源隔离 | 一个源失败不影响其他源；失败写入 `source_errors` |
| 下载 | 域名级节流（跨线程共享） | `arxiv.org` / `export.arxiv.org` 3.0s |
| 下载 | 429 可重试 + `Retry-After` | 不可重试错误（403/404/TLS）直接失败 |
| 下载 | 并发上限 | 1–4，默认 2；arXiv 建议 1 |
| LLM | 无并发限制 | 工作流串行；`OllamaClient` 有超时与重复循环重试 |

测试覆盖：`test_discovery.py::test_retry_on_429_then_success`、
`test_download.py::test_rate_limit_is_retryable_with_retry_after` 等。
实测：下载 2 篇 arXiv，间隔符合 3s 节流；第二轮 0 请求。

**缺口**：`HttpClient` 的 `min_interval` 是**每实例**的，同一进程里如果为同一源
创建多个客户端（例如并发跑两个搜索），间隔不会共享。当前没有这种用法，
但属于潜在风险。下载器的 `_HOST_LAST_CALL` 是全局共享的，做法更稳。

---

## 十二、内存占用

| 场景 | 峰值 | 方法 |
|---|---|---|
| 解析 11 页 PDF（Attention） | **69.9 MB** | `tracemalloc`，仅 Python 对象 |
| 解析产物 | 24 章节 / 31,753 字符 | — |
| RAG 单次问答（6 条证据） | **0.52 MB** | `tracemalloc` |
| 向量库单次检索 | 150 条分块（评测库） | 全量在 Chroma 进程内，Python 侧只拿 top-k |

判断：解析峰值与页数近似线性（每页约 6MB 的文本/中间结构），12 页论文
约 75MB，29 页综述约 150–180MB（未实测，按线性外推）。对单机 8GB 环境安全。
真正的内存风险不在解析，而在**一次性把整库向量读进内存做健康检查**
（`ChromaVectorIndex` 分页 500，已做分页，不会爆）。

---

## 十三、测试与覆盖率

```
374 个用例，30.7s，全部通过
总体行覆盖率 58%（10,846 可执行行，4,571 未覆盖）
```

核心模块覆盖率：

| 模块 | 覆盖率 |
|---|---|
| `workflow/graph.py` | 96% |
| `assist/qa.py` | 92% |
| `classification/classifier.py` | 88% |
| `assist/citation.py` | 88% |
| `classification/classification_service.py` | 86% |
| `workflow/nodes.py` | 84% |
| `discovery/search_service.py` | 83% |
| `library/library_service.py` | 82% |
| `discovery/deduplicator.py` | 82% |
| `analysis/analysis_service.py` | 78% |
| `analysis/pdf_parser.py` | 78% |
| `download/download_service.py` | 76% |
| `download/downloader.py` | 54% |
| `discovery/http_client.py` | 59% |

覆盖率低的原因：

1. 所有 `run_*.py` CLI 入口都是 0%（约 2,300 行），它们由端到端评测覆盖，
   不进单元测试；
2. `downloader.py` 的网络分支（requests/urllib 双后端、TLS、断流）大量未走；
3. 旧栈 `app/rag/`、`app/graph/`、`app/memory/` 基本无测试（约 2,800 行、基本 0%）。

建议：把"CLI 冒烟"纳入 CI（每个 `--help` + 一条只读命令），
可把总覆盖率抬到 65% 左右；旧栈要么补测试，要么标 legacy 后不计入分母。

---

## 十四、优先整改清单

| 优先级 | 事项 | 工作量 | 风险 |
|---|---|---|---|
| P0 | 生产库 43 重复 + 79 孤儿向量处置（需备份 + 用户确认） | 0.5 天 | 破坏性 |
| P0 | 旧栈 4 个知识库工具指向 v2（或下线） | 1 天 | 中 |
| P1 | 引入 `app/core/logging.py`，核心模块去 print | 1 天 | 低 |
| P1 | 分类体系补 `Multimodal Learning` 节点（同步 gold） | 0.5 天 | 低 |
| P1 | 证据页码：上下文改为段级 `[[PAGE n]]` 标记 | 1–2 天 | 中 |
| P2 | 数据库 schema 版本 + 迁移目录 | 1 天 | 低 |
| P2 | 统一 `PROJECT_ROOT` / env helper 到 `app/core` | 0.5 天 | 低 |
| P2 | 拆分 `PaperIngestionService`（解析/切块/写库） | 2 天 | 中 |
| P3 | CLI 冒烟测试纳入 CI | 0.5 天 | 低 |
