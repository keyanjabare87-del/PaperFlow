"""论文下载命令行入口。

用法
----
::

    # 按某次检索结果批量下载（最常用）
    python -m app.download.run_download --run-id 20261201-212602-multimodal-alignment --limit 5

    # 先空跑：只做「来源优先级 + 开放获取校验」，不发请求、不写文件
    python -m app.download.run_download --run-id <run_id> --dry-run

    # 单篇（按候选 ID，在候选存档中查找）
    python -m app.download.run_download --candidate C-5f67931d966e

    # 指定候选文件
    python -m app.download.run_download --candidates data/candidates/xxx.json --limit 10

    # 强制重下 / 重试失败
    python -m app.download.run_download --run-id <run_id> --force
    python -m app.download.run_download --retry-failed

    # 状态查询
    python -m app.download.run_download --status
    python -m app.download.run_download --status C-5f67931d966e
    python -m app.download.run_download --list unavailable

    # 回收进程中断遗留的 downloading 记录
    python -m app.download.run_download --reset-stale 30

本命令只下载与记录状态，**不解析 PDF 内容**。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from ..discovery.candidate_store import CandidateStore
from ..discovery.schemas import PaperMetadata
from .config import LAYOUTS, DownloadConfig
from .download_manager import ALL_STATUSES, DownloadManager
from .download_service import DownloadResult, DownloadService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.download.run_download",
        description="PaperFlow 论文下载（仅合法开放获取 PDF，含状态管理）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "合规声明：本工具不绕过付费墙、登录或访问控制。\n"
            "非开放获取、链接失效、被访问控制拒绝的论文一律记为 unavailable。\n"
            "本工具不解析 PDF 内容。"
        ),
    )

    source = parser.add_argument_group("下载对象（三选一）")
    source.add_argument("--run-id", help="按候选检索记录批量下载（data/candidates/<run_id>.json）")
    source.add_argument("--candidates", help="直接指定候选 JSON 文件路径")
    source.add_argument("--candidate", help="单个候选 ID（C-开头），在候选存档中查找")

    query = parser.add_argument_group("查询与维护")
    query.add_argument("--status", nargs="?", const="", metavar="CANDIDATE_ID",
                       help="查看状态：不带值为整体统计，带候选 ID 为单篇详情")
    query.add_argument("--list", dest="list_status", choices=list(ALL_STATUSES),
                       help="列出指定状态的下载记录")
    query.add_argument("--retry-failed", action="store_true", help="重试所有 failed 记录")
    query.add_argument("--reset-stale", type=int, nargs="?", const=60, metavar="MINUTES",
                       help="把超时未更新的 downloading 记录置为 failed（默认 60 分钟）")

    options = parser.add_argument_group("下载选项")
    options.add_argument("--limit", type=int, default=None, help="最多处理多少篇")
    options.add_argument("--force", action="store_true", help="忽略已有状态，强制重新下载")
    options.add_argument("--dry-run", action="store_true",
                         help="只做来源解析与开放性校验，不下载、不写文件")
    options.add_argument("--workers", type=int, default=None, help="并发数（1~4，默认取配置）")
    options.add_argument("--layout", choices=list(LAYOUTS), default=None,
                         help="目录组织方式：year（默认）/ flat / type / publication")
    options.add_argument("--papers-dir", default=None, help="PDF 保存根目录（覆盖配置）")
    options.add_argument("--db", default=None, help="下载记录数据库路径（默认与 papers 表同库）")
    options.add_argument("--skip-in-library", action="store_true",
                         help="跳过本地文献库已有同标题论文")

    output = parser.add_argument_group("输出")
    output.add_argument("--json", action="store_true", help="以 JSON 输出")
    output.add_argument("--quiet", action="store_true", help="不输出逐条进度")

    return parser


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _fmt_status(status: str) -> str:
    return {
        "downloaded": "已下载",
        "duplicate": "重复",
        "unavailable": "不可用",
        "invalid_pdf": "非PDF",
        "failed": "失败",
        "pending": "待处理",
        "downloading": "下载中",
    }.get(status, status)


def _render_results(results: Sequence[DownloadResult], show_error: bool = True) -> str:
    lines: list[str] = []
    if not results:
        return "没有需要处理的论文。"

    lines.append("=" * 104)
    lines.append(f"{'#':>3} {'状态':<6} {'来源':<17} {'大小':>9} {'页':>4}  标题")
    lines.append("-" * 104)

    for index, result in enumerate(results, start=1):
        size = f"{result.size_bytes / 1024:.0f}K" if result.size_bytes else "-"
        pages = str(result.pages) if result.pages else "-"
        source = result.download_source or "-"
        title = (result.title or "-").replace("\n", " ")
        if len(title) > 52:
            title = title[:51] + "…"
        lines.append(
            f"{index:>3} {_fmt_status(result.status):<6} {source:<17} {size:>9} {pages:>4}  {title}"
        )
        if show_error and result.error_message and (
            result.status != "downloaded" or result.skipped
        ):
            lines.append(f"      ↳ {result.error_message[:150]}")
        if result.pdf_path:
            lines.append(f"      ↳ {result.pdf_path}")

    lines.append("-" * 104)

    counts: dict[str, int] = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    summary = "  ".join(f"{_fmt_status(k)}={v}" for k, v in sorted(counts.items()))
    lines.append(f"合计 {len(results)} 篇：{summary}")

    ok = sum(1 for r in results if r.status in ("downloaded", "duplicate"))
    failed = sum(1 for r in results if r.status in ("failed", "invalid_pdf"))
    lines.append(f"成功（含重复命中）{ok} 篇；失败/无效 {failed} 篇；不可用 {counts.get('unavailable', 0)} 篇")
    return "\n".join(lines)


def _load_run_papers(run_id: str) -> list[PaperMetadata]:
    store = CandidateStore()
    papers = store.load_papers(run_id)
    if not papers:
        raise FileNotFoundError(
            f"未找到候选记录 {run_id}（目录：{store.directory}），请先运行检索"
        )
    return papers


def _load_candidates_file(path: str) -> list[PaperMetadata]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    records = payload.get("papers") if isinstance(payload, dict) else payload
    if not records:
        raise ValueError(f"候选文件为空或格式不正确：{path}")
    return [PaperMetadata.from_dict(item) for item in records]


def _find_candidate(candidate_id: str) -> PaperMetadata:
    store = CandidateStore()
    for run in store.list_runs():
        for paper in store.load_papers(run["run_id"]):
            if paper.paper_id == candidate_id:
                return paper
    raise FileNotFoundError(f"候选存档中找不到 {candidate_id}，请确认检索记录未被清理")


def main(argv: Sequence[str] | None = None) -> int:
    _setup_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)

    config = DownloadConfig.from_env()
    if args.layout:
        config.layout = args.layout
    if args.papers_dir:
        config.papers_dir = Path(args.papers_dir)
        config.temp_dir = config.papers_dir / ".tmp"
    if args.db:
        config.db_path = Path(args.db)

    manager = DownloadManager(config.database_path)

    # ---- 维护类操作 ----
    if args.reset_stale is not None:
        count = manager.reset_stale(args.reset_stale)
        print(f"已将 {count} 条超时 downloading 记录置为 failed")
        return 0

    if args.status is not None:
        service = DownloadService(config=config, manager=manager)
        payload = service.status(args.status or None)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif args.status:
            record = payload.get("record")
            if not record:
                print(f"没有 {args.status} 的下载记录")
            else:
                for key in (
                    "candidate_id", "paper_id", "title", "download_status", "pdf_path",
                    "pdf_url", "download_source", "license", "file_hash", "size_bytes",
                    "attempts", "download_time", "duplicate_of", "error_message",
                ):
                    print(f"{key:<16}: {record.get(key)}")
        else:
            stats = payload.get("by_status", {})
            print(f"下载记录总数：{payload.get('total')}")
            for status in ALL_STATUSES:
                print(f"  {_fmt_status(status):<6} ({status:<12}) {stats.get(status, 0)}")
            print(f"PDF 目录：{payload.get('papers_dir')}")
            print(f"数据库  ：{payload.get('database')}")
        return 0

    if args.list_status:
        records = manager.list_records(status=args.list_status, limit=args.limit or 50)
        if not records:
            print(f"没有状态为 {args.list_status} 的记录")
            return 0
        for record in records:
            print(
                f"{record['candidate_id']}  {record['download_status']:<12} "
                f"{(record.get('paper_id') or '-'):<16} {(record.get('title') or '')[:60]}"
            )
            if record.get("error_message"):
                print(f"    ↳ {record['error_message'][:150]}")
        return 0

    service = DownloadService(config=config, manager=manager)

    if args.retry_failed:
        results = service.retry_failed(limit=args.limit or 100)
        if args.json:
            print(json.dumps([r.to_dict() for r in results], ensure_ascii=False, indent=2))
        else:
            print(_render_results(results))
        return 0 if all(r.status in ("downloaded", "duplicate") for r in results) else 1

    # ---- 下载类操作 ----
    if not (args.run_id or args.candidates or args.candidate):
        parser.error("请指定下载对象：--run-id / --candidates / --candidate（或使用 --status 查询）")

    try:
        if args.candidate:
            papers = [_find_candidate(args.candidate)]
        elif args.candidates:
            papers = _load_candidates_file(args.candidates)
        else:
            papers = _load_run_papers(args.run_id or "")
    except (FileNotFoundError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.limit:
        papers = papers[: args.limit]

    progress = None
    if not args.quiet and not args.json:
        def progress(result: DownloadResult) -> None:
            print(
                f"  [{_fmt_status(result.status)}] {result.title[:60]}"
                + (f"  ({result.error_message[:80]})" if result.error_message and result.status != "downloaded" else ""),
                flush=True,
            )

    results = service.download_many(
        papers,
        workers=args.workers,
        force=args.force,
        dry_run=args.dry_run,
        progress=progress,
    )

    if args.json:
        print(json.dumps([r.to_dict() for r in results], ensure_ascii=False, indent=2))
    else:
        print()
        print(_render_results(results))
        if args.dry_run:
            print()
            print("（--dry-run：仅解析来源与校验开放获取状态，未下载任何文件）")

    failed = [r for r in results if r.status in ("failed", "invalid_pdf")]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
