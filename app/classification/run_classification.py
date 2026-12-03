"""论文分类命令行入口。

用法
----
::

    # 查看分类体系（确认 taxonomy.yaml 能被正确解析）
    python -m app.classification.run_classification --taxonomy

    # 单篇分类（需先有阶段 3 的分析结果）
    python -m app.classification.run_classification --paper-id P-9c7de4a7b12a

    # 批量分类库中尚未分类的论文
    python -m app.classification.run_classification --pending --limit 5

    # 没有分析结果时，允许仅凭标题/摘要降级分类（结果一律进人工确认）
    python -m app.classification.run_classification --pending --title-only

    # 人工确认 / 修改（保存为最终结果）
    python -m app.classification.run_classification --review-ok P-9c7de4a7b12a
    python -m app.classification.run_classification --edit P-9c7de4a7b12a \
        --l1 "Machine Learning" --l2 "Deep Learning" \
        --keywords "multimodal alignment, sentiment analysis" \
        --add-methods "Cross-Attention" --note "模型把方向判成了 IR，实际是多模态"

    # 查询
    python -m app.classification.run_classification --review
    python -m app.classification.run_classification --status
    python -m app.classification.run_classification --show P-9c7de4a7b12a
    python -m app.classification.run_classification --by-category "Machine Learning"
    python -m app.classification.run_classification --by-tag Transformer
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .category_schema import TaxonomyError, load_taxonomy
from .classification_service import ClassificationOutcome, ClassificationService
from .classifier import PaperClassifier
from .store import ClassificationStore
from .tag_generator import TAG_APPLICATION, TAG_KEYWORD, TAG_METHOD, TAG_TYPE_LABELS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.classification.run_classification",
        description="PaperFlow 论文自动分类与标签管理（受控体系 + Qwen3）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "分类只能从 config/taxonomy.yaml 中选择；模型自创的分类会被标记为待人工确认。\n"
            "人工修改会保留机器原始结果（auto_*），便于评估分类器表现。"
        ),
    )

    target = parser.add_argument_group("处理对象")
    target.add_argument("--paper-id", help="单篇论文 ID（P- 开头）")
    target.add_argument("--pending", action="store_true", help="批量分类尚未分类的论文")
    target.add_argument("--limit", type=int, default=None, help="批量数量上限")

    options = parser.add_argument_group("分类选项")
    options.add_argument("--force", action="store_true", help="忽略已有结果，重新分类")
    options.add_argument("--title-only", action="store_true",
                         help="无分析结果时允许仅用标题/摘要分类（结果进人工确认）")
    options.add_argument("--max-retries", type=int, default=1, help="JSON 失败后的重试次数")
    options.add_argument("--threshold", type=float, default=None,
                         help="置信度阈值，低于该值标记待确认（默认 0.6）")
    options.add_argument("--taxonomy", default=None, help="分类体系文件路径（默认 config/taxonomy.yaml）")

    edit = parser.add_argument_group("人工修改（保存为最终结果）")
    edit.add_argument("--edit", metavar="PAPER_ID", help="修改指定论文的分类/标签")
    edit.add_argument("--l1", help="一级分类（名称或 id）")
    edit.add_argument("--l2", help="二级分类（名称或 id）")
    edit.add_argument("--l3", help="三级分类（名称或 id）")
    edit.add_argument("--keywords", help="替换关键词标签，逗号分隔")
    edit.add_argument("--methods", help="替换方法标签，逗号分隔")
    edit.add_argument("--applications", help="替换应用领域标签，逗号分隔")
    edit.add_argument("--add-keywords", help="追加关键词标签，逗号分隔")
    edit.add_argument("--add-methods", help="追加方法标签，逗号分隔")
    edit.add_argument("--add-applications", help="追加应用领域标签，逗号分隔")
    edit.add_argument("--remove-tags", help="删除标签（三种类型一并删除），逗号分隔")
    edit.add_argument("--note", default="", help="修改说明（留痕）")
    edit.add_argument("--review-ok", metavar="PAPER_ID", help="仅标记为已人工确认，不改内容")

    query = parser.add_argument_group("查询")
    query.add_argument("--show-taxonomy", action="store_true", help="打印分类体系大纲")
    query.add_argument("--review", action="store_true", help="列出待人工确认的论文")
    query.add_argument("--status", action="store_true", help="整体统计")
    query.add_argument("--show", metavar="PAPER_ID", help="查看单篇分类详情")
    query.add_argument("--by-category", metavar="L1", help="按一级分类列出论文")
    query.add_argument("--by-tag", metavar="TAG", help="按标签列出论文")

    infra = parser.add_argument_group("环境")
    infra.add_argument("--db", default=None, help="数据库路径（默认与 papers 同库）")
    infra.add_argument("--parsed-dir", default=None, help="阶段 3 解析产物目录")
    infra.add_argument("--json", action="store_true", help="以 JSON 输出")

    return parser


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _split_list(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


def _render_outcome(outcome: ClassificationOutcome) -> str:
    flag = "待确认" if outcome.needs_review else "已确定"
    if outcome.skipped:
        flag = "跳过"
    elif outcome.error_message:
        flag = "失败"
    line = (
        f"  [{flag}] {outcome.paper_id}｜{outcome.path_display} "
        f"(conf={outcome.confidence:.2f}) "
        f"标签 {outcome.keyword_count}/{outcome.method_count}/{outcome.application_count} "
        f"｜{outcome.title[:48]}"
    )
    if outcome.error_message:
        line += f"\n         ↳ {outcome.error_message[:160]}"
    for reason in outcome.review_reasons[:3]:
        line += f"\n         ↳ {reason[:160]}"
    return line


def _render_record(record: dict) -> str:
    tags = record.get("tags") or []
    lines = [
        "=" * 92,
        f"论文    : {record.get('title')}",
        f"paper_id: {record.get('paper_id')}   状态: {record.get('status')}",
        f"分类    : {' / '.join(record.get('path_names') or []) or '（未分类）'}",
        f"置信度  : {float(record.get('confidence') or 0):.2f}"
        + ("   待人工确认" if record.get("needs_review") else ""),
    ]
    if record.get("additional_paths"):
        for path in record["additional_paths"]:
            lines.append(f"附加分类: {' / '.join(path)}")
    if record.get("auto_path_ids"):
        auto_names = record.get("auto_path_names") or [
            name for name in (record.get("auto_l1"), record.get("auto_l2")) if name
        ]
        auto = " / ".join(auto_names) or "（机器未给出可解析分类）"
        lines.append(f"机器原始: {auto}（自动置信度 {float(record.get('auto_confidence') or 0):.2f}）")
    if record.get("reasoning"):
        lines.append(f"分类理由: {record['reasoning'][:300]}")
    lines.append("-" * 92)
    for tag_type in (TAG_KEYWORD, TAG_METHOD, TAG_APPLICATION):
        items = [t for t in tags if t["tag_type"] == tag_type]
        label = TAG_TYPE_LABELS.get(tag_type, tag_type)
        if not items:
            lines.append(f"{label:<6}: ——")
            continue
        rendered = ", ".join(f"{t['tag']}({t['source']})" for t in items)
        lines.append(f"{label:<6}: {rendered}")
    if record.get("review_reasons"):
        lines.append("-" * 92)
        # 人工确认后 needs_review=0，但历史原因仍保留（审计用），不能再说"待确认"
        label = "待确认原因" if record.get("needs_review") else "历史待确认原因"
        for reason in record["review_reasons"]:
            lines.append(f"  {label}: {reason}")
    if record.get("review_note"):
        lines.append(f"  人工备注: {record['review_note']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    _setup_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        taxonomy = load_taxonomy(args.taxonomy)
    except (FileNotFoundError, TaxonomyError) as exc:
        print(f"分类体系加载失败：{exc}", file=sys.stderr)
        return 2

    # ---- 体系 ----
    if args.show_taxonomy:
        stats = taxonomy.statistics()
        print(f"体系：{taxonomy.name}（v{taxonomy.version}）")
        print(f"文件：{taxonomy.source_path}")
        print(f"节点：{stats}")
        print("-" * 60)
        print(taxonomy.to_prompt_outline())
        return 0

    classifier = PaperClassifier(taxonomy=taxonomy) if args.threshold is None else PaperClassifier(
        taxonomy=taxonomy, confidence_threshold=args.threshold
    )

    store = ClassificationStore(args.db)
    from app.analysis.store import AnalysisStore

    analysis_store = AnalysisStore(
        db_path=args.db, parsed_dir=Path(args.parsed_dir) if args.parsed_dir else None
    )
    # 与 --db 保持一致：否则副本库里的论文标题会从生产库读取
    from data.database.paper_registry import PaperRegistry

    service = ClassificationService(
        taxonomy=taxonomy,
        classifier=classifier,
        store=store,
        analysis_store=analysis_store,
        registry=PaperRegistry(args.db) if args.db else None,
    )

    # ---- 人工修改 ----
    if args.edit:
        result = service.edit(
            args.edit,
            l1=args.l1,
            l2=args.l2,
            l3=args.l3,
            keywords=_split_list(args.keywords),
            methods=_split_list(args.methods),
            applications=_split_list(args.applications),
            add_keywords=_split_list(args.add_keywords),
            add_methods=_split_list(args.add_methods),
            add_applications=_split_list(args.add_applications),
            remove_tags=_split_list(args.remove_tags),
            note=args.note,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            print(result["message"])
            if result.get("record"):
                print(_render_record(result["record"]))
        return 0 if result["success"] else 1

    if args.review_ok:
        result = service.edit(args.review_ok, mark_reviewed=True, note=args.note)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            print(result["message"])
            if result.get("record"):
                print(_render_record(result["record"]))
        return 0 if result["success"] else 1

    # ---- 查询 ----
    if args.status:
        payload = service.status()
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        else:
            tax = payload["taxonomy"]
            stats = payload["stats"]
            print(f"文献库论文数：{payload['registry_total']}")
            print(f"已分类      ：{payload['classified']}")
            print(f"待人工确认  ：{stats['needs_review']}")
            print(f"分类体系    ：{tax['name']} v{tax['version']}（{tax['nodes']} 个节点）")
            print("状态分布：")
            for status, count in (stats["by_status"] or {}).items():
                print(f"  {status:<10} {count}")
            print("一级分类分布：")
            for name, count in (stats["by_l1"] or {}).items():
                print(f"  {name:<32} {count}")
            if stats["top_tags"]:
                print("高频标签：")
                for item in stats["top_tags"][:10]:
                    print(f"  {item['tag']:<32} {item['type']:<10} {item['count']}")
        return 0

    if args.show:
        record = service.store.get(args.show)
        if record is None:
            print(f"未找到 {args.show} 的分类记录", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2, default=str))
        else:
            print(_render_record(record))
        return 0

    if args.review:
        records = service.review_queue(limit=args.limit or 20)
        if not records:
            print("没有待人工确认的论文")
            return 0
        if args.json:
            print(json.dumps(records, ensure_ascii=False, indent=2, default=str))
        else:
            print(f"待人工确认（{len(records)} 篇，按置信度升序）")
            for record in records:
                print(
                    f"  {record['paper_id']}  conf={float(record.get('confidence') or 0):.2f}  "
                    f"{' / '.join(record.get('path_names') or []) or '（未分类）':<36} "
                    f"{(record.get('title') or '')[:40]}"
                )
                for reason in (record.get("review_reasons") or [])[:2]:
                    print(f"      ↳ {reason[:120]}")
        return 0

    if args.by_category:
        records = service.list_by_category(args.by_category, limit=args.limit or 50)
        if not records:
            print(f"一级分类「{args.by_category}」下没有论文")
            return 0
        for record in records:
            print(
                f"  {record['paper_id']}  {' / '.join(record.get('path_names') or []):<40} "
                f"{(record.get('title') or '')[:50]}"
            )
        return 0

    if args.by_tag:
        records = service.list_by_tag(args.by_tag, limit=args.limit or 50)
        if not records:
            print(f"没有带标签「{args.by_tag}」的论文")
            return 0
        for record in records:
            print(
                f"  {record['paper_id']}  {' / '.join(record.get('path_names') or []):<40} "
                f"{(record.get('title') or '')[:50]}"
            )
        return 0

    # ---- 分类 ----
    if not (args.paper_id or args.pending):
        parser.error("请指定 --paper-id 或 --pending（或使用查询类参数）")

    if args.pending:
        def progress(outcome: ClassificationOutcome) -> None:
            print(_render_outcome(outcome), flush=True)

        outcomes = service.classify_pending(
            limit=args.limit,
            force=args.force,
            max_retries=args.max_retries,
            allow_title_only=args.title_only,
            progress=None if args.json else progress,
        )
        if args.json:
            print(json.dumps([item.to_dict() for item in outcomes], ensure_ascii=False, indent=2))
        else:
            ok = sum(1 for item in outcomes if item.ok)
            review = sum(1 for item in outcomes if item.needs_review)
            failed = sum(1 for item in outcomes if item.error_message)
            skipped = sum(1 for item in outcomes if item.skipped)
            print()
            print(
                f"合计 {len(outcomes)} 篇：成功 {ok}（其中待确认 {review}），"
                f"失败 {failed}，跳过 {skipped}"
            )
        return 0

    outcome = service.classify(
        args.paper_id,
        force=args.force,
        max_retries=args.max_retries,
        allow_title_only=args.title_only,
    )
    if args.json:
        print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
        return 0 if outcome.ok else 1

    print(_render_outcome(outcome))
    if outcome.ok:
        record = service.store.get(args.paper_id)
        if record:
            print(_render_record(record))
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
