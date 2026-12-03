"""评测命令入口。

用法：

```bash
# 全量（联网 + 调模型，约 8 分钟）
python -m app.eval.run_eval --db "%TEMP%/assist_verify/t.sqlite" \
    --parsed-dir "%TEMP%/assist_verify/parsed" --out tmp/eval.json

# 只看离线项（去重 / 静态 / 内存 / 解析 / 分类）
python -m app.eval.run_eval --db ... --parsed-dir ... --skip-network --skip-llm
```
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.eval.run_eval",
        description="PaperFlow 全项目评测（搜索/下载/解析/分类/RAG/工作流/工程静态检查）",
    )
    parser.add_argument("--db", required=True, help="待评测的 SQLite 库（建议用隔离副本）")
    parser.add_argument("--parsed-dir", required=True, help="解析产物目录")
    parser.add_argument(
        "--chroma-dir",
        default=None,
        help="Chroma 向量库目录（默认 data/chroma；评测副本必须与 --db 配套）",
    )
    parser.add_argument("--workdir", default=None, help="临时工作目录（默认系统临时目录）")
    parser.add_argument("--out", default=None, help="JSON 结果输出路径")
    parser.add_argument("--skip-network", action="store_true", help="跳过搜索与下载")
    parser.add_argument("--skip-llm", action="store_true", help="跳过 RAG 与工作流")
    parser.add_argument("--rag-cases", type=int, default=None, help="只跑前 N 条问答基准")
    parser.add_argument(
        "--only",
        default=None,
        help="只跑指定步骤（逗号分隔）：dedup,static,memory,parse,classification,search,download,rag,workflow",
    )
    return parser


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _summary(results: dict[str, Any]) -> str:
    lines: list[str] = ["评测摘要", "=" * 60]

    def add(label: str, value: Any) -> None:
        lines.append(f"{label:<26}{value}")

    dedup = results.get("dedup") or {}
    if not dedup.get("failed"):
        add("去重 precision/recall/F1", f"{dedup.get('precision')} / {dedup.get('recall')} / {dedup.get('f1')}")

    search = results.get("search") or {}
    if search and not search.get("failed"):
        add("搜索结果有效率", search.get("valid_rate"))
        add("元数据完整率", search.get("metadata_completeness"))

    download = results.get("download") or {}
    if download and not download.get("failed") and not download.get("skipped"):
        add("下载成功率", download.get("success_rate"))
        add("PDF 有效率", download.get("valid_rate"))

    parse = results.get("parse") or {}
    if parse and not parse.get("failed"):
        add("字段抽取准确率", parse.get("field_accuracy"))
        add("JSON 结构有效率", (parse.get("json_validity") or {}).get("schema_rate"))
        evidence = parse.get("evidence_page") or {}
        add("证据页码精确率", evidence.get("exact_page_rate"))
        add("证据可定位率", evidence.get("located_rate"))

    classification = results.get("classification") or {}
    if classification and not classification.get("failed"):
        add("分类一级准确率", classification.get("l1_accuracy"))
        add("分类二级准确率", classification.get("l2_accuracy"))
        add("需人工修正率", classification.get("needs_correction_rate"))
        add("多标签合理率", classification.get("multi_label_reasonable_rate"))

    rag = results.get("rag") or {}
    if rag and not rag.get("failed"):
        add("RAG 检索召回率", rag.get("retrieval_recall"))
        add("RAG 引用有效率", rag.get("citation_validity_rate"))
        add("RAG 拒答准确率", rag.get("refusal_accuracy"))

    workflow = results.get("workflow") or {}
    if workflow and not workflow.get("failed"):
        add("工作流端到端成功", workflow.get("e2e_success"))
        add("工作流总耗时(s)", workflow.get("e2e_seconds"))
        add("中断可恢复", workflow.get("resume_ok"))

    static = results.get("static") or {}
    if static and not static.get("failed"):
        add("模块/代码行", f"{static.get('modules')} / {static.get('lines')}")
        add("循环依赖", len(static.get("cycles") or []))
        add("裸 except", static.get("bare_except_count"))
        add("工具重名", static.get("tool_duplicates"))

    memory = results.get("memory") or {}
    if memory and not memory.get("failed"):
        add("解析峰值内存(MB)", memory.get("peak_mb"))

    lines.append("")
    for name, seconds in (results.get("timings") or {}).items():
        lines.append(f"  {name:<14}{seconds}s")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    _setup_stdout()
    args = build_parser().parse_args(argv)

    from app.eval.harness import run_all

    db_path = Path(args.db)
    parsed_dir = Path(args.parsed_dir)
    if not db_path.exists():
        print(f"库不存在：{db_path}", file=sys.stderr)
        return 2
    if not parsed_dir.exists():
        print(f"解析目录不存在：{parsed_dir}", file=sys.stderr)
        return 2

    workdir = Path(args.workdir) if args.workdir else Path(
        __import__("tempfile").mkdtemp(prefix="paperflow-eval-")
    )
    workdir.mkdir(parents=True, exist_ok=True)

    only = [item.strip() for item in args.only.split(",")] if args.only else None
    results = run_all(
        db_path,
        parsed_dir,
        workdir,
        chroma_dir=Path(args.chroma_dir) if args.chroma_dir else None,
        skip_network=args.skip_network,
        skip_llm=args.skip_llm,
        rag_cases=args.rag_cases,
        only=only,
        progress=lambda message: print(message, flush=True),
    )
    results["meta"] = {
        "db": str(db_path),
        "parsed_dir": str(parsed_dir),
        "chroma_dir": str(args.chroma_dir) if args.chroma_dir else None,
        "workdir": str(workdir),
        "skip_network": args.skip_network,
        "skip_llm": args.skip_llm,
    }

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"结果已写入：{out}")

    print(_summary(results))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
