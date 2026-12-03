"""索引一致性诊断与有限修复（默认只读）。

用法::

    # 只读诊断（推荐先跑这个）
    python tools/check_index_consistency.py

    # 补齐 Chroma 集合元数据（模型/维度；非破坏，不删向量）
    python tools/check_index_consistency.py --fix-metadata

    # 为"有 Registry、无向量"的论文补建索引（**默认 dry-run**）
    python tools/check_index_consistency.py --reindex-missing
    python tools/check_index_consistency.py --reindex-missing --apply

安全约束
--------
- 不删除任何向量、不删除论文记录；
- 重复分块 / 孤儿向量只报告，修复需显式对单篇调用 ``POST /papers/{id}/reindex``；
- ``--apply`` 必须显式给出，否则只打印计划。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _print_human(health: dict) -> None:
    print("索引一致性诊断")
    print("=" * 56)
    print(f"论文数：{health['papers']}")
    vectors = health["vectors"]
    print(
        f"向量：总计 {vectors['total']}｜可归属 {vectors['resolved']}｜孤儿 {vectors['orphan']}"
    )
    counts = health["counts"]
    for name, label in (
        ("missing_file", "PDF 缺失"),
        ("vectors_missing", "状态为 indexed 但无向量"),
        ("status_mismatch", "有向量但状态未标记"),
        ("orphan_vectors", "孤儿向量（无法归属）"),
        ("duplicate_chunks", "重复分块（同页同序号）"),
    ):
        print(f"  - {label}: {counts.get(name, 0)}")

    issues = health["issues"]
    if issues["vectors_missing"]:
        print("\n缺向量（可用 --reindex-missing 补建）：")
        for item in issues["vectors_missing"][:20]:
            print(f"  · {item['paper_id']}  {item['title'][:60]}")
    if issues["status_mismatch"]:
        print("\n状态未标记（有向量但 index_status 不是 indexed）：")
        for item in issues["status_mismatch"][:20]:
            print(
                f"  · {item['paper_id']}  status={item['index_status']}  chunks={item['chunks']}"
            )
    if issues["orphan_vectors"]:
        print("\n孤儿向量（不自动删除；确认来源后手动处理）：")
        for item in issues["orphan_vectors"][:10]:
            print(f"  · {item['chunks']:>4} 块  {item['key'][:90]}")
    if issues["duplicate_chunks"]:
        print("\n重复分块（建议对单篇 POST /papers/{id}/reindex；本工具不删除）：")
        for item in issues["duplicate_chunks"][:10]:
            print(
                f"  · {item['paper_id']}  page={item['page']}  chunk={item['chunk_index']}"
                f"  出现 {item['count']} 次"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="PaperFlow 索引一致性诊断")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--fix-metadata", action="store_true", help="补齐 Chroma 集合元数据")
    parser.add_argument(
        "--reindex-missing", action="store_true", help="为缺向量的论文补建索引（默认 dry-run）"
    )
    parser.add_argument("--apply", action="store_true", help="配合 --reindex-missing 实际执行")
    parser.add_argument("--limit", type=int, default=20, help="单次最多处理论文数")
    args = parser.parse_args()

    from app.library.library_service import LibraryService

    service = LibraryService()

    if args.fix_metadata:
        from app.rag.embedding_guard import describe, ensure_metadata

        before = describe()
        metadata = ensure_metadata()
        after = describe()
        payload = {"before": before, "metadata": metadata, "after": after}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("集合元数据已补齐：")
            print(json.dumps(metadata, ensure_ascii=False, indent=2))
            print(f"需要重建索引：{after['needs_reindex']}")
        return 0

    health = service.health()

    if args.reindex_missing:
        targets = [item["paper_id"] for item in health["issues"]["vectors_missing"]][
            : max(1, args.limit)
        ]
        plan = {"targets": targets, "apply": bool(args.apply), "results": []}
        if not args.apply:
            print("补建索引计划（dry-run；加 --apply 执行）：")
            for paper_id in targets:
                paper = service.registry.get_paper(paper_id) or {}
                print(f"  · {paper_id}  {str(paper.get('title') or '')[:70]}")
            if not targets:
                print("  没有需要补建的论文。")
            return 0
        for paper_id in targets:
            result = service.ensure_indexed(paper_id)
            plan["results"].append({"paper_id": paper_id, **result})
            state = "跳过" if result.get("skipped") else ("成功" if result.get("success") else "失败")
            print(f"  · {paper_id}: {state}  {result.get('error') or ''}")
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    if args.json:
        print(json.dumps(health, ensure_ascii=False, indent=2))
    else:
        _print_human(health)
    return 0 if health.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
