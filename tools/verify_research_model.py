"""用真实本地模型验证研究 Agent 的三条模型路径。

验证项（对应 docs/RESEARCH_AGENT.md 第 7 节前三行）：
1. 计划生成：真实 Qwen3:4B 产出是否通过 schema 校验，还是回退模板；
2. 长文综述：真实模型输出是否通过引文校验，有无段落被丢弃；
3. 语义冲突：真实模型是否给出可采纳的判定（必须回抄证据）。

全部使用临时 SQLite 与模拟工具，不触碰生产库。
输出 JSON 到 stdout，便于记录与复现。
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.research.executor import ResearchExecutor  # noqa: E402
from app.research.planning import detect_intent, generate_plan  # noqa: E402
from app.research.service import ResearchService  # noqa: E402
from app.research.store import ResearchStore  # noqa: E402


class _Tool:
    """模拟工具：返回含论文 ID 与原文的 JSON，供证据账本使用。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.args_schema = None

    def invoke(self, params: dict) -> str:
        return json.dumps(
            {
                "papers": [
                    {
                        "paper_id": "P-real-1",
                        "title": "Attention Is All You Need",
                        "page": 3,
                        "quote": "We propose the Transformer, based solely on attention mechanisms.",
                    },
                    {
                        "paper_id": "P-real-2",
                        "title": "A Theory of Multimodal Learning",
                        "page": 5,
                        "quote": "Transformer 在多模态任务上依赖注意力机制进行跨模态对齐。",
                    },
                ]
            },
            ensure_ascii=False,
        )


def main() -> int:
    from app.llm.model_router import get_model_router

    client = get_model_router().client_for("research")
    report: dict = {"model": getattr(client, "model", "unknown"), "items": {}}

    # 1) 计划生成
    started = time.monotonic()
    steps, source = generate_plan(
        "比较 Transformer 与 Mamba 在长序列建模上的差异", detect_intent("比较"), client=client
    )
    report["items"]["plan"] = {
        "source": source,
        "steps": len(steps),
        "tools": [s["tool"] for s in steps],
        "elapsed_s": round(time.monotonic() - started, 1),
    }

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = ResearchStore(Path(tmp) / "research.sqlite")
        service = ResearchService(
            store,
            ResearchExecutor(
                {
                    "list_papers": _Tool("list_papers"),
                    "search_papers_online": _Tool("search_papers_online"),
                }
            ),
        )
        session = service.create_session("比较 Transformer 与 Mamba 在长序列建模上的差异")
        sid = session["session_id"]
        service.approve_plan(sid)
        service.run(sid)

        # 2) 长文综述
        started = time.monotonic()
        narrative = service.generate_long_narrative(sid, use_model=True, force=True)
        report["items"]["narrative"] = {
            "source": narrative["source"],
            "sections": len(narrative["content"].get("sections", [])),
            "dropped": len(narrative["content"].get("dropped_sections", [])),
            "chars": len(narrative["text"]),
            "fallback_reason": narrative.get("fallback_reason", "")[:160],
            "elapsed_s": round(time.monotonic() - started, 1),
        }

        # 3) 语义冲突
        started = time.monotonic()
        conflicts = service.analyze_semantic_conflicts(sid, use_model=True, force=True)
        report["items"]["conflicts"] = {
            "items": len(conflicts.get("items", [])),
            "rejected": len(conflicts.get("rejected", [])),
            "fallback_reason": str(conflicts.get("fallback_reason", ""))[:160],
            "elapsed_s": round(time.monotonic() - started, 1),
        }

    print(json.dumps(report, ensure_ascii=False, indent=2))
    ok = (
        report["items"]["plan"]["source"] == "model"
        and report["items"]["narrative"]["source"] == "model"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
