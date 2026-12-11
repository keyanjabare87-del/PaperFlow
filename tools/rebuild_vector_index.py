"""从 PDF + SQLite 重建损坏的 Chroma 向量集合。

背景
----
2026-12-05 实测：``data/chroma`` 的 HNSW 索引文件与 SQLite 记录不一致
（``link_lists.bin`` 为 0 字节、``index_metadata.pickle`` 声明 924 条而 SQLite
有 1516 条），导致 ``paperflow_papers`` 集合的 ``count()`` / ``query()`` 全部抛
``InternalError: Error loading hnsw index``。

只删 HNSW 文件让 Chroma 自愈**不够**：集合声明 768 维，而 Chroma 默认 embedding
函数产出 384 维，查询仍失败。因此必须**整集合重建**，用项目自己的 768 维
``nomic-embed-text`` 重新生成向量。

安全性
------
- 脚本**不删除**原目录：先把目标目录整体改名备份（带时间戳），再新建空目录；
- 重建失败时可用 ``--restore <备份目录>`` 回滚；
- 只读取 `data/parsed/`、`paper_registry_v2.sqlite` 与原始 PDF，不改动论文元数据；
- 支持 ``--dry-run`` 在临时目录演练（不碰生产路径）。

用法::

    # 演练（临时目录，不影响生产）
    python tools/rebuild_vector_index.py --dry-run

    # 真实重建（自动备份原目录）
    python tools/rebuild_vector_index.py

    # 回滚
    python tools/rebuild_vector_index.py --restore backups/chroma-broken-20261205-164448
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _build_chroma(chroma_dir: Path, db_path: Path):
    """用项目配置构造隔离的 ChromaVectorIndex（不走全局单例）。"""
    import chromadb
    from langchain_chroma import Chroma

    from app.library.vector_index import COLLECTION_NAME
    from app.rag.vector_store import embeddings

    chroma_dir.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(chroma_dir))
    store = Chroma(
        client=client,
        collection_name=COLLECTION_NAME,
        embedding_function=embeddings,
    )
    return store


def _gather_chunks(db_path: Path, parsed_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """从 SQLite + 解析产物收集所有论文的分块。"""
    import json
    import sqlite3

    from app.services.paper_ingestion_service import PaperIngestionService

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    papers = [dict(row) for row in conn.execute("SELECT * FROM papers")]
    conn.close()

    ingestion = PaperIngestionService(db_path=db_path, chroma_dir=parsed_dir.parent / "chroma-tmp")
    chunks: list[dict[str, Any]] = []
    warnings: list[str] = []

    for paper in papers:
        paper_id = str(paper.get("paper_id") or "")
        file_path = Path(str(paper.get("file_path") or ""))
        if not paper_id or not file_path.exists():
            warnings.append(f"跳过 {paper_id}：PDF 不存在")
            continue
        try:
            pages = ingestion._read_pdf(file_path)
            paper_chunks = ingestion._build_chunks(pages, paper_id)
            if not paper_chunks:
                warnings.append(f"跳过 {paper_id}：切块为空")
                continue
            chunks.extend(paper_chunks)
        except Exception as exc:  # noqa: BLE001 - 单篇失败不阻断整库重建
            warnings.append(f"跳过 {paper_id}：{type(exc).__name__}: {exc}")

    return chunks, warnings


def rebuild(chroma_dir: Path, db_path: Path, parsed_dir: Path) -> dict[str, Any]:
    """在 ``chroma_dir`` 中重建集合，返回统计。"""
    from app.library.vector_index import make_chunk_id

    started = time.time()
    store = _build_chroma(chroma_dir, db_path)
    chunks, warnings = _gather_chunks(db_path, parsed_dir)

    ids: list[str] = []
    documents: list[str] = []
    metadatas: list[dict[str, Any]] = []
    embeddings_data: list[list[float]] = []
    from app.rag.vector_store import embeddings as embedder

    for index, chunk in enumerate(chunks, 1):
        text = str(chunk.get("text") or "").strip()
        metadata = dict(chunk.get("metadata") or {})
        if not text or not metadata.get("paper_id"):
            continue
        chunk_id = make_chunk_id(metadata, text)
        try:
            vector = embedder.embed_query(text)
        except Exception as exc:  # noqa: BLE001 - 逐条记录失败，最后汇总
            warnings.append(f"embedding 失败 {chunk_id[:12]}: {type(exc).__name__}: {exc}")
            continue
        ids.append(chunk_id)
        documents.append(text)
        metadatas.append(metadata)
        embeddings_data.append(vector)
        if index % 50 == 0:
            print(f"  已生成 {index}/{len(chunks)} 个分块的向量", flush=True)

    if not ids:
        raise RuntimeError("没有任何可写入的分块，重建中止")

    # 写入前先做 embedding 守卫：集合若由别的模型建立，宁可失败也不混维
    from app.rag.embedding_guard import ensure_metadata, guard_write

    ensure_metadata(store)
    guard_write(store)

    # 用显式向量写入，避免再次依赖集合的默认 embedding 函数
    store._collection.add(
        ids=ids,
        documents=documents,
        metadatas=metadatas,
        embeddings=embeddings_data,
    )

    actual_count = store._collection.count()
    probe = store._collection.query(query_embeddings=[embeddings_data[0]], n_results=2)

    # Chroma 1.5.x 的 HNSW 段是**异步刷盘**的：写入后立刻退出进程，
    # SQLite 里有 1437 条 embeddings，但 data_level0.bin / link_lists.bin
    # 还没落盘，下次打开就会 "Error loading hnsw index"。
    # 实测重新打开一次集合会触发补齐；这里做两轮"关闭 → 重开 → 查询"。
    del store
    import gc

    gc.collect()
    time.sleep(1.0)
    for _ in range(2):
        reopened = _build_chroma(chroma_dir, db_path)
        reopened._collection.count()
        reopened._collection.query(query_embeddings=[embeddings_data[0]], n_results=2)
        del reopened
        gc.collect()
        time.sleep(0.5)

    return {
        "papers": len({item["metadata"]["paper_id"] for item in chunks}),
        "chunks_generated": len(chunks),
        "vectors_added": len(ids),
        "collection_count": actual_count,
        "probe_hits": len(probe.get("ids", [[]])[0]),
        "elapsed_s": round(time.time() - started, 1),
        "warnings": warnings[:30],
        "warning_count": len(warnings),
    }


def restore(chroma_dir: Path, backup: Path) -> int:
    if not backup.exists():
        print(f"备份不存在：{backup}", file=sys.stderr)
        return 2
    if chroma_dir.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        failed = chroma_dir.with_name(f"{chroma_dir.name}-before-restore-{stamp}")
        chroma_dir.rename(failed)
        print(f"当前目录已改名：{failed}")
    shutil.copytree(backup, chroma_dir)
    print(f"已从备份恢复：{backup} -> {chroma_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="重建 Chroma 向量集合")
    parser.add_argument("--dry-run", action="store_true", help="在临时目录演练")
    parser.add_argument(
        "--chroma-dir", default=str(PROJECT_ROOT / "data" / "chroma"), help="目标 Chroma 目录"
    )
    parser.add_argument(
        "--db", default=str(PROJECT_ROOT / "data" / "database" / "paper_registry_v2.sqlite")
    )
    parser.add_argument(
        "--parsed", default=str(PROJECT_ROOT / "data" / "parsed"), help="解析产物目录"
    )
    parser.add_argument("--restore", default=None, help="从指定备份目录回滚")
    args = parser.parse_args()

    chroma_dir = Path(args.chroma_dir)
    if args.restore:
        return restore(chroma_dir, Path(args.restore))

    if args.dry_run:
        workdir = Path(tempfile.mkdtemp(prefix="paperflow-vector-rebuild-"))
        target = workdir / "chroma"
        print(f"[DRY RUN] 临时目录：{target}", flush=True)
    else:
        target = chroma_dir
        if target.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = target.with_name(f"{target.name}-before-rebuild-{stamp}")
            target.rename(backup)
            print(f"[备份] 原目录已改名：{backup}")
            print(f"[回滚] python tools/rebuild_vector_index.py --restore {backup}")

    try:
        stats = rebuild(target, Path(args.db), Path(args.parsed))
    except Exception as exc:
        print(f"\n❌ 重建失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print("\n" + "=" * 66)
    print(f"重建完成：{stats['vectors_added']} 个向量 / {stats['papers']} 篇论文")
    print(
        f"count={stats['collection_count']} probe_hits={stats['probe_hits']} "
        f"elapsed={stats['elapsed_s']}s warnings={stats['warning_count']}"
    )
    for item in stats["warnings"][:10]:
        print(f"  - {item}")
    print(f"目标目录：{target}")
    print("=" * 66)
    return 0 if stats["collection_count"] == stats["vectors_added"] and stats["probe_hits"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
