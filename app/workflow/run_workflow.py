"""工作流命令行入口。

三类用法：

1. 跑一次新任务（默认开启人工确认，可用 ``--auto-approve`` 跳过）；
2. 断点续跑：``--resume THREAD_ID``，从中断处继续；
3. 查看运行情况：``--status THREAD_ID`` / ``--list``。

``--resume`` 之所以可行，是因为整张图挂在 ``SqliteSaver`` 上：每个节点执行完都会
落检查点，进程被杀也能从最后一个完成的节点继续。**注意**：恢复的幂等性靠各阶段
服务自身的缓存保证（已下载会跳过、已分析会读缓存），图本身不另存逐篇进度。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from string import Template
from typing import Any, Sequence

from .config import (
    ALL_MODES,
    MODE_DOWNLOAD,
    MODE_FULL,
    MODE_LABELS,
    MODE_SEARCH,
    WorkflowConfig,
    WorkflowOptions,
)
from .graph import build_workflow_graph, graph_overview
from .nodes import UNSET
from .services import build_services
from .state import (
    STAGES,
    STAGE_LABELS,
    STAGE_PARSE_QUERY,
    STAGE_SEARCH,
    STATUS_FAILED,
    initial_state,
)


# --------------------------------------------------------------------------- #
# 参数
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.workflow.run_workflow",
        description="PaperFlow 自动化工作流：检索 → 下载 → 解析 → 分类 → 入库",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=Template(
            """示例：
  # 全流程（会停在人工确认）
  python -m app.workflow.run_workflow "帮我搜索 2023—2026 年多模态学习领域的高质量论文，优先关注对齐和融合"

  # 只检索，不下载
  python -m app.workflow.run_workflow "graph neural network" --mode search --limit 10

  # 检索 + 下载，不解析（离线跑解析时用）
  python -m app.workflow.run_workflow "retrieval augmented generation" --mode download --auto-approve

  # 断点续跑
  python -m app.workflow.run_workflow --resume $thread_id

  # 查看运行情况
  python -m app.workflow.run_workflow --status $thread_id
  python -m app.workflow.run_workflow --list
"""
        ).safe_substitute(thread_id="20261201-2330-multimodal-learning"),
    )

    parser.add_argument("query", nargs="?", default=None, help="自然语言检索需求")

    run = parser.add_argument_group("执行控制")
    run.add_argument("--mode", choices=ALL_MODES, default=MODE_FULL, help="执行范围（默认 full）")
    run.add_argument("--limit", type=int, default=20, metavar="N", help="候选论文上限（默认 20）")
    run.add_argument("--download-limit", type=int, default=None, metavar="N", help="最多下载 N 篇")
    run.add_argument("--analysis-limit", type=int, default=None, metavar="N", help="最多分析 N 篇")
    run.add_argument("--sources", default=None, help="指定数据源，逗号分隔（如 arxiv,openalex）")
    run.add_argument("--workers", type=int, default=None, metavar="N", help="下载并发数")
    run.add_argument(
        "--analysis-timeout",
        type=int,
        default=180,
        metavar="SEC",
        help="单篇结构化分析的模型调用超时（默认 180 秒）。超时的论文记为失败，不拖住整条流水线",
    )
    run.add_argument("--no-focus", action="store_true", help="关闭「优先关注」词的偏好前置")

    review = parser.add_argument_group("人工确认")
    review.add_argument(
        "--auto-approve",
        action="store_true",
        help="跳过人工确认（非交互环境必须使用该参数）",
    )
    review.add_argument(
        "--no-review",
        action="store_true",
        help="同 --auto-approve，保留旧写法",
    )

    resume = parser.add_argument_group("续跑与查询")
    resume.add_argument("--resume", metavar="THREAD_ID", default=None, help="从检查点继续执行")
    resume.add_argument("--status", metavar="THREAD_ID", default=None, help="查看某次运行的阶段状态")
    resume.add_argument("--list", action="store_true", help="列出历史运行")
    resume.add_argument("--graph", action="store_true", help="打印图结构后退出")

    paths = parser.add_argument_group("路径（默认取环境变量或项目默认值）")
    paths.add_argument("--db", default=None, help="SQLite 库路径（四阶段共用）")
    paths.add_argument("--papers-dir", default=None, help="PDF 保存目录")
    paths.add_argument("--candidates-dir", default=None, help="候选检索存档目录")
    paths.add_argument("--parsed-dir", default=None, help="解析结果目录")
    paths.add_argument("--report-dir", default=None, help="报告输出目录")
    paths.add_argument("--library-dir", default=None, help="库索引目录")
    paths.add_argument("--checkpoint-db", default=None, help="检查点数据库")
    paths.add_argument("--taxonomy", default=None, help="分类体系文件")

    misc = parser.add_argument_group("其他")
    misc.add_argument("--no-llm", action="store_true", help="意图解析不调用模型（纯规则）")
    misc.add_argument("--thread-id", default=None, help="指定线程 ID（默认自动生成）")
    misc.add_argument("--json", action="store_true", help="最后以 JSON 输出执行摘要")
    misc.add_argument("--quiet", action="store_true", help="只输出阶段结论，不打印逐篇进度")

    return parser


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _make_printer(quiet: bool):
    def printer(message: str) -> None:
        if not quiet:
            print(message, flush=True)

    return printer


def _new_thread_id(query: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    # 只保留 ASCII 字母数字：中文主题若直接进 thread_id，会带进检查点键名、
    # 报告文件名与临时文件路径，在部分终端/工具链下出现乱码或路径过长。
    ascii_part = "".join(
        char.lower() if (char.isascii() and char.isalnum()) else "-" for char in query[:40]
    ).strip("-")
    while "--" in ascii_part:
        ascii_part = ascii_part.replace("--", "-")
    return f"{stamp}-{ascii_part or 'task'}"


# --------------------------------------------------------------------------- #
# 人工确认
# --------------------------------------------------------------------------- #


def _render_candidates(payload: dict[str, Any]) -> str:
    lines = [
        "",
        "=" * 78,
        f"候选论文确认（{payload.get('count', 0)} 篇）",
        f"偏好词：{'、'.join(payload.get('focus_terms') or []) or '无'}",
        "-" * 78,
    ]
    for item in payload.get("candidates") or []:
        flags = []
        flags.append("OA" if item.get("open_access") else "非OA")
        flags.append("有PDF" if item.get("has_pdf") else "无PDF")
        if item.get("focus_hits"):
            flags.append(f"偏好×{item['focus_hits']}")
        lines.append(
            f"{item.get('rank'):>3}. [{item.get('year') or '----'}] "
            f"{(item.get('title') or '')[:64]}"
        )
        lines.append(
            f"      {item.get('venue') or '-'}｜被引 {item.get('citations') or 0}"
            f"｜{'/'.join(flags)}｜{','.join(item.get('sources') or [])}"
        )
    lines.append("=" * 78)
    return "\n".join(lines)


def _prompt_decision(payload: dict[str, Any]) -> dict[str, Any]:
    """交互式询问。仅在终端里调用。"""
    print(_render_candidates(payload))
    print("  a) 全部通过    r) 驳回    s) 选择部分（输入序号，如 1,3,5）")

    while True:
        try:
            choice = input("请选择 [a/r/s]：").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n未获得输入，按驳回处理。")
            return {"decision": "reject", "note": "终端无输入，默认驳回"}

        if choice in {"a", "approve", ""}:
            note = input("备注（可空）：").strip()
            return {"decision": "approve", "note": note}
        if choice in {"r", "reject"}:
            note = input("驳回原因（可空）：").strip()
            return {"decision": "reject", "note": note}
        if choice in {"s", "select"}:
            raw = input("要保留的序号：").strip()
            candidates = payload.get("candidates") or []
            selected: list[str] = []
            for chunk in raw.replace("，", ",").split(","):
                chunk = chunk.strip()
                if not chunk.isdigit():
                    continue
                index = int(chunk) - 1
                if 0 <= index < len(candidates):
                    paper_id = candidates[index].get("paper_id")
                    if paper_id:
                        selected.append(str(paper_id))
            if not selected:
                print("没有解析出有效序号，请重试。")
                continue
            return {"decision": "select", "selected": selected, "note": "人工挑选"}
        print("无效输入，请重试。")


def _resolve_interrupts(snapshot: Any) -> list[Any]:
    found = []
    for task in getattr(snapshot, "tasks", ()) or ():
        found.extend(getattr(task, "interrupts", ()) or ())
    return found


def _drive(
    graph: Any,
    config: dict[str, Any],
    *,
    initial: dict[str, Any] | None,
    auto_approve: bool,
    interactive: bool,
) -> dict[str, Any]:
    """推进图直到结束；遇到人工确认就询问并从检查点恢复。

    Args:
        initial: 新任务传初始状态；续跑传 None（表示从检查点接着跑）。
    """
    result = graph.invoke(initial, config)
    while True:
        snapshot = graph.get_state(config)
        if not snapshot.next:
            return result

        interrupts = _resolve_interrupts(snapshot)
        if not interrupts:
            # 还有待执行节点但没有中断（例如恢复了未完成的普通节点）
            result = graph.invoke(None, config)
            continue

        payload = interrupts[0].value if hasattr(interrupts[0], "value") else interrupts[0]
        if auto_approve:
            decision: dict[str, Any] = {"decision": "approve", "note": "自动通过（--auto-approve）"}
            print(f"[确认] 自动通过 {payload.get('count', 0)} 篇候选")
        elif interactive:
            decision = _prompt_decision(payload)
        else:
            raise RuntimeError(
                "流程停在人工确认节点，但当前不是交互式终端。"
                "请加 --auto-approve 自动通过，或加 --no-review 关闭确认。"
            )

        from langgraph.types import Command

        result = graph.invoke(Command(resume=decision), config)


# --------------------------------------------------------------------------- #
# 状态展示
# --------------------------------------------------------------------------- #


def _print_stage_status(values: dict[str, Any]) -> None:
    status = values.get("stage_status") or {}
    if not status:
        print("尚无阶段记录。")
        return
    print(f"{'阶段':<12}{'状态':<10}{'耗时(s)':<10}明细")
    print("-" * 78)
    for stage in STAGES:
        data = status.get(stage)
        if not data:
            continue
        detail = data.get("detail") or {}
        text = "，".join(f"{key}={value}" for key, value in detail.items() if value not in ("", None))
        print(
            f"{data.get('label', STAGE_LABELS.get(stage, stage)):<12}"
            f"{data.get('status', '-'):<10}{str(data.get('seconds', '-')):<10}{text}"
        )


def _summary_text(summary: dict[str, Any]) -> str:
    counts = summary.get("counts") or {}
    lines = [
        "",
        "=" * 78,
        f"任务完成：{summary.get('headline', '')}",
        "=" * 78,
        f"主题     : {summary.get('topic')}（{summary.get('topic_original')}）",
        f"年份/偏好: {summary.get('years')}｜{'、'.join(summary.get('focus_terms') or []) or '无'}",
        f"模式     : {MODE_LABELS.get(summary.get('mode', ''), summary.get('mode'))}",
        f"候选/下载: {counts.get('candidates', 0)} / {counts.get('downloaded', 0)}"
        f"（重复跳过 {counts.get('duplicate', 0)}）",
        f"分析/分类: {counts.get('analyzed', 0)} / {counts.get('classified', 0)}",
        f"入库     : {counts.get('saved', 0)}",
        f"失败     : {counts.get('failed', 0)}",
        f"总耗时   : {summary.get('total_seconds')}s",
    ]
    if summary.get("report_path"):
        lines.append(f"报告     : {summary['report_path']}")
    failures = summary.get("failures") or []
    if failures:
        lines.append("-" * 78)
        for item in failures[:10]:
            lines.append(
                f"  · [{item.get('stage_label')}] {(item.get('title') or item.get('paper_id') or '')[:40]}"
                f"：{(item.get('reason') or '')[:80]}"
            )
        if len(failures) > 10:
            lines.append(f"  …… 其余 {len(failures) - 10} 条见报告")
    if summary.get("needs_review"):
        lines.append(f"待人工确认分类：{len(summary['needs_review'])} 篇（见报告）")
    lines.append("=" * 78)
    return "\n".join(lines)


def _list_runs(config: WorkflowConfig) -> int:
    runs_dir = Path(config.runs_dir)
    files = sorted(runs_dir.glob("*.json")) if runs_dir.exists() else []
    if not files:
        print(f"暂无运行记录（目录：{runs_dir}）")
        return 0

    print(f"{'thread_id':<40}{'候选':<6}{'下载':<6}{'分析':<6}{'入库':<6}任务")
    print("-" * 100)
    for path in reversed(files[-20:]):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        summary = data.get("summary") or {}
        counts = summary.get("counts") or {}
        print(
            f"{path.stem:<40}{counts.get('candidates', 0):<6}{counts.get('downloaded', 0):<6}"
            f"{counts.get('analyzed', 0):<6}{counts.get('saved', 0):<6}"
            f"{(data.get('user_query') or '')[:40]}"
        )
    return 0


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #


def _analysis_client(timeout_seconds: int):
    """构造带超时的分析客户端。

    为什么需要：单篇 19 页论文的抽取实测可超过 400 秒，而默认 300 秒的调用超时
    在重试或长上下文下会被拉长，导致整条流水线一直停在"解析"阶段。
    给一个显式预算后，慢论文变成"该篇失败"，其余论文与后续阶段照常推进。
    """
    from app.llm.client import OllamaClient

    return OllamaClient(timeout=max(30, int(timeout_seconds)))


def _parse_sources(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [chunk.strip() for chunk in raw.replace("，", ",").split(",") if chunk.strip()]
    return items or None


def main(argv: Sequence[str] | None = None) -> int:
    _setup_stdout()
    args = build_parser().parse_args(argv)

    if args.graph:
        print("工作流节点：")
        for item in graph_overview():
            print(f"  {item['node']:<20}{item['label']}")
        return 0

    config = WorkflowConfig.from_env(
        db=args.db,
        papers_dir=args.papers_dir,
        candidates_dir=args.candidates_dir,
        parsed_dir=args.parsed_dir,
        report_dir=args.report_dir,
        library_dir=args.library_dir,
        checkpoint_db=args.checkpoint_db,
        taxonomy_path=args.taxonomy,
    )
    config.ensure_dirs()

    if args.list:
        return _list_runs(config)

    services = build_services(config, analysis_client=_analysis_client(args.analysis_timeout))
    for note in services.notes:
        print(f"[装配] {note}")

    from langgraph.checkpoint.sqlite import SqliteSaver

    printer = _make_printer(args.quiet)
    interactive = sys.stdin is not None and getattr(sys.stdin, "isatty", lambda: False)()

    with SqliteSaver.from_conn_string(str(config.checkpoint_db)) as checkpointer:
        graph = build_workflow_graph(
            services,
            checkpointer=checkpointer,
            intent_client=None if args.no_llm else UNSET,
            on_event=printer,
        )

        # ---- 只看状态 ---- #
        if args.status:
            cfg = {"configurable": {"thread_id": args.status}}
            snapshot = graph.get_state(cfg)
            values = snapshot.values or {}
            if not values:
                print(f"未找到 thread_id={args.status} 的运行记录")
                return 1
            print(f"thread_id : {args.status}")
            print(f"任务      : {values.get('user_query', '')}")
            print(f"当前阶段  : {values.get('current_stage', '-')}")
            print(f"待执行    : {list(snapshot.next) or '已完成'}")
            print()
            _print_stage_status(values)
            summary = values.get("execution_summary") or {}
            if summary:
                print()
                print(summary.get("headline", ""))
            return 0

        # ---- 续跑 ---- #
        if args.resume:
            cfg = {"configurable": {"thread_id": args.resume}}
            snapshot = graph.get_state(cfg)
            if not snapshot.values:
                print(f"未找到 thread_id={args.resume} 的检查点", file=sys.stderr)
                return 2
            print(f"[续跑] thread_id={args.resume}｜待执行 {list(snapshot.next) or '已完成'}")
            auto = args.auto_approve or args.no_review
            try:
                result = _drive(
                    graph, cfg, initial=None, auto_approve=auto, interactive=interactive
                )
            except RuntimeError as exc:
                print(f"错误：{exc}", file=sys.stderr)
                return 3
            return _finish(result or {}, args)

        # ---- 新任务 ---- #
        if not args.query:
            print("错误：请提供检索需求，或使用 --resume / --status / --list", file=sys.stderr)
            return 2

        try:
            options = WorkflowOptions(
                mode=args.mode,
                require_review=not (args.auto_approve or args.no_review),
                max_candidates=args.limit,
                download_limit=args.download_limit,
                analysis_limit=args.analysis_limit,
                sources=_parse_sources(args.sources),
                apply_focus_preference=not args.no_focus,
                workers=args.workers,
            )
        except ValueError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2

        thread_id = args.thread_id or _new_thread_id(args.query)
        cfg = {"configurable": {"thread_id": thread_id}}

        print(f"[开始] thread_id={thread_id}")
        print(f"[开始] 模式={MODE_LABELS[options.mode]}")
        print(f"[开始] 库={config.db_path}")
        print()

        try:
            result = _drive(
                graph,
                cfg,
                initial=initial_state(args.query, options.to_dict()),
                auto_approve=not options.require_review,
                interactive=interactive,
            )
        except RuntimeError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            print(f"提示：可用 --resume {thread_id} 从断点继续", file=sys.stderr)
            return 3

        return _finish(result or {}, args)


def _finish(result: dict[str, Any], args: argparse.Namespace) -> int:
    summary = result.get("execution_summary") or {}
    status = result.get("stage_status") or {}

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif summary:
        print(_summary_text(summary))
    else:
        print("流程结束，但没有生成执行摘要（可能在中途失败）。")
        _print_stage_status(result)

    failed_stages = [
        name for name, data in status.items() if isinstance(data, dict) and data.get("status") == STATUS_FAILED
    ]
    if not summary:
        return 1
    if any(name in {STAGE_PARSE_QUERY, STAGE_SEARCH} for name in failed_stages):
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
