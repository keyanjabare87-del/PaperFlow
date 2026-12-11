"""自然语言验收脚本：用任务书给定的 8 条用户指令驱动 Agent，记录真实执行轨迹。

用法::

    python tools/acceptance_agent_test.py                 # 全部用例
    python tools/acceptance_agent_test.py --only 1 2      # 只跑指定用例
    python tools/acceptance_agent_test.py --out reports/acceptance/agent_run.json

输出：每个用例的
- 最终回答（截断）
- 工具调用序列（工具名 + 参数）
- 每步耗时、总耗时
- 是否调用了期望的工具、是否出现失败步骤

脚本**真实调用** Agent（本地 qwen3:4b + 真实工具链），不 mock。
"""

from __future__ import annotations

import argparse
import json
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api.services.agent_service import AgentService

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "reports" / "acceptance"

CASES: list[dict] = [
    {
        "id": 1,
        "title": "近三年多模态对齐 CCF-A 检索",
        "prompt": "帮我搜索近三年多模态对齐领域的 CCF-A 论文。",
        "expect_tools": ["search_papers_online", "check_ccf_rank"],
        "read_only": True,
    },
    {
        "id": 2,
        "title": "2024 年后视觉语言模型偏好学习 CCF-A",
        "prompt": "找出 2024 年以来关于视觉语言模型偏好学习的 CCF-A 论文。",
        "expect_tools": ["search_papers_online"],
        "read_only": True,
    },
    {
        "id": 3,
        "title": "下载并生成摘要/分类（多步编排）",
        "prompt": "下载这些论文，并生成摘要、研究方向和方法分类。",
        "expect_tools": ["download_selected_papers", "summarize_paper", "classify_paper", "get_task_status"],
        "read_only": False,
    },
    {
        "id": 4,
        "title": "整理本地论文并按研究方向分类",
        "prompt": "帮我整理本地已有的论文，按研究方向分类。",
        "expect_tools": ["list_papers", "classify_paper", "search_papers_by_metadata"],
        "read_only": False,
    },
    {
        "id": 5,
        "title": "在本地论文中找 RAG 相关研究",
        "prompt": "找出我收藏的论文中关于 RAG 的研究。",
        "expect_tools": ["search_papers_by_metadata", "rag_paper_qa", "list_papers"],
        "read_only": True,
    },
    {
        "id": 6,
        "title": "多论文方法/数据集/结果/创新点比较",
        "prompt": "比较这三篇论文的方法、数据集、实验结果和创新点。",
        "expect_tools": ["get_paper_details", "rag_paper_qa", "list_papers"],
        "read_only": True,
    },
    {
        "id": 7,
        "title": "本地文件夹导入 + 之后可问答",
        "prompt": "把 D:/学习/PapperFlow/data/papers 这个文件夹里的论文导入知识库，之后可以针对论文内容进行问答。",
        "expect_tools": ["scan_local_folder", "import_local_folder_confirmed", "rag_paper_qa"],
        "read_only": False,
    },
    {
        "id": 8,
        "title": "最近五年某领域 CCF-A：去重后批量下载并整理",
        "prompt": "帮我找出最近五年计算机视觉方向的 CCF-A 论文，去重后批量下载并整理。",
        "expect_tools": ["search_papers_online", "download_selected_papers", "get_task_status"],
        "read_only": False,
    },
]


def run_case(service: AgentService, case: dict, run_tag: str) -> dict:
    started = time.perf_counter()
    # 每次运行用独立会话：否则会续上上一轮的 checkpoint（旧上下文会干扰判定）
    result = service.chat(case["prompt"], session_id=f"acceptance-{run_tag}-{case['id']}")
    elapsed = round(time.perf_counter() - started, 2)

    steps = result.get("steps") or []
    tools_called = [step.get("tool") for step in steps if step.get("type") == "tool_call"]
    failed_steps = [
        step
        for step in steps
        if step.get("type") == "tool_result"
        and (
            step.get("ok") is False
            or str(step.get("content", "")).startswith(("错误", "失败", "Error"))
        )
    ]
    expected = case.get("expect_tools") or []
    hit = [name for name in expected if name in tools_called]
    return {
        "id": case["id"],
        "title": case["title"],
        "prompt": case["prompt"],
        "success": bool(result.get("success")),
        "answer": (result.get("message") or result.get("error") or "")[:1500],
        "tools_called": tools_called,
        "expected_tools": expected,
        "expected_hit": hit,
        "expected_missed": [name for name in expected if name not in tools_called],
        "steps": [
            {
                "type": step.get("type"),
                "tool": step.get("tool"),
                "args": step.get("args"),
                "content": str(step.get("content", ""))[:400],
            }
            for step in steps
        ],
        "failed_steps": len(failed_steps),
        "elapsed_s": elapsed,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", type=int, default=None)
    parser.add_argument("--out", default=str(OUT_DIR / "agent_run.json"))
    args = parser.parse_args()

    cases = [case for case in CASES if not args.only or case["id"] in args.only]
    service = AgentService()
    run_tag = time.strftime("%Y%m%d-%H%M%S")
    results = []
    for case in cases:
        print(f"\n=== 用例 {case['id']}：{case['title']} ===", flush=True)
        outcome = run_case(service, case, run_tag)
        results.append(outcome)
        print(
            f"  工具序列：{outcome['tools_called']} | 命中期望：{outcome['expected_hit']} "
            f"| 失败步骤：{outcome['failed_steps']} | 耗时 {outcome['elapsed_s']}s",
            flush=True,
        )
        print(f"  回答片段：{(outcome['answer'] or '')[:200]}", flush=True)

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": "ollama/qwen3:4b",
        "cases": results,
        "summary": {
            "total": len(results),
            "success": sum(1 for item in results if item["success"]),
            "with_tool_calls": sum(1 for item in results if item["tools_called"]),
            "expected_hit_rate": round(
                sum(len(item["expected_hit"]) for item in results)
                / max(1, sum(len(item["expected_tools"]) for item in results)),
                3,
            ),
        },
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\nsummary:", json.dumps(payload["summary"], ensure_ascii=False))
    print("written", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
