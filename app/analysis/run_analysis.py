"""论文解析与分析命令行入口。

用法
----
::

    # 只解析（不调模型），先看章节切分对不对
    python -m app.analysis.run_analysis --paper-id P-9c7de4a7b12a --parse-only

    # 完整分析（解析 + Qwen 结构化抽取 + 证据核验）
    python -m app.analysis.run_analysis --paper-id P-9c7de4a7b12a

    # 批量处理库里尚未分析的论文
    python -m app.analysis.run_analysis --pending --limit 5

    # 查看已保存的分析结果 / 整体状态
    python -m app.analysis.run_analysis --show P-9c7de4a7b12a
    python -m app.analysis.run_analysis --status

前置条件：本地 Ollama 已运行且已拉取 qwen3:4b（``ollama list`` 可见）。
本命令不做问答，只产出结构化字段。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .analysis_service import AnalysisOutcome, AnalysisService, summarize_fields
from .schemas import FIELD_LABELS
from .store import AnalysisStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.run_analysis",
        description="PaperFlow 论文解析与结构化分析（PyMuPDF + Qwen3）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "本命令只做解析与结构化抽取，不做论文问答。\n"
            "分析结果写入 paper_analysis 表，解析产物写入 data/parsed/*.json。"
        ),
    )

    target = parser.add_argument_group("处理对象")
    target.add_argument("--paper-id", help="单篇论文 ID（P- 开头）")
    target.add_argument("--pending", action="store_true", help="批量处理库中尚未分析的论文")
    target.add_argument("--limit", type=int, default=None, help="批量处理的数量上限")

    mode = parser.add_argument_group("模式")
    mode.add_argument("--parse-only", action="store_true", help="只解析 PDF，不调用模型")
    mode.add_argument(
        "--reverify",
        action="store_true",
        help="对已保存的分析结果重跑证据核验（不调用模型）",
    )
    mode.add_argument("--force", action="store_true", help="忽略已有结果，强制重做")
    mode.add_argument("--max-retries", type=int, default=1, help="JSON/Schema 失败后的额外重试次数")
    mode.add_argument("--context-chars", type=int, default=24000, help="送入模型的上下文字符上限")

    query = parser.add_argument_group("查询")
    query.add_argument("--show", metavar="PAPER_ID", help="显示已保存的结构化分析")
    query.add_argument("--status", action="store_true", help="显示整体处理状态")

    infra = parser.add_argument_group("环境")
    infra.add_argument("--db", default=None, help="paper_analysis 所在数据库（默认与 papers 同库）")
    infra.add_argument("--parsed-dir", default=None, help="解析产物目录（默认 data/parsed）")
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


def _render_parse_summary(parsed) -> str:
    lines = [
        "=" * 92,
        f"标题  : {parsed.title}",
        f"作者  : {', '.join(parsed.authors[:8]) or '未提取到'}"
        + (f" 等 {len(parsed.authors)} 人" if len(parsed.authors) > 8 else ""),
        f"摘要  : {len(parsed.abstract)} 字符，页码 {parsed.abstract_pages or '未知'}",
        f"页数  : {parsed.page_count}｜章节 {len(parsed.sections)}｜参考文献 {len(parsed.references)} 条"
        f"｜正文 {parsed.body_char_count} 字符",
        f"OCR   : {'需要' if parsed.needs_ocr else '不需要'}"
        + (f"（空白页 {parsed.empty_pages[:8]}）" if parsed.empty_pages else ""),
        "-" * 92,
    ]
    for section in parsed.sections:
        indent = "  " * (section.level - 1)
        lines.append(
            f"{indent}L{section.level} p{section.page_start}-{section.page_end} "
            f"[{len(section.text):>6}c] {section.heading[:60]}"
            + ("  …截断" if section.truncated else "")
        )
    if parsed.references:
        lines.append("-" * 92)
        lines.append(f"参考文献示例：{parsed.references[0][:100]}")
    if parsed.warnings:
        lines.append("-" * 92)
        for warning in parsed.warnings:
            lines.append(f"  提示：{warning}")
    return "\n".join(lines)


def _render_outcome(outcome: AnalysisOutcome) -> str:
    lines = [
        "-" * 92,
        f"{outcome.paper_id}｜{outcome.title[:60]}",
        f"  解析={outcome.parse_status} 分析={outcome.analysis_status} "
        f"页数={outcome.pages} 章节={outcome.sections} 有效字段={outcome.filled_fields}/10 "
        f"证据={outcome.evidence_passed}/{outcome.evidence_total} "
        f"用时={outcome.elapsed_seconds:.1f}s"
        + ("（缓存）" if outcome.from_cache else ""),
    ]
    if outcome.error_message:
        lines.append(f"  错误：{outcome.error_message[:200]}")
    for warning in outcome.warnings:
        lines.append(f"  提示：{warning[:200]}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    _setup_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)

    store = AnalysisStore(
        db_path=Path(args.db) if args.db else None,
        parsed_dir=Path(args.parsed_dir) if args.parsed_dir else None,
    )
    # registry 必须与 store 指向同一个库：否则 --db 指向副本时，
    # 分析结果写副本、论文元数据却从生产库读（或反之），隔离验证会读到错论文。
    from data.database.paper_registry import PaperRegistry

    service = AnalysisService(
        registry=PaperRegistry(args.db) if args.db else None,
        store=store,
    )

    # ---- 查询类 ----
    if args.status:
        payload = service.status()
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"文献库论文数：{payload['registry_total']}")
            print(f"已完成分析  ：{payload['analyzed']}")
            for group, counts in payload["stats"].items():
                label = "解析状态" if group == "parse" else "分析状态"
                print(f"{label}：")
                for status, count in counts.items():
                    print(f"  {status:<12} {count}")
            print(f"解析产物目录：{payload['parsed_dir']}")
            print(f"数据库      ：{payload['database']}")
        return 0

    if args.show:
        analysis = service.load_analysis(args.show)
        if analysis is None:
            print(f"未找到 {args.show} 的分析结果", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(analysis.model_dump(), ensure_ascii=False, indent=2))
        else:
            print("=" * 92)
            print(f"论文：{analysis.title}")
            print(f"模型：{analysis.model}（提示词 {analysis.prompt_version}）")
            print(f"证据校验：{analysis.evidence_valid}")
            print("-" * 92)
            print(summarize_fields(analysis))
            if analysis.warnings:
                print("-" * 92)
                for warning in analysis.warnings:
                    print(f"  提示：{warning}")
        return 0

    # ---- 解析类 ----
    if not (args.paper_id or args.pending):
        parser.error("请指定 --paper-id 或 --pending（或使用 --show / --status）")

    if args.paper_id and args.parse_only:
        parsed = service.parse_only(args.paper_id, force=args.force)
        if args.json:
            print(json.dumps(parsed.model_dump(), ensure_ascii=False, indent=2))
        else:
            print(_render_parse_summary(parsed))
        return 0

    if args.paper_id and args.reverify:
        outcome = service.reverify(args.paper_id)
        if args.json:
            print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
            return 0 if outcome.ok else 1

        print(_render_outcome(outcome))
        for check in outcome.checks:
            mark = "通过" if check.valid else "未通过"
            note = f"  {check.note}" if check.note else ""
            print(f"  [{mark}] {FIELD_LABELS.get(check.field_name, check.field_name)}"
                  f"（标注 p{check.cited_page} → 命中 p{check.matched_page}）{note}")
        return 0 if outcome.ok else 1

    if args.pending:
        def progress(outcome: AnalysisOutcome) -> None:
            print(_render_outcome(outcome), flush=True)

        outcomes = service.analyze_pending(
            limit=args.limit,
            force=args.force,
            max_retries=args.max_retries,
            progress=None if args.json else progress,
        )
        if args.json:
            print(json.dumps([item.to_dict() for item in outcomes], ensure_ascii=False, indent=2))
        else:
            print()
            ok = sum(1 for item in outcomes if item.ok)
            failed = sum(1 for item in outcomes if item.analysis_status == "failed")
            skipped = sum(1 for item in outcomes if item.analysis_status == "skipped")
            print(f"合计 {len(outcomes)} 篇：成功 {ok}，失败 {failed}，跳过 {skipped}")
        return 0 if all(item.ok or item.analysis_status == "skipped" for item in outcomes) else 1

    # 单篇完整分析
    outcome = service.analyze(
        args.paper_id,
        force=args.force,
        max_retries=args.max_retries,
    )

    if args.json:
        print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
        return 0 if outcome.ok else 1

    print(_render_outcome(outcome))
    if outcome.ok:
        analysis = service.load_analysis(args.paper_id)
        if analysis is not None:
            print("=" * 92)
            print(summarize_fields(analysis))
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
