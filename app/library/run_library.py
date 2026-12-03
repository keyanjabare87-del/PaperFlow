"""文献库命令行。

设计取向：**默认只读、破坏性操作必须显式确认**。

- ``--list`` / ``--search`` / ``--hybrid`` / ``--show`` / ``--health`` / ``--stats`` 只读；
- ``--delete`` 默认只移除记录与向量、**保留 PDF 文件**，要连文件一起删得加 ``--delete-file``；
- ``--gc-orphans`` / ``--repair-vectors`` 默认只报告（dry-run），真正执行要加 ``--apply``。

这些默认值不是保守，而是因为"删除论文"在本地库上没有回收站：向量删了可以重建，
PDF 删了就没了。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from data.database.paper_registry import DB_PATH

from .library_service import LibraryService, decode_json_list
from .query import SORTS, LibraryQuery

_WIDTH = 78


# --------------------------------------------------------------------------- #
# 参数
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.library.run_library",
        description="PaperFlow 个人文献库：检索 / 详情 / 修改 / 删除 / 重解析 / 一致性体检",
    )
    parser.add_argument("query_text", nargs="?", default=None, help="语义检索内容（等同 --search）")

    read = parser.add_argument_group("浏览与检索")
    read.add_argument("--list", action="store_true", help="列出文献库")
    read.add_argument("--search", metavar="TEXT", default=None, help="向量语义检索")
    read.add_argument("--hybrid", metavar="TEXT", default=None, help="元数据 + 语义混合检索")
    read.add_argument("--k", type=int, default=5, metavar="N", help="语义检索返回条数")

    filters = parser.add_argument_group("筛选条件（可与检索组合）")
    filters.add_argument("--title", default="", help="标题模糊匹配")
    filters.add_argument("--exact", action="store_true", help="标题精确匹配")
    filters.add_argument("--author", default="", help="作者（部分姓名即可）")
    filters.add_argument("--year", type=int, default=None, help="年份")
    filters.add_argument("--year-from", type=int, default=None, help="起始年份")
    filters.add_argument("--year-to", type=int, default=None, help="结束年份")
    filters.add_argument("--category", default="", help="研究领域（分类名或 papers.category）")
    filters.add_argument("--method", default="", help="方法标签")
    filters.add_argument("--keyword", default="", help="关键词标签或论文关键词")
    filters.add_argument("--tag", default="", help="任意类型标签")
    filters.add_argument("--text", default="", help="标题/摘要/关键词全文")
    filters.add_argument("--status", default="", help="向量索引状态")
    filters.add_argument("--no-analysis", action="store_true", help="只看没有结构化分析的")
    filters.add_argument("--needs-review", action="store_true", help="只看待人工确认分类的")

    browse = parser.add_argument_group("列表选项")
    browse.add_argument("--sort", choices=SORTS, default="created", help="排序方式")
    browse.add_argument("--limit", type=int, default=20, metavar="N", help="返回条数")
    browse.add_argument("--offset", type=int, default=0, metavar="N", help="跳过条数")

    act = parser.add_argument_group("单篇操作")
    act.add_argument("--show", metavar="PAPER_ID", default=None, help="查看详情")
    act.add_argument("--update", metavar="PAPER_ID", default=None, help="修改元数据")
    act.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="配合 --update，可重复：--set year=2017 --set title=...",
    )
    act.add_argument("--delete", metavar="PAPER_ID", default=None, help="从文献库删除")
    act.add_argument("--delete-file", action="store_true", help="同时删除 PDF 文件")
    act.add_argument("--reparse", metavar="PAPER_ID", default=None, help="重新解析 PDF")
    act.add_argument("--parse-only", action="store_true", help="配合 --reparse：只解析不调模型")
    act.add_argument("--reclassify", metavar="PAPER_ID", default=None, help="重新分类")
    act.add_argument("--reindex", metavar="PAPER_ID", default=None, help="重建向量索引")

    diag = parser.add_argument_group("一致性")
    diag.add_argument("--health", action="store_true", help="一致性体检")
    diag.add_argument("--repair-vectors", action="store_true", help="回填缺失的 paper_id")
    diag.add_argument("--gc-orphans", action="store_true", help="清理无法归属的分块")
    diag.add_argument("--apply", action="store_true", help="真正执行（否则只报告）")
    diag.add_argument("--stats", action="store_true", help="库统计")

    misc = parser.add_argument_group("其他")
    misc.add_argument("--yes", action="store_true", help="跳过破坏性操作的确认")
    misc.add_argument("--db", default=None, help="SQLite 库路径")
    misc.add_argument("--parsed-dir", default=None, help="解析产物目录")
    misc.add_argument("--chroma-dir", default=None, help="Chroma 目录（默认 data/chroma，可指向副本做隔离验证）")
    misc.add_argument("--json", action="store_true", help="以 JSON 输出")

    return parser


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


# --------------------------------------------------------------------------- #
# 渲染
# --------------------------------------------------------------------------- #


def _truncate(text: Any, width: int) -> str:
    value = str(text if text is not None else "-").replace("\n", " ")
    if len(value) <= width:
        return value
    return value[: width - 1] + "…"


def _render_rows(items: Sequence[dict[str, Any]], total: int) -> str:
    if not items:
        return "没有匹配的论文。"

    lines = [
        f"{'#':>3}  {'paper_id':<15}{'年份':<6}{'标题':<44}{'状态':<10}分类",
        "-" * _WIDTH,
    ]
    for index, item in enumerate(items, start=1):
        path = item.get("class_path") or []
        category = " / ".join(str(part) for part in path) or item.get("category") or "-"
        lines.append(
            f"{index:>3}  {item.get('paper_id',''):<15}"
            f"{str(item.get('year') or '-'):<6}"
            f"{_truncate(item.get('title'), 44):<44}"
            f"{_truncate(item.get('index_status'), 10):<10}"
            f"{_truncate(category, 30)}"
        )
    lines.append("-" * _WIDTH)
    lines.append(f"共 {total} 条，显示 {len(items)} 条")
    return "\n".join(lines)


def _render_search(result: dict[str, Any], label: str) -> str:
    items = result.get("items") or []
    if not items:
        reason = result.get("error")
        return f"[{label}] 没有命中。" + (f"（{reason}）" if reason else "")

    lines = [f"[{label}] 查询：{result.get('query')}", "-" * _WIDTH]
    for index, item in enumerate(items, start=1):
        score = item.get("score", 0.0)
        marks = "+".join(item.get("matched_by") or [])
        lines.append(
            f"{index:>2}. [{item.get('year') or '----'}] {_truncate(item.get('title'), 62)}"
        )
        lines.append(
            f"    {item.get('paper_id')}｜score={score}｜{marks}"
            + (f"｜p{item['page']}" if item.get("page") else "")
        )
        if item.get("snippet"):
            lines.append(f"    {_truncate(item['snippet'], 150)}")
    lines.append("-" * _WIDTH)
    lines.append(
        f"命中 {len(items)} 篇"
        + (f"｜扫描 {result['scanned']} 个分块" if result.get("scanned") else "")
        + (f"｜无法归属 {result['unresolved']} 个分块" if result.get("unresolved") else "")
    )
    return "\n".join(lines)


def _render_detail(detail: dict[str, Any]) -> str:
    paper = detail["paper"]
    file_state = detail["file"]
    lines = [
        "=" * _WIDTH,
        f"{paper.get('title')}",
        "=" * _WIDTH,
        f"paper_id   : {paper.get('paper_id')}",
        f"作者       : {_truncate(paper.get('authors'), 120)}",
        f"年份       : {paper.get('year') or '-'}　页数: {paper.get('total_pages') or '-'}",
        f"关键词     : {_truncate(paper.get('keywords'), 120)}",
        f"文件       : {'存在' if file_state['exists'] else '缺失'}｜{file_state['path']}",
        f"             {file_state['size']} 字节" if file_state["exists"] else "             文件丢失！",
        f"索引状态   : {paper.get('index_status')}　向量分块: {detail.get('vector_chunks', 0)}",
        f"解析产物   : {'有' if detail.get('parsed', {}).get('exists') else '无'}"
        f"（{detail.get('parsed', {}).get('path', '')}）",
    ]

    analysis = detail.get("analysis")
    if analysis:
        lines.append(
            f"结构化分析 : {analysis.get('analysis_status')}"
            f"｜解析 {analysis.get('parse_status')}"
            f"｜字段 {analysis.get('filled_fields')}"
            f"｜证据 {'通过' if analysis.get('evidence_valid') else '未通过/未核验'}"
        )
    else:
        lines.append("结构化分析 : 无（可用 --reparse 生成）")

    classification = detail.get("classification")
    if classification:
        path = " / ".join(str(part) for part in classification.get("path_names") or [])
        lines.append(
            f"分类       : {path or '未分类'}｜置信度 {classification.get('confidence')}"
            f"｜状态 {classification.get('status')}"
            + ("｜待人工确认" if classification.get("needs_review") else "")
        )
        for reason in classification.get("review_reasons") or []:
            lines.append(f"              · {reason}")
    else:
        lines.append("分类       : 无（可用 --reclassify 生成）")

    tags = detail.get("tags") or {}
    if tags:
        for tag_type, values in tags.items():
            lines.append(f"{tag_type:<10} : {', '.join(values)}")
    else:
        lines.append("标签       : 无")

    download = detail.get("download")
    if download:
        lines.append(
            f"下载记录   : {download.get('download_status')}"
            f"｜来源 {download.get('download_source')}"
            f"｜许可 {download.get('license')}"
        )

    structured = detail.get("structured")
    if structured:
        lines.append("-" * _WIDTH)
        for name in ("research_problem", "methodology", "contributions", "limitations"):
            block = structured.get(name)
            if not block:
                continue
            lines.append(f"[{name}] {block.get('summary') or '-'}")
            for item in block.get("items") or []:
                lines.append(f"  · {_truncate(item, 140)}")
            if block.get("pages"):
                lines.append(f"  （页码 {block['pages']}）")
    lines.append("=" * _WIDTH)
    return "\n".join(lines)


def _render_health(report: dict[str, Any]) -> str:
    counts = report["counts"]
    vectors = report["vectors"]
    lines = [
        "=" * _WIDTH,
        f"文献库一致性体检：{'通过' if report['ok'] else '发现异常'}",
        "=" * _WIDTH,
        f"论文 {report['papers']} 篇｜向量 {vectors['total']} 条"
        f"（可归属 {vectors['resolved']}，无法归属 {vectors['orphan']}）",
        "",
        f"{'检查项':<22}{'数量':<8}说明",
        "-" * _WIDTH,
        f"{'文件丢失':<22}{counts['missing_file']:<8}记录在库但 PDF 不在磁盘",
        f"{'向量缺失':<22}{counts['vectors_missing']:<8}标记 indexed 但库里没有分块",
        f"{'状态错位':<22}{counts['status_mismatch']:<8}有分块但状态不是 indexed",
        f"{'孤儿分块':<22}{counts['orphan_vectors']:<8}无法归属到任何论文",
        f"{'重复分块':<22}{counts['duplicate_chunks']:<8}同一页同一序号出现多次",
    ]

    issues = report["issues"]
    if issues["missing_file"]:
        lines += ["", "文件丢失："]
        for item in issues["missing_file"][:10]:
            lines.append(f"  · {item['paper_id']} {_truncate(item['title'], 40)} → {item['file_path']}")
    if issues["vectors_missing"]:
        lines += ["", "向量缺失："]
        for item in issues["vectors_missing"][:10]:
            lines.append(f"  · {item['paper_id']} {_truncate(item['title'], 50)}")
    if issues["status_mismatch"]:
        lines += ["", "状态错位："]
        for item in issues["status_mismatch"][:10]:
            lines.append(
                f"  · {item['paper_id']} 状态={item['index_status']} 分块={item['chunks']}"
            )
    if issues["orphan_vectors"]:
        lines += ["", "孤儿分块（可用 --gc-orphans 查看/清理）："]
        for item in issues["orphan_vectors"][:10]:
            lines.append(f"  · {_truncate(item['key'], 60)}｜{item['chunks']} 条")
    if issues["duplicate_chunks"]:
        lines += ["", "重复分块（可用 --reindex 重建）："]
        for item in issues["duplicate_chunks"][:10]:
            lines.append(
                f"  · {item['paper_id']} p{item['page']} c{item['chunk_index']} × {item['count']}"
            )
    lines.append("=" * _WIDTH)
    return "\n".join(lines)


def _render_stats(stats: dict[str, Any]) -> str:
    vectors = stats.get("vectors") or {}
    lines = [
        "=" * _WIDTH,
        "文献库统计",
        "=" * _WIDTH,
        f"论文 {stats['papers']} 篇｜已结构化分析 {stats['analyzed']} 篇"
        f"｜待人工确认 {stats['needs_review']} 篇",
        f"向量 {vectors.get('total', 0)} 条（有 paper_id {vectors.get('with_paper_id', 0)}，"
        f"缺 paper_id {vectors.get('without_paper_id', 0)}）",
    ]

    def block(title: str, rows: Sequence[dict[str, Any]]) -> None:
        if not rows:
            return
        lines.append("")
        lines.append(f"{title}：")
        for row in rows:
            lines.append(f"  {str(row['value']):<26}{row['count']}")

    block("按年份", stats.get("by_year") or [])
    block("按索引状态", stats.get("by_index_status") or [])
    block("按一级分类", stats.get("by_l1") or [])
    block("按导入分类", stats.get("by_category") or [])
    lines.append("=" * _WIDTH)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #


def _parse_sets(items: Sequence[str]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"--set 需要 KEY=VALUE 格式，收到：{item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key == "year":
            if value == "":
                fields[key] = None
            else:
                fields[key] = int(value)
        else:
            fields[key] = value
    return fields


def _confirm(prompt: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not (sys.stdin and getattr(sys.stdin, "isatty", lambda: False)()):
        return False
    answer = input(f"{prompt} [y/N]：").strip().lower()
    return answer in {"y", "yes"}


def _build_query(args: argparse.Namespace) -> LibraryQuery:
    return LibraryQuery(
        title=args.title,
        title_exact=args.exact,
        author=args.author,
        year=args.year,
        year_from=args.year_from,
        year_to=args.year_to,
        category=args.category,
        method=args.method,
        keyword=args.keyword,
        tag=args.tag,
        text=args.text,
        index_status=args.status,
        has_analysis=False if args.no_analysis else None,
        sort=args.sort,
        limit=args.limit,
        offset=args.offset,
    )


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #


def main(argv: Sequence[str] | None = None) -> int:
    _setup_stdout()
    args = build_parser().parse_args(argv)

    db_path = Path(args.db) if args.db else DB_PATH
    if not db_path.exists():
        print(f"文献库不存在：{db_path}", file=sys.stderr)
        return 2

    service = LibraryService(
        db_path=db_path,
        parsed_dir=args.parsed_dir,
        chroma_dir=args.chroma_dir,
    )

    try:
        return _dispatch(service, args)
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2


def _dispatch(service: LibraryService, args: argparse.Namespace) -> int:
    # ---------------- 单篇：详情 ---------------- #
    if args.show:
        detail = service.detail(args.show)
        if args.json:
            print(json.dumps(detail, ensure_ascii=False, indent=2, default=str))
        elif not detail.get("success"):
            print(detail.get("error"), file=sys.stderr)
            return 1
        else:
            print(_render_detail(detail))
        return 0 if detail.get("success") else 1

    # ---------------- 单篇：改 ---------------- #
    if args.update:
        fields = _parse_sets(args.set)
        result = service.update_metadata(args.update, fields)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        elif result.get("success"):
            changed = result.get("changed") or {}
            if changed:
                print("已更新：" + "，".join(f"{k}={v}" for k, v in changed.items()))
                if result.get("synced"):
                    print("同步：" + "，".join(f"{k}×{v}" for k, v in result["synced"].items()))
            else:
                print(result.get("message", "没有变化"))
        else:
            print(f"失败：{result.get('error')}", file=sys.stderr)
            return 1
        return 0 if result.get("success") else 1

    # ---------------- 单篇：删 ---------------- #
    if args.delete:
        paper = service.registry.get_paper(args.delete) or {}
        if not paper:
            print(f"未找到论文：{args.delete}", file=sys.stderr)
            return 1
        hint = "（含 PDF 文件）" if args.delete_file else "（保留 PDF 文件）"
        if not _confirm(f"确认删除 {args.delete} {paper.get('title')!r} {hint}？", args.yes):
            print("已取消。非交互环境请加 --yes。")
            return 1
        result = service.delete(args.delete, delete_file=args.delete_file)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        elif result.get("success"):
            print(
                f"已删除：向量 {result['vectors_removed']} 条"
                f"｜数据行 {sum(result['rows_removed'].values())} 行"
                + ("｜PDF 已删除" if result["file_removed"] else "")
                + ("｜解析产物已删除" if result["parsed_removed"] else "")
            )
            for path in result.get("kept_files") or []:
                print(f"  保留文件：{path}")
        else:
            print(f"失败：{result.get('error')}", file=sys.stderr)
            return 1
        return 0 if result.get("success") else 1

    # ---------------- 单篇：重解析 / 重分类 / 重建索引 ---------------- #
    if args.reparse:
        if args.parse_only:
            print(f"[只解析] {args.reparse} …（不调用模型）")
        else:
            print(f"[解析+分析] {args.reparse} …（需调用本地模型，约 1~3 分钟，请勿中断）")
        result = service.reparse(args.reparse, analyze=not args.parse_only)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        elif result.get("success"):
            if result.get("mode") == "parse-only":
                print(
                    f"解析完成：{result['pages']} 页｜{result['sections']} 章节"
                    f"｜{result['references']} 条参考文献"
                    + ("｜需要 OCR" if result.get("needs_ocr") else "")
                )
            else:
                print(
                    f"分析完成：字段 {result.get('filled_fields')}"
                    f"｜证据 {result.get('evidence_passed')}/{result.get('evidence_total')}"
                    f"｜{result.get('elapsed_seconds')}s"
                )
        else:
            print(f"失败：{result.get('error')}", file=sys.stderr)
            return 1
        return 0 if result.get("success") else 1

    if args.reclassify:
        result = service.reclassify(args.reclassify)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        elif result.get("success"):
            print(f"分类：{result.get('path')}｜置信度 {result.get('confidence')}")
        else:
            print(f"未完成：{result.get('error') or result.get('hint')}", file=sys.stderr)
            return 1
        return 0 if result.get("success") else 1

    if args.reindex:
        result = service.reindex(args.reindex)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        elif result.get("success"):
            print(
                f"重建完成：清理旧向量 {result['vectors_removed']} 条"
                f"｜写入 {result['vectors_added']} 条（跳过重复 {result['skipped']}）"
            )
        else:
            print(f"失败：{result.get('error')}", file=sys.stderr)
            return 1
        return 0 if result.get("success") else 1

    # ---------------- 一致性 ---------------- #
    if args.health:
        report = service.health()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        else:
            print(_render_health(report))
        return 0 if report["ok"] else 1

    if args.repair_vectors:
        result = service.repair_vectors(apply=args.apply)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            print(
                f"可回填 {result['candidates']} 个分块｜无法归属 {result['skipped']} 个"
                + (f"｜已更新 {result['updated']} 个" if result["applied"] else "（未执行，加 --apply 生效）")
            )
            for sample in result["skipped_samples"]:
                print(f"  · 跳过 {sample['label']}（{sample['chunks']} 块）")
        return 0 if not result.get("error") else 1

    if args.gc_orphans:
        result = service.gc_orphans(apply=args.apply)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            print(
                f"孤儿分块 {result['orphan_chunks']} 个"
                + (f"｜已删除 {result['deleted']} 个" if result["applied"] else "（未执行，加 --apply 生效）")
            )
            for sample in result["samples"]:
                print(f"  · {sample['label']}（{sample['chunks']} 块）")
        return 0 if not result.get("error") else 1

    if args.stats:
        stats = service.stats()
        if args.json:
            print(json.dumps(stats, ensure_ascii=False, indent=2, default=str))
        else:
            print(_render_stats(stats))
        return 0

    # ---------------- 检索 ---------------- #
    query = _build_query(args)

    if args.hybrid:
        result = service.hybrid_search(args.hybrid, k=args.k, query=query)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            print(_render_search(result, "混合检索"))
        return 0

    semantic_text = args.search or args.query_text
    if semantic_text:
        if args.needs_review:
            result = _semantic_with_review(service, semantic_text, query, args.k)
        else:
            result = service.semantic_search(semantic_text, k=args.k, query=query)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            print(_render_search(result, "语义检索"))
        return 0

    result = service.search(query)
    if args.needs_review:
        result["items"] = [item for item in result["items"] if item.get("class_needs_review")]
        result["total"] = len(result["items"])
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(_render_rows(result["items"], result["total"]))
        conditions = {
            key: value
            for key, value in query.describe().items()
            if key not in ("sort", "limit", "offset") and value not in ("", None, False)
        }
        if conditions:
            print("筛选：" + "，".join(f"{key}={value}" for key, value in conditions.items()))
    return 0


def _semantic_with_review(
    service: LibraryService, text: str, query: LibraryQuery, k: int
) -> dict[str, Any]:
    """语义检索 + 「待人工确认」筛选（该条件不在 SQL 里，取回后过滤）。"""
    result = service.semantic_search(text, k=max(k * 4, 20), query=query)
    filtered = []
    for item in result.get("items") or []:
        detail = service.classification_store.get(item["paper_id"]) or {}
        if detail.get("needs_review"):
            item["needs_review"] = True
            item["class_path"] = decode_json_list(detail.get("path_names"))
            filtered.append(item)
    result["items"] = filtered[:k]
    return result


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
