# 向量库故障复盘：HNSW 加载失败

**日期**：2026-12-05 ~ 12-06
**影响**：RAG 证据问答、语义检索、相似度召回全部失败；`/health` 仍显示 ok
**状态**：已修复并验证

---

## 1. 现象

`POST /api/v1/qa` 对任意论文都返回：

```
论文中未找到依据（检索失败：语义检索失败：InternalError:
Error constructing hnsw segment reader: Error creating hnsw segment reader:
Error loading hnsw index）
```

同时：
- `GET /api/v1/health` 返回 `status: ok`（只检查 Ollama）
- Dashboard 显示「已索引 11 篇」——`index_status` 只是 SQLite 里的乐观标记
- `GET /api/v1/models/embedding` 已经报错，但没有进入健康判断

## 2. 第一次判断（错的）

最初看到 `link_lists.bin` 为 0 字节、`index_metadata.pickle` 记录 924 条而
SQLite 有 1516 条，判断为"索引文件半写入"。据此写脚本从 PDF 重建集合，
重建后脚本内 `count()/query()` 成功，但**重启进程后仍失败**。

**教训**：脚本内查询走的是内存中的 HNSW，不能证明磁盘状态可用；
必须用新进程重新打开验证。

## 3. 真正的根因

**Chroma 1.5.9 的 Rust HNSW 段无法从非 ASCII 路径加载。**

决定性对照实验（同一份 `data/chroma`，同一台机器）：

| 路径 | `count()` |
|---|---|
| `D:/pf-ascii-test` | ✅ 1437 |
| `D:/学习/pf-cn-test` | ❌ `Error loading hnsw index` |

项目位于 `D:\学习\PapperFlow`，默认向量库路径 `data/chroma` 含中文，
因此每次打开都失败。与索引内容无关——把同一份数据复制到 ASCII 路径就能用。

这解释了为什么"重建 + 脚本内查询成功"：脚本进程里 HNSW 在内存中可用，
落盘后下次从中文路径加载就失败。

## 4. 修复

| 改动 | 文件 | 说明 |
|---|---|---|
| 路径解析 | `app/core/paths.py`（新） | `resolve_chroma_dir()`：`PAPERFLOW_CHROMA_DIR` 优先；默认 `data/chroma`，非 ASCII 时落到 `%LOCALAPPDATA%/PaperFlow/chroma` |
| 统一引用 | `app/rag/vector_store.py`、`app/library/vector_index.py`、`app/services/paper_ingestion_service.py` | 三处各自定义的 `CHROMA_DIR` 改为引用同一解析器 |
| 迁移工具 | `tools/migrate_chroma_dir.py`（新） | 复制到 ASCII 路径并验证 count + 真实查询；源目录保留 |
| 健康探活 | `app/api/main.py` | `/health` 增加 `vector_store` 字段（真读一次 `count()`），失败时 `status=degraded` |
| 指定论文检索 | `app/library/vector_index.py`、`app/assist/retrieval.py` | `search(paper_ids=...)` 下推到向量库 `where` 过滤；原实现先取全库 top-k 再内存筛，目标论文不在前 12 时误报"未找到依据" |
| 测试隔离 | `tests/conftest.py` | 隔离 `CHROMA_DIR` 与 `_STORE` 单例，避免测试读写生产向量库 |

## 5. 验证

| 项 | 结果 |
|---|---|
| 迁移后条目数 | **1437**（11 篇论文） |
| 语义查询 | 命中 2 条，距离 0.60/0.66 |
| `/health` | `vector_store: {status: ok, count: 1437, path: C:\Users\obullo\AppData\Local\PaperFlow\chroma}` |
| RAG 问答 | `answerable=true`，6 条证据 / 4 条引用，8.95s，答案含具体方法（多头注意力、warmup_steps=4000、残差与 dropout） |
| 后端测试 | 见 `DEVELOPMENT_STATUS.md` 最新基线（新增 7 项路径/探活/过滤测试） |

## 6. 现场保留物

| 路径 | 说明 |
|---|---|
| `backups/chroma-broken-20261205-164448/` | 最初的损坏目录（只读备份） |
| `data/chroma-before-rebuild-20261205-164827/` | 重建前的目录 |
| `data/chroma/` | 旧路径，迁移后仍保留（可确认无误后自行删除） |
| `C:\Users\obullo\AppData\Local\PaperFlow\chroma` | **当前生效**的向量库 |

## 7. 仍未做

- 未验证 Chroma 其他版本是否也有该问题（升级前需回归本用例）。
- 未给 `/health` 增加"重建中"状态；重建是离线脚本，期间服务应停止。
- `data/chroma/` 旧目录未删除，需用户确认后清理。
