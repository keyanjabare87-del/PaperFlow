"""论文检索命令行入口。

用法示例
--------
检索（默认保存候选）::

    python -m app.discovery.run_search "multimodal alignment" \
        --year-from 2021 --year-to 2026 --limit 20

带完整条件::

    python -m app.discovery.run_search "multimodal sentiment analysis" \
        --year-from 2022 --year-to 2026 \
        --author "Zhou" --venue "CVPR" \
        --type conference-paper --oa-only --min-citations 5 \
        --sources arxiv,openalex,crossref --sort citations --limit 30

只看候选不写盘 / 输出 JSON::

    python -m app.discovery.run_search "transformer" --no-save --json

查看历史候选::

    python -m app.discovery.run_search --list-runs
    python -m app.discovery.run_search --show 20261201-211500-transformer

注意：本命令只做检索，**不下载任何 PDF、不写入本地文献库**。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .candidate_store import CandidateStore
from .config import DiscoveryConfig
from .schemas import (
    ALL_PAPER_TYPES,
    ALL_SOURCES,
    QueryValidationError,
    SearchQuery,
    SearchResult,
)
from .search_service import SearchService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.discovery.run_search",
        description="PaperFlow 论文检索（多源 / 去重 / 筛选 / 排序，仅保存候选）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "本命令不会下载 PDF，也不会写入 papers 表与向量库。\n"
            "候选结果保存在 data/candidates/ 下，可用 --list-runs / --show 查看。"
        ),
    )

    parser.add_argument("topic", nargs="?", help="研究主题或关键词（检索时必填）")

    parser.add_argument("--year-from", type=int, default=None, help="起始年份（含）")
    parser.add_argument("--year-to", type=int, default=None, help="结束年份（含）")
    parser.add_argument(
        "--author",
        action="append",
        default=None,
        metavar="NAME",
        help="作者过滤，可重复指定（任一命中即保留），如 --author Zhou --author Huang",
    )
    parser.add_argument("--venue", default=None, help="期刊或会议名（子串匹配），如 CVPR")
    parser.add_argument(
        "--type",
        dest="paper_type",
        choices=list(ALL_PAPER_TYPES),
        default=None,
        help="论文类型（规范化值）",
    )
    parser.add_argument("--limit", type=int, default=20, help="返回条数上限（1~200），默认 20")
    parser.add_argument(
        "--sources",
        default=None,
        help=f"数据源，逗号分隔，可选：{','.join(ALL_SOURCES)}；默认全部",
    )
    parser.add_argument("--oa-only", action="store_true", help="仅保留确认开放获取的论文")
    parser.add_argument(
        "--min-citations", type=int, default=None, help="最小被引次数（含）"
    )
    parser.add_argument(
        "--sort",
        dest="sort_by",
        choices=["relevance", "citations", "year"],
        default="relevance",
        help="排序方式，默认 relevance",
    )
    parser.add_argument("--no-save", action="store_true", help="只输出结果，不保存候选文件")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出完整结果")
    parser.add_argument("--quiet", action="store_true", help="不输出过程日志")

    parser.add_argument("--list-runs", action="store_true", help="列出历史候选检索")
    parser.add_argument("--show", metavar="RUN_ID", default=None, help="查看某次候选检索详情")

    return parser


def _setup_stdout() -> None:
    """尽量把标准输出切到 UTF-8，避免 Windows 控制台编码导致中文乱码。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _fmt(text: str | None, width: int) -> str:
    """截断并按显示宽度补空格（近似处理，中文按 2 宽计算会过于复杂，此处仅截断）。"""
    value = (text or "-").replace("\n", " ")
    return value if len(value) <= width else value[: width - 1] + "…"


def render_result(
    result: SearchResult,
    show_signals: bool = False,
    saved: bool = True,
) -> str:
    """把检索结果渲染为可读文本。"""
    lines: list[str] = []
    query = result.query

    lines.append("=" * 100)
    lines.append(f"检索主题 : {query.topic}")
    condition = []
    if query.year_from or query.year_to:
        condition.append(f"年份 {query.year_from or '起'}~{query.year_to or '今'}")
    if query.authors:
        condition.append(f"作者 {'/'.join(query.authors)}")
    if query.venue:
        condition.append(f"期刊/会议 {query.venue}")
    if query.paper_type:
        condition.append(f"类型 {query.paper_type}")
    if query.open_access_only:
        condition.append("仅 OA")
    if query.min_citation_count is not None:
        condition.append(f"被引≥{query.min_citation_count}")
    lines.append(f"检索条件 : {' | '.join(condition) if condition else '无附加条件'}")
    lines.append(f"数据源   : {', '.join(query.effective_sources)}")
    lines.append(
        f"召回/去重/返回 : {result.raw_count} / {result.deduped_count} / {len(result.papers)}"
        f"（合并 {len(result.merges)} 组，筛除 {len(result.drops)} 条）"
    )
    if saved:
        lines.append(f"候选文件 : {result.run_id}.json（未下载 PDF，未写入文献库）")
    else:
        lines.append("候选文件 : 未保存（--no-save），本次结果仅打印")

    if result.source_stats:
        lines.append("-" * 100)
        for stat in result.source_stats:
            lines.append(
                f"  {stat.source:<18} {stat.fetched:>3} 条  "
                f"{stat.requests_made} 次请求  {stat.elapsed_seconds:>5.1f}s"
            )

    if result.errors:
        lines.append("-" * 100)
        lines.append("失败的数据源：")
        for error in result.errors:
            retry_hint = "（可重试）" if error.retryable else ""
            lines.append(f"  · {error.source}: {error.error_type} {error.message[:120]}{retry_hint}")

    if result.notes:
        lines.append("-" * 100)
        for note in result.notes:
            lines.append(f"  提示：{note}")

    lines.append("=" * 100)

    if not result.papers:
        lines.append("没有符合条件的论文。")
        return "\n".join(lines)

    header = f"{'#':>3} {'年份':<5} {'类型':<16} {'被引':>6} {'OA':<3} {'库':<2} 标题"
    lines.append(header)
    lines.append("-" * 100)

    for index, paper in enumerate(result.papers, start=1):
        oa = "Y" if paper.is_open_access is True else ("?" if paper.is_open_access is None else "N")
        in_lib = "已" if paper.in_library else "-"
        lines.append(
            f"{index:>3} {paper.year or '-':<5} {paper.publication_type:<16} "
            f"{(paper.citation_count if paper.citation_count is not None else '-'):>6} "
            f"{oa:<3} {in_lib:<2} {_fmt(paper.title, 60)}"
        )
        detail = [
            f"      id={paper.paper_id}",
            f"来源={','.join(paper.sources) or '-'}",
        ]
        if paper.publication:
            detail.append(f"venue={_fmt(paper.publication, 40)}")
        if paper.doi:
            detail.append(f"doi={paper.doi}")
        if paper.arxiv_id:
            detail.append(f"arxiv={paper.arxiv_id}")
        detail.append(f"score={paper.rank_score:.3f}")
        lines.append("  " + "  ".join(detail))
        if show_signals and paper.rank_signals:
            signals = ", ".join(f"{k}={v:.2f}" for k, v in paper.rank_signals.items())
            lines.append(f"      signals: {signals}")

    lines.append("-" * 100)
    lines.append("提示：OA=Y 已确认开放获取 / ?=未知 / N=非开放获取；「库」列「已」表示本地文献库已有同标题论文。")
    return "\n".join(lines)


def _parse_sources(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items or None


def _run_list(store: CandidateStore) -> int:
    runs = store.list_runs()
    if not runs:
        print(f"暂无候选检索记录（目录：{store.directory}）")
        return 0

    print(f"候选检索记录（{store.directory}）")
    print("-" * 92)
    print(f"{'run_id':<44} {'创建时间':<21} {'条数':>4}  主题")
    print("-" * 92)
    for run in runs:
        print(
            f"{run['run_id']:<44} {str(run.get('created_at') or '-'):<21} "
            f"{run.get('returned_count', 0):>4}  {run.get('topic') or '-'}"
        )
    return 0


def _run_show(store: CandidateStore, run_id: str) -> int:
    payload = store.load(run_id)
    if not payload:
        print(f"未找到候选记录：{run_id}", file=sys.stderr)
        return 1

    summary = payload.get("summary") or {}
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    papers = payload.get("papers") or []
    print("-" * 100)
    for index, paper in enumerate(papers, start=1):
        print(
            f"{index:>3}. [{paper.get('paper_id')}] {paper.get('title')} "
            f"({paper.get('year') or '-'}) 来源={','.join(paper.get('sources') or [])}"
        )
        if paper.get("doi"):
            print(f"     doi={paper.get('doi')}  pdf={paper.get('pdf_url') or '-'}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    _setup_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)

    config = DiscoveryConfig.from_env()
    store = CandidateStore(config.candidates_dir)

    if args.list_runs:
        return _run_list(store)

    if args.show:
        return _run_show(store, args.show)

    if not args.topic:
        parser.error("缺少检索主题（或使用 --list-runs / --show）")

    try:
        query = SearchQuery(
            topic=args.topic,
            year_from=args.year_from,
            year_to=args.year_to,
            authors=args.author or [],
            venue=args.venue,
            paper_type=args.paper_type,
            limit=args.limit,
            sources=_parse_sources(args.sources),
            open_access_only=args.oa_only,
            min_citation_count=args.min_citations,
            sort_by=args.sort_by,
        )
    except QueryValidationError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2

    progress = None if (args.quiet or args.json) else (lambda message: print(message, flush=True))

    service = SearchService(config=config, store=store)
    result = service.search(query, save=not args.no_save, progress=progress)

    if args.json:
        payload = {
            **result.summary(),
            "papers": [paper.to_dict() for paper in result.papers],
            "merges": [merge.to_dict() for merge in result.merges],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print()
        print(
            render_result(
                result,
                show_signals=len(result.papers) <= 10,
                saved=not args.no_save,
            )
        )

    if result.papers:
        return 0
    # 全部源都失败时给出非零退出码，便于脚本判断
    if result.errors and len(result.errors) == len(query.effective_sources):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
