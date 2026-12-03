"""paper_detail 延迟基准（同机、同数据、同进程）。

对比两条路径：

- **旧路径**：``iter_rows()`` 全量扫描向量元数据 + ``PathIndex.resolve`` 逐条归属；
- **新路径**：``count_for_paper()`` 用 Chroma ``where`` 过滤（库内完成）。

同时测量完整 ``GET /api/v1/papers/{id}`` 的端到端延迟（含 HTTP 中间件、SQL、
Chroma 计数、文件状态检查），避免只看微基准而忽略真实调用栈。

用法::

    python tools/bench_paper_detail.py --iterations 20
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100) * (len(ordered) - 1)))))
    return ordered[index]


def _summary(values: list[float]) -> dict[str, float]:
    return {
        "n": len(values),
        "mean_ms": round(statistics.mean(values), 2) if values else 0.0,
        "p50_ms": round(_percentile(values, 50), 2),
        "p95_ms": round(_percentile(values, 95), 2),
        "min_ms": round(min(values), 2) if values else 0.0,
        "max_ms": round(max(values), 2) if values else 0.0,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--output", default="reports/benchmark-data/paper_detail.json")
    args = parser.parse_args()

    from fastapi.testclient import TestClient

    from app.api.main import create_app
    from app.library.library_service import LibraryService, PathIndex

    service = LibraryService()
    papers = service.registry.list_papers()
    if not papers:
        print("文献库为空，无法基准。")
        return 1

    results: dict = {"iterations": args.iterations, "papers": {}, "micro": {}}

    app = create_app()
    with TestClient(app) as client:
        # 预热（避免首次 import / 连接建立计入）
        for paper in papers:
            client.get(f"/api/v1/papers/{paper['paper_id']}")

        for paper in papers:
            paper_id = paper["paper_id"]
            file_path = str(paper.get("file_path") or "")
            endpoint_ms: list[float] = []
            for _ in range(args.iterations):
                started = time.perf_counter()
                response = client.get(f"/api/v1/papers/{paper_id}")
                endpoint_ms.append((time.perf_counter() - started) * 1000)
                if response.status_code != 200:
                    print(f"警告：{paper_id} 返回 {response.status_code}")
                    break
            results["papers"][paper_id] = {
                "title": str(paper.get("title") or "")[:60],
                "endpoint": _summary(endpoint_ms),
            }

    # 微基准：新旧两条分块计数路径（直接调用，不含 HTTP）
    index = PathIndex.build(papers)
    new_ms: list[float] = []
    old_ms: list[float] = []
    for paper in papers:
        paper_id = paper["paper_id"]
        file_path = str(paper.get("file_path") or "")
        for _ in range(args.iterations):
            started = time.perf_counter()
            service.vector_index.count_for_paper(paper_id, [file_path])
            new_ms.append((time.perf_counter() - started) * 1000)

            started = time.perf_counter()
            count = 0
            for row in service.vector_index.iter_rows():
                owner = str(row.get("paper_id") or "")
                if owner not in index.ids:
                    owner = index.resolve(
                        str(row.get("file_path") or ""), str(row.get("source") or "")
                    )
                if owner == paper_id:
                    count += 1
            old_ms.append((time.perf_counter() - started) * 1000)

    results["micro"] = {
        "new_count_for_paper": _summary(new_ms),
        "old_full_scan": _summary(old_ms),
        "speedup_mean": round(
            (statistics.mean(old_ms) / statistics.mean(new_ms)) if new_ms and statistics.mean(new_ms) else 0,
            1,
        ),
    }

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(results, ensure_ascii=False, indent=2))
    print(f"\n已写入 {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
