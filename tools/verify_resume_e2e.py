"""TBD-01 端到端验证：真实 pipeline + 真实 LLM + 真实进程崩溃后的 checkpoint 回放。

为什么需要这个脚本
------------------
契约测试（``tests/test_task_resume.py``）只验证了"任务管理层把 thread_id 传对了"。
它不能回答真正的问题：**进程死掉之后，LangGraph 能不能从上一个完成的节点继续，
而不是从头再跑一遍？**

做法
----
两个独立进程，共用同一个临时工作目录（库、PDF、parsed、checkpoint 全部隔离）：

1. ``--phase crash``：跑真实流水线（真实检索 → 真实下载 → 真实 Qwen3:4B 分析），
   在 ``classify_papers`` 节点入口调用 ``os._exit(9)`` —— 模拟断电/被杀，
   不给异常处理与 finally 任何机会；
2. ``--phase resume``：重新构造服务与图，用**同一 thread_id** ``invoke(None)``，
   记录恢复前后 ``snapshot.next`` 与各节点调用次数。

判定标准（缺一不可）
--------------------
- 崩溃进程：parse/search/download/analyze 各执行 1 次，classify 进入 1 次后死亡；
- 恢复进程：parse/search/download/analyze 调用次数 **必须为 0**（证明没有从头再跑）；
- 恢复进程：``next`` 在恢复前是 ``('classify_papers',)``，恢复后为空；
- 最终状态：``classified_papers`` 与 ``library_entries`` 非空，``execution_summary`` 有内容。

用法
----
    python tools/verify_resume_e2e.py                 # 自动建临时目录，跑完即删
    python tools/verify_resume_e2e.py --keep          # 保留工作目录供排查
    python tools/verify_resume_e2e.py --query "..." --max-candidates 3
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

CRASH_EXIT_CODE = 9


# --------------------------------------------------------------------------- #
# 工作目录内的状态文件
# --------------------------------------------------------------------------- #


def _state_path(workdir: Path, phase: str) -> Path:
    return workdir / f"phase-{phase}.json"


def _write_state(workdir: Path, phase: str, payload: dict[str, Any]) -> None:
    path = _state_path(workdir, phase)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_state(workdir: Path, phase: str) -> dict[str, Any]:
    path = _state_path(workdir, phase)
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# 服务与图
# --------------------------------------------------------------------------- #


def _build_bundle(workdir: Path):
    """构造完全隔离的服务包（不碰生产库、生产 PDF、生产向量库）。"""
    from app.library.library_service import LibraryService
    from app.workflow.config import WorkflowConfig
    from app.workflow.services import build_services

    config = WorkflowConfig.from_env(
        db=workdir / "registry.sqlite",
        papers_dir=workdir / "papers",
        candidates_dir=workdir / "candidates",
        parsed_dir=workdir / "parsed",
        report_dir=workdir / "reports",
        library_dir=workdir / "library",
        checkpoint_db=workdir / "checkpoints.sqlite",
    )
    bundle = build_services(config)
    # 覆盖惰性构造的 LibraryService：显式指定隔离的 Chroma 目录，
    # 否则入库阶段会写生产 data/chroma。
    bundle._library = LibraryService(
        registry=bundle.registry,
        analysis_store=bundle.analysis_store,
        classification_store=bundle.classification_store,
        analysis_service=bundle.analysis,
        classification_service=bundle.classification,
        chroma_dir=workdir / "chroma",
        parsed_dir=config.parsed_dir,
    )
    return config, bundle


def _instrument_graph(
    workdir: Path,
    phase: str,
    counters: dict[str, int],
    crash: bool,
    started: float,
    thread_id: str,
):
    """包装 build_nodes：统计每个节点的进入次数；crash 阶段在 classify 入口直接退出。"""
    import app.workflow.graph as graph_module

    original = graph_module.build_nodes

    def build_nodes(services, **kwargs):  # noqa: ANN001, ANN202
        nodes = original(services, **kwargs)
        wrapped = {}
        for name, func in nodes.items():

            def make(node_name: str, node_func):
                # LangGraph 会**检查函数签名**决定是否注入 RunnableConfig：
                # 包装器若只写 *args，签名里没有 config，框架就只传 state，
                # 导致 save_to_library(state, config) 少参报错。
                import inspect

                takes_config = "config" in inspect.signature(node_func).parameters

                def node(state, config=None):  # noqa: ANN001, ANN202
                    counters[node_name] += 1
                    payload = {
                        "phase": phase,
                        "counters": dict(counters),
                        "pid": os.getpid(),
                        "elapsed_s": round(time.time() - started, 1),
                        "thread_id": thread_id,
                    }
                    if crash and node_name == "classify_papers":
                        # 把崩溃前的累计状态一并落盘：证明 checkpoint 里确实有前 4 个阶段的产物
                        payload.update(
                            {
                                "candidates": len(state.get("candidate_papers") or []),
                                "downloaded": len(state.get("downloaded_papers") or []),
                                "analyzed": len(state.get("analyzed_papers") or []),
                                "failed_papers": len(state.get("failed_papers") or []),
                                "stage_status": {
                                    name: (data or {}).get("status")
                                    for name, data in (state.get("stage_status") or {}).items()
                                },
                            }
                        )
                    _write_state(workdir, phase, payload)
                    print(f"[{phase}] 进入节点 {node_name}（第 {counters[node_name]} 次）", flush=True)
                    if crash and node_name == "classify_papers":
                        # 模拟进程被杀：不抛异常、不走 finally、不 flush 任何缓冲区
                        print(f"[{phase}] 注入崩溃：os._exit({CRASH_EXIT_CODE})", flush=True)
                        os._exit(CRASH_EXIT_CODE)
                    if takes_config:
                        return node_func(state, config)
                    return node_func(state)

                return node

            wrapped[name] = make(name, func)
        return wrapped

    graph_module.build_nodes = build_nodes
    return graph_module


def _isolate_side_effects(workdir: Path) -> None:
    """把用量账本与事件日志重定向到工作目录。

    验证会真实调用 Qwen3:4B，``OllamaClient`` 默认把每次调用写进生产
    ``data/api/usage.jsonl``。验证数据不应进入生产账本。
    """
    from app.api import observability
    from app.llm import usage

    usage.tracker._path = workdir / "usage.jsonl"
    observability._EVENT_FILE = workdir / "events.jsonl"


def _run_phase(workdir: Path, phase: str, args: argparse.Namespace) -> int:
    from langgraph.checkpoint.sqlite import SqliteSaver

    from app.workflow.config import MODE_FULL, WorkflowOptions
    from app.workflow.graph import build_workflow_graph
    from app.workflow.state import initial_state

    workdir.mkdir(parents=True, exist_ok=True)
    _isolate_side_effects(workdir)
    counters: dict[str, int] = defaultdict(int)
    config, bundle = _build_bundle(workdir)
    started = time.time()
    _instrument_graph(
        workdir,
        phase,
        counters,
        crash=(phase == "crash"),
        started=started,
        thread_id=args.thread_id,
    )

    options = WorkflowOptions(
        mode=MODE_FULL,
        require_review=False,
        max_candidates=args.max_candidates,
        download_limit=args.download_limit,
        analysis_limit=args.analysis_limit,
    )
    cfg = {"configurable": {"thread_id": args.thread_id}}

    with SqliteSaver.from_conn_string(str(config.checkpoint_db)) as saver:
        graph = build_workflow_graph(bundle, checkpointer=saver)
        snapshot = graph.get_state(cfg)
        next_before = list(snapshot.next) if getattr(snapshot, "values", None) else []
        print(f"[{phase}] 恢复前 next={next_before or '（新会话）'}", flush=True)

        result: dict[str, Any] = {}
        if phase == "crash":
            graph.invoke(initial_state(args.query, options.to_dict()), cfg)
            # 正常情况下到不了这里：classify 入口会 os._exit
            raise SystemExit("崩溃阶段没有触发注入点——请检查候选/下载/分析是否成功")
        if not next_before:
            raise SystemExit("恢复阶段没有找到待执行节点：checkpoint 为空或任务已完成")

        result = graph.invoke(None, cfg) or {}
        after = graph.get_state(cfg)
        next_after = list(after.next)

    summary = result.get("execution_summary") or {}
    payload = {
        "phase": phase,
        "counters": dict(counters),
        "next_before": next_before,
        "next_after": next_after,
        "elapsed_s": round(time.time() - started, 1),
        "classified": len(result.get("classified_papers") or []),
        "library_entries": len(result.get("library_entries") or []),
        "analyzed": len(result.get("analyzed_papers") or []),
        "downloaded": len(result.get("downloaded_papers") or []),
        "candidates": len(result.get("candidate_papers") or []),
        "failed_papers": len(result.get("failed_papers") or []),
        "stage_status": {
            name: (data or {}).get("status")
            for name, data in (result.get("stage_status") or {}).items()
        },
        "headline": summary.get("headline", ""),
        "thread_id": args.thread_id,
        "db": str(config.db_path),
        "chroma": str(workdir / "chroma"),
    }
    _write_state(workdir, phase, payload)
    print(f"[{phase}] 完成：{json.dumps(payload, ensure_ascii=False)[:600]}", flush=True)
    return 0


# --------------------------------------------------------------------------- #
# 驱动与判定
# --------------------------------------------------------------------------- #


def _spawn(workdir: Path, phase: str, args: argparse.Namespace) -> subprocess.CompletedProcess:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--phase",
        phase,
        "--workdir",
        str(workdir),
        "--thread-id",
        args.thread_id,
        "--query",
        args.query,
        "--max-candidates",
        str(args.max_candidates),
        "--download-limit",
        str(args.download_limit),
        "--analysis-limit",
        str(args.analysis_limit),
    ]
    print(f"\n=== 启动 {phase} 进程：{' '.join(command[1:])} ===", flush=True)
    return subprocess.run(
        command,
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _check(crash_state: dict[str, Any], resume_state: dict[str, Any]) -> list[str]:
    """返回失败项列表（空表示全部通过）。"""
    problems: list[str] = []
    crash_counters = crash_state.get("counters") or {}
    resume_counters = resume_state.get("counters") or {}

    for node in ("parse_query", "search_papers", "download_papers", "analyze_papers"):
        if crash_counters.get(node, 0) < 1:
            problems.append(f"崩溃阶段没有执行 {node}（流水线未走到注入点）")
        if resume_counters.get(node, 0) != 0:
            problems.append(
                f"恢复阶段重跑了 {node}（{resume_counters.get(node)} 次）——不是从断点继续"
            )

    if crash_counters.get("classify_papers", 0) != 1:
        problems.append("崩溃阶段未在 classify_papers 入口触发")
    if resume_counters.get("classify_papers", 0) != 1:
        problems.append("恢复阶段没有重新执行 classify_papers（应从未完成的节点继续）")

    if resume_state.get("next_before") != ["classify_papers"]:
        problems.append(f"恢复前 next 应为 ['classify_papers']，实际 {resume_state.get('next_before')}")
    if resume_state.get("next_after"):
        problems.append(f"恢复后仍有待执行节点：{resume_state.get('next_after')}")
    if resume_state.get("classified", 0) < 1:
        problems.append("恢复后 classified_papers 为空")
    if resume_state.get("library_entries", 0) < 1:
        problems.append("恢复后 library_entries 为空")
    if not resume_state.get("headline"):
        problems.append("恢复后没有生成执行总结")
    return problems


def _fmt(value: Any) -> str:
    return "—" if value is None else str(value)


def _write_report(workdir: Path, crash_state: dict[str, Any], resume_state: dict[str, Any], problems: list[str]) -> Path:
    verdict = "PASS" if not problems else "FAIL"
    lines = [
        "# TBD-01 端到端验证：进程崩溃后的 checkpoint 回放",
        "",
        f"**结论**：**{verdict}**",
        f"**执行时间**：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"**工作目录**：`{workdir}`",
        f"**thread_id**：`{resume_state.get('thread_id') or crash_state.get('thread_id') or ''}`",
        "",
        "## 1. 场景",
        "",
        "真实检索 → 真实下载 → 真实 Qwen3:4B 结构化分析 → 在 `classify_papers` 节点入口",
        f"`os._exit({CRASH_EXIT_CODE})`（模拟进程被杀），随后用**同一 thread_id** `invoke(None)` 恢复。",
        "",
        "## 2. 节点调用次数",
        "",
        "| 节点 | 崩溃进程 | 恢复进程 | 判定 |",
        "|---|---|---|---|",
    ]
    all_nodes = sorted(set(crash_state.get("counters") or {}) | set(resume_state.get("counters") or {}))
    for node in all_nodes:
        c = (crash_state.get("counters") or {}).get(node, 0)
        r = (resume_state.get("counters") or {}).get(node, 0)
        if node in ("parse_query", "search_papers", "download_papers", "analyze_papers"):
            mark = "✅ 未重跑" if (c >= 1 and r == 0) else "❌"
        elif node == "classify_papers":
            mark = "✅ 从断点继续" if (c == 1 and r == 1) else "❌"
        else:
            mark = "—"
        lines.append(f"| `{node}` | {c} | {r} | {mark} |")

    lines += [
        "",
        "## 3. 状态与结果",
        "",
        "| 项 | 崩溃进程 | 恢复进程 |",
        "|---|---|---|",
        f"| 恢复前 `next` | — | `{resume_state.get('next_before')}` |",
        f"| 恢复后 `next` | — | `{resume_state.get('next_after')}` |",
        f"| 候选 / 下载 / 分析 | {_fmt(crash_state.get('candidates'))} / {_fmt(crash_state.get('downloaded'))} / {_fmt(crash_state.get('analyzed'))} | {_fmt(resume_state.get('candidates'))} / {_fmt(resume_state.get('downloaded'))} / {_fmt(resume_state.get('analyzed'))} |",
        f"| 分类 / 入库 | {_fmt(crash_state.get('classified'))} / {_fmt(crash_state.get('library_entries'))} | {_fmt(resume_state.get('classified'))} / {_fmt(resume_state.get('library_entries'))} |",
        f"| 耗时（秒） | {_fmt(crash_state.get('elapsed_s'))} | {_fmt(resume_state.get('elapsed_s'))} |",
        f"| 执行总结 | {crash_state.get('headline') or '（未生成）'} | {resume_state.get('headline') or '（未生成）'} |",
        "",
        "## 4. 判定明细",
        "",
    ]
    if problems:
        lines += [f"- ❌ {item}" for item in problems]
    else:
        lines += [
            "- ✅ 崩溃前的 4 个节点（parse/search/download/analyze）在恢复进程中没有重跑",
            "- ✅ 未完成的 `classify_papers` 从断点重新执行且只执行一次",
            "- ✅ 恢复后流程正常收尾（save → summary），`next` 为空",
        ]

    lines += [
        "",
        "## 5. 边界说明",
        "",
        "- 崩溃是**注入式**的（`os._exit`），不是真实的断电/OOM kill；但两者对 checkpoint 的",
        "  语义相同：已提交的 superstep 落盘，未完成的节点不落盘。",
        "- 检索/下载依赖外网，结果数量与具体论文由当时的检索结果决定；本验证只关心",
        "  **节点是否重跑**，不关心论文内容。",
        "- 运行数据全部在临时目录（registry / papers / parsed / chroma / checkpoint），",
        "  不触碰生产库与生产向量库。",
        "",
        "## 6. 原始数据",
        "",
        f"- `{_state_path(workdir, 'crash')}`",
        f"- `{_state_path(workdir, 'resume')}`",
    ]
    report_path = workdir / "RESUME_E2E_REPORT.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def _drive(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="paperflow-resume-e2e-"))
    workdir.mkdir(parents=True, exist_ok=True)
    if not args.thread_id:
        args.thread_id = f"e2e-{int(time.time())}"

    crash = _spawn(workdir, "crash", args)
    print(crash.stdout[-4000:] if crash.stdout else "", flush=True)
    if crash.stderr:
        print("--- crash stderr ---\n" + crash.stderr[-4000:], flush=True)
    if crash.returncode != CRASH_EXIT_CODE:
        print(
            f"\n❌ 崩溃进程退出码 {crash.returncode}（期望 {CRASH_EXIT_CODE}）——"
            "流水线没有走到 classify_papers，常见原因：检索无结果 / 下载失败 / 分析失败。",
            file=sys.stderr,
        )
        return 2

    resume = _spawn(workdir, "resume", args)
    print(resume.stdout[-8000:] if resume.stdout else "", flush=True)
    if resume.stderr:
        print("--- resume stderr ---\n" + resume.stderr[-4000:], flush=True)
    if resume.returncode != 0:
        print(f"\n❌ 恢复进程失败（退出码 {resume.returncode}）", file=sys.stderr)
        return 3

    crash_state = _read_state(workdir, "crash")
    resume_state = _read_state(workdir, "resume")
    problems = _check(crash_state, resume_state)
    report = _write_report(workdir, crash_state, resume_state, problems)

    print("\n" + "=" * 70)
    print(f"结论：{'PASS' if not problems else 'FAIL'}")
    for item in problems:
        print(f"  - {item}")
    print(f"报告：{report}")
    print("=" * 70)

    if not args.keep:
        print(f"（工作目录保留在 {workdir}，可用 --keep 之外的方式手动清理）")
    return 0 if not problems else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="TBD-01 pipeline resume 端到端验证")
    parser.add_argument("--phase", choices=("crash", "resume"), default=None)
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--thread-id", default=None)
    parser.add_argument("--query", default="graph neural network survey")
    parser.add_argument("--max-candidates", type=int, default=3)
    parser.add_argument("--download-limit", type=int, default=1)
    parser.add_argument("--analysis-limit", type=int, default=1)
    parser.add_argument("--keep", action="store_true", help="保留工作目录（默认也保留，便于排查）")
    args = parser.parse_args()

    if args.phase:
        return _run_phase(Path(args.workdir), args.phase, args)
    return _drive(args)


if __name__ == "__main__":
    raise SystemExit(main())
