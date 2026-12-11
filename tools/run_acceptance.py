"""隔离、可重复运行的 PaperFlow 核心链路验收入口。

离线模式仅运行使用固定 fixture/mock 的自动化测试；不会启动生产 API、访问真实
模型或写生产数据。完整真实检索/下载/本地模型恢复验证另见工具说明文档。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGES = [
    ("检索", ["tests/test_discovery.py"], "固定 HTTP 响应下检索与归一化测试通过"),
    ("下载", ["tests/test_download.py"], "下载校验、无可用源、重复下载和损坏 PDF 测试通过"),
    ("解析与元数据", ["tests/test_services.py", "tests/test_analysis.py"], "PDF 解析、年份边界和分析服务测试通过"),
    ("分析与分类", ["tests/test_analysis.py", "tests/test_classification.py"], "分析与分类契约测试通过"),
    ("入库与向量索引", ["tests/test_library.py", "tests/test_workflow.py"], "入库、重复记录、索引失败与流水线测试通过"),
    ("问答", ["tests/test_assist.py", "tests/test_library.py"], "问答/RAG 与引用行为测试通过"),
    ("长任务恢复", ["tests/test_task_resume.py", "tests/test_observability.py"], "取消、恢复、过期任务恢复与事件测试通过"),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "reports" / "acceptance" / "latest.json")
    parser.add_argument("--profile", choices=("offline",), default="offline")
    args = parser.parse_args()
    report = {
        "schema_version": 1,
        "profile": args.profile,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "environment": {"python": sys.version.split()[0], "platform": platform.platform(),
                        "cwd": str(ROOT), "network": "disabled by test contract; mocks/fixtures only",
                        "model": "not used"},
        "isolated_data": "tests/conftest.py redirects database, parsed files, logs and Chroma to pytest temporary storage",
        "stages": [],
    }
    for name, paths, expected in STAGES:
        command = [sys.executable, "-m", "pytest", *paths, "-q"]
        started = time.perf_counter()
        result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                                env={**os.environ, "PAPERFLOW_ACCEPTANCE": "1"})
        elapsed = round(time.perf_counter() - started, 3)
        output = (result.stdout + "\n" + result.stderr).strip()
        summary_lines = [line.strip() for line in output.splitlines() if " passed" in line or " failed" in line or " error" in line]
        report["stages"].append({
            "name": name, "input": {"tests": paths}, "expected": expected,
            "actual": summary_lines[-1] if summary_lines else ("通过" if result.returncode == 0 else "pytest 未产生汇总"),
            "duration_seconds": elapsed, "passed": result.returncode == 0,
            "failure_reason": "" if result.returncode == 0 else output[-5000:],
            "command": command,
        })
        print(f"{'PASS' if result.returncode == 0 else 'FAIL'} {name} ({elapsed:.2f}s)")
        if result.returncode != 0:
            print(output[-2500:])
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["passed"] = sum(1 for stage in report["stages"] if stage["passed"])
    report["total"] = len(report["stages"])
    report["pass_rate"] = round(report["passed"] / report["total"], 4) if report["total"] else 0
    report["manual_checks"] = [
        "真实检索源与开放 PDF 下载（依赖网络和服务端限流状态）",
        "真实本地模型生成质量与硬件资源使用（需要已启动 Ollama 和配置模型）",
        "生产环境写操作及真实用户确认流程（须在备份/沙箱实例人工执行）",
    ]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n通过率：{report['passed']}/{report['total']} ({report['pass_rate']:.0%})")
    print(f"报告：{args.out}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
