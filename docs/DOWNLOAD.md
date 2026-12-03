# DOWNLOAD.md — 论文下载模块（阶段 2）

把 `app/discovery` 产出的**候选论文**变成**本地 PDF + 入库登记 + 下载状态**。
**不解析 PDF 内容**（阶段 3 负责）。

---

## 1. 合规边界（硬编码，无开关）

| 约束 | 实现位置 | 行为 |
|---|---|---|
| 只允许 http/https | `downloader.check_url_allowed` | `file:`/`ftp:`/`data:` 一律拒绝 |
| 拒绝侵权镜像站点 | `downloader.BLOCKED_HOST_KEYWORDS` | sci-hub / libgen / z-library 等命中即 `unavailable`，**不发请求** |
| 不绕过付费墙/登录/访问控制 | `PdfDownloader._raise_for_status` | 401/403/451 → `unavailable` 且**不重试** |
| SSRF 防护 | `downloader._is_private_host` | 私网/环回/链路本地地址拒绝 |
| 只下开放获取 | `DownloadService._authorization_reason` | 见下表 |
| 遵守站点节奏 | `DEFAULT_HOST_INTERVALS` | arXiv 3 秒/请求 |

### 开放获取判定（任一满足即允许）

1. 来源是 **arXiv**（官方 PDF 地址，全站开放）；
2. 许可是 **CC / CC0 / public domain / open access**（`is_open_license`）；
3. 来源元数据明确标记 `is_open_access is True`（由 Semantic Scholar / OpenAlex 的 OA 判定给出）。

**明确拒绝**：`is_open_access is False`；或三者皆无（状态未知）。
「未知」按不可用处理，而不是「先下了再说」——这是本模块不做妥协的地方。

### PDF 来源优先级

```
Semantic Scholar openAccessPdf  →  OpenAlex best_oa_location  →  arXiv 官方  →  出版商合法 OA
```

arXiv 地址按 `arxiv_id` **现构造**（`https://arxiv.org/pdf/{id}`），不依赖候选里的链接是否过期。

---

## 2. 处理流程

```
候选 PaperMetadata
  → ① 解析可用 PDF 来源（含优先级）
  → ② 开放获取 + 合规校验            ← 不通过：unavailable（不发请求）
  → ③ 流式下载到 data/papers/.tmp/{C-id}.part
  → ④ 首块校验 %PDF- 魔数            ← 不是 PDF：invalid_pdf（立即中止）
  → ⑤ 结构校验 + PyMuPDF 深检        ← 损坏/加密/0 页：invalid_pdf
  → ⑥ 计算 SHA256
  → ⑦ 重复检测（registry 同哈希 → 历史下载记录）
  → ⑧ 移动到正式目录（按年份等布局）
  → ⑨ PaperRegistry.register_paper   ← 复用现有登记表，不新建
  → ⑩ 写入 paper_downloads 状态
```

关键设计：

- **临时文件与正式目录分离**：半成品只存在于 `.tmp/`，校验通过才 `os.replace` 进正式目录。任何失败都清理残留。
- **先校验后登记**：只有通过校验的文件才会进 `papers` 表，避免"登记了但文件是坏的"。
- **登记复用**：调用现有 `PaperRegistry.register_paper`，其内部再算一次哈希并生成 `P-{hash12}` 的 `paper_id`；本模块不实现第二套 ID 规则。

---

## 3. 状态机

```
pending ──► downloading ──► downloaded
                │           └─► duplicate        （内容与**另一篇**已入库论文相同）
                ├─► unavailable   （非 OA / 无链接 / 链接失效 / 被访问控制拒绝 / 侵权站点）
                ├─► invalid_pdf   （HTML 页面 / 截断 / 加密 / 0 页 / 打不开）
                └─► failed        （5xx、超时、连接中断等，重试耗尽）
```

| 状态 | 含义 | 是否终态 |
|---|---|---|
| `pending` | 已登记待处理 | 否 |
| `downloading` | 正在下载（进程崩溃会停留在此，用 `--reset-stale` 回收） | 否 |
| `downloaded` | 已下载、校验、哈希、入库 | 是 |
| `duplicate` | 内容与另一篇已入库论文相同（不产生第二份文件） | 是 |
| `unavailable` | 不可合法获取 | 是 |
| `invalid_pdf` | 拿到的不是可用 PDF | 是 |
| `failed` | 临时性失败 | 否（`attempts < max_attempts` 时可重试） |

> 需求要求的最低六个状态全部覆盖；`duplicate` 为新增（仓促归入 `downloaded` 会掩盖"未产生新文件"这一事实）。
> 同一篇论文 `--force` 重下**不会**降级为 `duplicate`，仍为 `downloaded`。

---

## 4. 数据库

表 `paper_downloads`，与 `papers` 表**同库**（`paper_registry_v2.sqlite`），通过 `paper_id` 关联。

| 字段 | 说明 |
|---|---|
| `candidate_id` | 主键，候选 ID（`C-...`），**下载前就存在** |
| `paper_id` | 入库后的 `P-...`；未入库为 NULL |
| `title` | 冗余存储，便于状态查询直接可读 |
| `pdf_path` | 最终文件绝对路径 |
| `pdf_url` | 实际使用的下载地址 |
| `download_source` | arxiv / openalex / semantic_scholar / crossref / publisher |
| `license` | 许可标识（CC 标识或许可页 URL；arXiv 记 `arxiv-default`） |
| `file_hash` | SHA256 |
| `download_status` | 上表状态之一 |
| `download_time` | 完成时间 |
| `error_message` | 失败原因（可直接展示给用户） |
| `duplicate_of` | 重复时指向已入库的 `paper_id` |
| `attempts` | 累计尝试次数（跨运行） |
| `size_bytes` / `started_at` / `created_at` / `updated_at` | 运维与审计 |

**为什么不是给 `papers` 表加列**：现有 `papers` 表被 ingestion / RAG / 工具层共用，
加列会牵动全部读写方；且下载状态是"过程数据"，与"论文元数据"生命周期不同。
新增独立表既满足"SQLite 记录下载状态"，又不动既有结构。

---

## 5. 目录组织

```
data/papers/
├── .tmp/                                 下载中的半成品（自动清理）
├── 2024/
│   └── implicit-multimodal-alignment_5f67931d966e.pdf
└── 2026/
    └── clara-clip-level-multimodal_ef28fbd11c74.pdf
```

- 布局可选：`year`（默认）/ `flat` / `type` / `publication`，用 `--layout` 或 `PAPERFLOW_PAPER_LAYOUT` 指定。
- 文件名 = 标题 slug（保留中文，替换 Windows 非法字符）+ 候选 ID 后 12 位，保证唯一且可读。
- **目录不是数据源**：所有查询走 SQLite；手工移动文件只需更新 `pdf_path`。

关于"按研究领域组织"：候选阶段没有可靠的领域字段（`category` 由人工指定，
`keywords` 各源口径不一），因此本模块不凭空造分类，提供 `type` / `publication` 两种替代布局。

---

## 6. 使用

```bash
# 0) 前置：先有候选（阶段 1）
python -m app.discovery.run_search "multimodal alignment" --limit 10

# 1) 空跑：只看「来源 + 是否允许下载」，不发请求、不写文件
python -m app.download.run_download --run-id <run_id> --dry-run

# 2) 批量下载
python -m app.download.run_download --run-id <run_id> --limit 5

# 3) 单篇 / 指定候选文件
python -m app.download.run_download --candidate C-5f67931d966e
python -m app.download.run_download --candidates data/candidates/xxx.json --limit 10

# 4) 强制重下 / 重试失败
python -m app.download.run_download --run-id <run_id> --force
python -m app.download.run_download --retry-failed

# 5) 状态查询
python -m app.download.run_download --status                 # 整体统计
python -m app.download.run_download --status C-5f67931d966e  # 单篇详情
python -m app.download.run_download --list unavailable       # 按状态列出

# 6) 维护：回收进程崩溃遗留的 downloading
python -m app.download.run_download --reset-stale 30

# 7) 只影响指定目录/库（便于隔离测试）
python -m app.download.run_download --run-id <run_id> \
    --papers-dir /tmp/papers --db /tmp/test.sqlite
```

编程接口：

```python
from app.download.config import DownloadConfig
from app.download.download_service import DownloadService

service = DownloadService(DownloadConfig.from_env())
result = service.download(paper)          # 单篇，返回 DownloadResult
results = service.download_many(papers)   # 批量
print(service.status()["by_status"])      # 状态统计
```

---

## 7. 验证记录（真实执行）

> 已验证环境：`D:\anaconda3\envs\local-agent\python.exe`
> （Python 3.11.18，`requests 2.34.2`，`pymupdf 2.2`）。
> **两条后端与两条校验路径均已实测**：requests 流式下载 + PyMuPDF 深检；
> urllib 回退 + 结构校验（在未装 requests/pymupdf 的 3.13 环境下跑过）。

用 Phase 1 的候选记录（`20261201-212602-multimodal-alignment`）在隔离目录/库中实跑：

| 场景 | 结果 |
|---|---|
| 2 篇 arXiv 论文真实下载（urllib 后端，结构校验） | `downloaded`；34.8MB / 2.2MB，`%PDF-` 与 `%%EOF` 正常；页数记为 0（当时无 PyMuPDF） |
| 同一篇再下载（requests 后端，PyMuPDF 深检） | `downloaded`；**15 页**，`papers.total_pages=15`，`index_status=pending` |
| SHA256 与库中 `file_hash` 比对 | 一致；`size_bytes` 一致 |
| `papers` 表登记 | `P-9c7de4a7b12a`、`P-5e5c7da05e14`，哈希前缀与 `paper_id` 一致 |
| 重复运行（无 `--force`） | 全部跳过，未发起任何请求 |
| 同一篇 `--force` 重下 | 状态仍为 `downloaded`，未产生第二条登记 |
| arXiv 不存在的编号（404） | `unavailable`（链接已失效） |
| sci-hub 链接 | `unavailable`，**未发起请求**（计划阶段即拦截） |
| 无 pdf_url 且无 arxiv_id | `unavailable` |
| 临时目录残留 | 空 |

> 隔离验证保证了用户的正式库零污染：验证后 `papers` 仍 1 行、Chroma 仍 175 条、`data/papers/` 仍 2 个文件。

---

## 8. 已知限制

1. **PyMuPDF 缺失时降级为结构校验**：`%PDF-`、`%%EOF`、`startxref`、页对象计数。
   能拦住 HTML 页/截断/空壳，但无法识别加密或页数为 0，且 `papers.total_pages` 会记为 0。
   在 `local-agent` 环境（PyMuPDF 2.2）中深检已实测可用：真实 PDF 得到 11/12/15 页。
2. **Crossref 记录常缺直链**：Crossref 的 `link` 多为 `content-type: unspecified`，
   本模块只在 CC 许可且明确 `application/pdf` 时采用，否则判 `unavailable`。
   实测中 MDPI 等期刊论文因此进不了库——这是"不猜链接、不爬落地页"的代价，属有意选择。
3. **不做断点续传**：失败即重下整篇。论文 PDF 多在 1–50MB，可接受；如需支持再加 `Range`。
4. **不做 PDF 内容解析**：`index_status` 保持 `pending`，等阶段 3。
5. **`--retry-failed` 依赖候选存档**：只对仍能在 `data/candidates/` 找到的候选有效。
6. **TLS 证书失败判为 `failed` 且不重试**：在受管控网络（缺 CA 证书/中间人拦截）中会出现，
   提示信息已明确指向原因，需配置代理或补充 CA，而非反复重试。
