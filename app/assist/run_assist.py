"""科研辅助命令行。

五个入口：

| 用途 | 参数 |
|---|---|
| 单篇深度阅读 | ``--read P-xxx`` |
| 基于证据的问答 | ``--ask "问题" [--paper P-xxx]`` |
| 多论文比较 | ``--compare P-1 P-2`` |
| 研究方向梳理 | ``--map`` / ``--related 主题`` |
| 阅读报告 | ``--report P-xxx [--with-compare ...]`` |

所有输出都带 事实/推断/建议 标记；``--json`` 时输出原始结构，便于下游程序消费。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from data.database.paper_registry import DB_PATH

from .comparison import Comparer
from .deep_reading import DeepReader
from .qa import QAService
from .render import (
    render_answer,
    render_comparison,
    render_direction,
    render_gaps,
    render_reading,
    render_reading_report,
    render_related,
)
from .research import ResearchAssistant

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPORT_DIR = PROJECT_ROOT / "data" / "reports"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.assist.run_assist",
        description="论文深度阅读、证据问答、多论文比较与科研辅助",
    )

    act = parser.add_argument_group("动作（选一个）")
    act.add_argument("--read", metavar="PAPER_ID", default=None, help="单篇深度阅读")
    act.add_argument("--ask", metavar="QUESTION", default=None, help="基于证据的问答")
    act.add_argument(
        "--compare",
        nargs="+",
        metavar="PAPER_ID",
        default=None,
        help="多论文比较（2 篇及以上）",
    )
    act.add_argument("--map", action="store_true", help="研究方向梳理")
    act.add_argument(
        "--related",
        nargs="?",
        const="",
        default=None,
        metavar="TOPIC",
        help="相关工作整理（可指定方向名）",
    )
    act.add_argument("--report", metavar="PAPER_ID", default=None, help="生成论文阅读报告")

    opt = parser.add_argument_group("选项")
    opt.add_argument("--paper", nargs="+", default=None, metavar="PAPER_ID", help="限定问答范围")
    opt.add_argument("--k", type=int, default=6, metavar="N", help="问答检索证据条数")
    opt.add_argument("--sections", type=int, default=4, metavar="N", help="深度阅读最多解读几节")
    opt.add_argument("--no-llm", action="store_true", help="只输出可核对的事实，不调用模型")
    opt.add_argument("--gaps", action="store_true", help="配合 --compare：追加研究空白判断")
    opt.add_argument("--with-compare", nargs="+", default=None, metavar="PAPER_ID",
                     help="配合 --report：把比较结果并入报告")
    opt.add_argument("--out", default=None, help="报告输出路径（默认 data/reports/）")
    opt.add_argument("--json", action="store_true", help="输出 JSON 而非 Markdown")

    env = parser.add_argument_group("路径")
    env.add_argument("--db", default=None, help="SQLite 库路径")
    env.add_argument("--chroma-dir", default=None, help="Chroma 目录")
    env.add_argument("--parsed-dir", default=None, help="解析产物目录")

    return parser


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _write(text: str, path: str | None, stem: str) -> Path:
    target = Path(path) if path else DEFAULT_REPORT_DIR / f"{stem}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _stem(prefix: str, name: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = "".join(char if char.isascii() and (char.isalnum() or char in "-_") else "-" for char in name)
    while "--" in safe:
        safe = safe.replace("--", "-")
    return f"{prefix}-{stamp}-{safe.strip('-')[:40] or 'item'}"


def _client(no_llm: bool) -> Any:
    if no_llm:
        return None
    from app.llm.client import OllamaClient

    return OllamaClient()


def main(argv: Sequence[str] | None = None) -> int:
    _setup_stdout()
    args = build_parser().parse_args(argv)

    db_path = Path(args.db) if args.db else DB_PATH
    if not db_path.exists():
        print(f"文献库不存在：{db_path}", file=sys.stderr)
        return 2

    common = {
        "db_path": str(db_path),
        "chroma_dir": args.chroma_dir,
        "parsed_dir": args.parsed_dir,
    }

    try:
        return _dispatch(args, common)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"执行失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace, common: dict[str, Any]) -> int:
    from .retrieval import EvidenceRetriever

    # ---------------- 深度阅读 ---------------- #
    if args.read:
        reader = DeepReader(
            retriever=EvidenceRetriever(
                db_path=common["db_path"], chroma_dir=common["chroma_dir"]
            ),
            client=_client(args.no_llm),
            db_path=common["db_path"],
            parsed_dir=common["parsed_dir"],
        )
        result = reader.read(args.read, max_sections=args.sections, use_llm=not args.no_llm)

        if not result.title:
            print(f"未找到论文：{args.read}", file=sys.stderr)
            return 1

        if args.json:
            print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
            return 0

        text = render_reading(result)
        path = _write(text, args.out, _stem("reading", args.read))
        print(text)
        print(f"\n（已保存：{path}）")
        return 0

    # ---------------- 问答 ---------------- #
    if args.ask:
        service = QAService(
            retriever=EvidenceRetriever(
                db_path=common["db_path"], chroma_dir=common["chroma_dir"]
            ),
            client=None if args.no_llm else _client(False),
        )
        if args.no_llm:
            # 不调模型时仍可展示"能检到什么证据"，避免给出没有依据的答案
            print("（--no-llm：仅检索证据，不生成回答）", file=sys.stderr)
            evidence = service.retriever.collect(
                args.ask, k=args.k, paper_ids=args.paper
            )
            if args.json:
                print(
                    json.dumps(
                        {"evidence": [item.to_dict() for item in evidence]},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                if not evidence:
                    print("论文中未找到依据（未检索到相关原文）")
                for item in evidence:
                    print(
                        f"- {item.evidence_id}《{item.title}》第 {item.page or '?'} 页"
                        f"｜{item.score:.3f}｜{item.quote[:160]}"
                    )
            return 0

        answer = service.ask(args.ask, paper_ids=args.paper, k=args.k)
        if args.json:
            print(json.dumps(answer.to_dict(), ensure_ascii=False, indent=2, default=str))
            return 0
        print(render_answer(answer))
        return 0 if answer.answerable else 0

    # ---------------- 多论文比较 ---------------- #
    if args.compare:
        if len(args.compare) < 2:
            print("比较至少需要两篇论文", file=sys.stderr)
            return 2

        comparer = Comparer(
            client=None if args.no_llm else _client(False),
            db_path=common["db_path"],
            parsed_dir=common["parsed_dir"],
        )
        comparison = comparer.collect(args.compare)
        if not args.no_llm:
            comparison = comparer.analyze(comparison)

        gaps: list = []
        if args.gaps and not args.no_llm:
            assistant = ResearchAssistant(
                client=_client(False),
                db_path=common["db_path"],
                parsed_dir=common["parsed_dir"],
            )
            gaps = assistant.gaps(comparison)

        if args.json:
            payload = comparison.to_dict()
            payload["gaps"] = [item.to_dict() for item in gaps]
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0

        text = render_comparison(comparison)
        if gaps:
            text += "\n\n---\n\n" + render_gaps(gaps)
        path = _write(text, args.out, _stem("compare", "-".join(args.compare)))
        print(text)
        print(f"\n（已保存：{path}）")
        return 0

    # ---------------- 方向梳理 ---------------- #
    if args.map:
        assistant = ResearchAssistant(
            db_path=common["db_path"], parsed_dir=common["parsed_dir"]
        )
        data = assistant.direction_map()
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
            return 0
        print(render_direction(data))
        return 0

    # ---------------- 相关工作 ---------------- #
    if args.related is not None:
        assistant = ResearchAssistant(
            db_path=common["db_path"], parsed_dir=common["parsed_dir"]
        )
        data = assistant.related_work(args.related or "")
        if args.json:
            print(
                json.dumps(
                    {
                        "topic": data["topic"],
                        "total": data["total"],
                        "groups": data["groups"],
                        "statements": [item.to_dict() for item in data["statements"]],
                    },
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
            return 0
        print(render_related(data))
        return 0

    # ---------------- 阅读报告 ---------------- #
    if args.report:
        reader = DeepReader(
            retriever=EvidenceRetriever(
                db_path=common["db_path"], chroma_dir=common["chroma_dir"]
            ),
            client=_client(args.no_llm),
            db_path=common["db_path"],
            parsed_dir=common["parsed_dir"],
        )
        result = reader.read(args.report, max_sections=args.sections, use_llm=not args.no_llm)
        if not result.title:
            print(f"未找到论文：{args.report}", file=sys.stderr)
            return 1

        comparison = None
        gaps: list = []
        if args.with_compare:
            comparer = Comparer(
                client=None if args.no_llm else _client(False),
                db_path=common["db_path"],
                parsed_dir=common["parsed_dir"],
            )
            comparison = comparer.collect([args.report, *args.with_compare])
            if not args.no_llm:
                comparison = comparer.analyze(comparison)
                assistant = ResearchAssistant(
                    client=_client(False),
                    db_path=common["db_path"],
                    parsed_dir=common["parsed_dir"],
                )
                gaps = assistant.gaps(comparison)

        if args.json:
            payload = result.to_dict()
            if comparison is not None:
                payload["comparison"] = comparison.to_dict()
            payload["gaps"] = [item.to_dict() for item in gaps]
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0

        text = render_reading_report(result, comparison=comparison, gaps=gaps)
        path = _write(text, args.out, _stem("report", args.report))
        print(text)
        print(f"\n（已保存：{path}）")
        return 0

    build_parser().print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
