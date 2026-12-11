"""把现有 Chroma 向量库迁移到可用的 ASCII 路径。

背景见 ``app/core/paths.py``：Chroma 1.5.x 的 HNSW 段无法从非 ASCII 路径加载，
项目位于中文目录时向量库必须迁移到 ``%LOCALAPPDATA%/PaperFlow/chroma``。

行为
----
- 源目录 = ``<项目>/data/chroma``（可用 ``--source`` 覆盖）；
- 目标目录 = ``app.core.paths.resolve_chroma_dir()``（可用 ``--target`` 覆盖）；
- **复制而非移动**：源目录保留，确认无误后可自行删除；
- 迁移前验证源库是否可读；不可读时提示先跑 ``tools/rebuild_vector_index.py``；
- 迁移后校验条目数与一次真实查询。

用法::

    python tools/migrate_chroma_dir.py
    python tools/migrate_chroma_dir.py --dry-run
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def probe(path: Path) -> tuple[bool, int, str]:
    """返回 (可读, 条目数, 错误信息)。"""
    if not path.exists():
        return False, 0, "目录不存在"
    try:
        import chromadb

        from app.rag.vector_store import COLLECTION_NAME

        client = chromadb.PersistentClient(path=str(path))
        collection = client.get_collection(COLLECTION_NAME)
        return True, collection.count(), ""
    except Exception as exc:  # noqa: BLE001 - 诊断用，错误信息要原样展示
        return False, 0, f"{type(exc).__name__}: {exc}"


def main() -> int:
    from app.core.paths import CHROMA_DIR, is_ascii_path, resolve_chroma_dir

    parser = argparse.ArgumentParser(description="迁移 Chroma 向量库到 ASCII 路径")
    parser.add_argument("--source", default=str(PROJECT_ROOT / "data" / "chroma"))
    parser.add_argument("--target", default=str(resolve_chroma_dir()))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    source = Path(args.source)
    target = Path(args.target)

    print(f"源目录  : {source}")
    print(f"目标目录: {target}（ASCII={is_ascii_path(target)}）")

    if not is_ascii_path(target):
        print("❌ 目标路径仍含非 ASCII 字符，Chroma 无法加载", file=sys.stderr)
        return 2
    if source.resolve() == target.resolve():
        print("源与目标相同，无需迁移")
        return 0

    ok, count, error = probe(source)
    print(f"源库可读: {ok}，条目数: {count}" + (f"，错误: {error[:120]}" if error else ""))
    if not ok and not (source / "chroma.sqlite3").exists():
        print("❌ 源库不可读且没有 chroma.sqlite3，请先运行 tools/rebuild_vector_index.py", file=sys.stderr)
        return 1
    if not ok:
        # 中文路径下必然不可读——这正是迁移的目的。数据本身可能完好，
        # 以「复制到 ASCII 路径后能否打开」为准，而不是以源路径可读为准。
        print("提示：源路径不可读（符合非 ASCII 路径问题预期），继续复制并在目标路径验证")

    if args.dry_run:
        print("[DRY RUN] 未写入任何文件")
        return 0

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        backup = target.with_name(f"{target.name}-before-migrate-{__import__('time').strftime('%Y%m%d-%H%M%S')}")
        target.rename(backup)
        print(f"已有目标目录已改名备份：{backup}")

    shutil.copytree(source, target)
    print(f"已复制 {source} -> {target}")

    ok2, count2, error2 = probe(target)
    if not ok2:
        print(f"❌ 迁移后仍不可读：{error2[:160]}", file=sys.stderr)
        print("   请运行 tools/rebuild_vector_index.py 重新生成向量", file=sys.stderr)
        return 1
    if ok and count2 != count:
        print(f"❌ 条目数不一致：源 {count} -> 目标 {count2}", file=sys.stderr)
        return 1

    # 再做一次真实查询，确认 HNSW 段能加载
    try:
        import chromadb

        from app.rag.vector_store import COLLECTION_NAME, embeddings

        client = chromadb.PersistentClient(path=str(target))
        collection = client.get_collection(COLLECTION_NAME)
        vector = embeddings.embed_query("attention mechanism")
        result = collection.query(query_embeddings=[vector], n_results=2)
        hits = len(result["ids"][0])
    except Exception as exc:  # noqa: BLE001
        print(f"❌ 迁移后查询失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print("\n" + "=" * 60)
    print(f"迁移完成：{count2} 条向量，查询命中 {hits} 条")
    print(f"目标目录：{target}")
    print("源目录仍保留，确认无误后可自行删除。")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
