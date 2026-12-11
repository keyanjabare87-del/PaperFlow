"""API 延迟基准（只读接口，不会写入论文/向量/任务）。

用法::

    python tools/bench_api.py --base http://127.0.0.1:8601 --iterations 20

输出：``reports/benchmark-data/api.json`` + 控制台表格。

设计取舍
--------
- 只测 GET：POST 类接口会产生任务/写入，不适合反复压测；
- 每轮之间 sleep 20ms，避免把客户端排队误差算进服务端延迟；
- 先各打一次做预热（模型/向量库/缓存），预热数据不计入统计；
- paper 列表的 A/B 直接调用 Registry：一条走 SQL LIMIT/OFFSET，另一条复现
  "全表取回再切片"的旧实现，二者在同一进程、同一数据上对比。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports" / "benchmark-data" / "api.json"


def call(base: str, path: str, timeout: float = 60.0) -> tuple[int, float]:
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(base + path, timeout=timeout) as response:
            response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    return status, (time.perf_counter() - started) * 1000


def summarize(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    p95_index = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return {
        "n": len(values),
        "p50_ms": round(statistics.median(values), 2),
        "p95_ms": round(ordered[p95_index], 2),
        "mean_ms": round(statistics.fmean(values), 2),
        "min_ms": round(ordered[0], 2),
        "max_ms": round(ordered[-1], 2),
    }


def bench_http(base: str, iterations: int) -> dict:
    paper_id = None
    status, _ = call(base, "/api/v1/papers?page_size=1")
    if status == 200:
        with urllib.request.urlopen(base + "/api/v1/papers?page_size=1", timeout=30) as response:
            payload = json.load(response)
        items = payload.get("data", {}).get("items") or []
        if items:
            paper_id = items[0]["paper_id"]

    paths = [
        "/api/v1/health",
        "/api/v1/dashboard",
        "/api/v1/papers?page_size=20",
        "/api/v1/papers/facets",
        "/api/v1/tasks?limit=50",
        "/api/v1/models",
        "/api/v1/models/effective",
        "/api/v1/models/embedding",
        "/api/v1/usage/summary",
    ]
    if paper_id:
        paths.append(f"/api/v1/papers/{paper_id}")

    results: dict[str, dict] = {}
    for path in paths:
        call(base, path)  # 预热（缓存/连接/惰性初始化）
        samples: list[float] = []
        statuses: set[int] = set()
        for _ in range(iterations):
            status, elapsed = call(base, path)
            statuses.add(status)
            if status == 200:
                samples.append(elapsed)
            time.sleep(0.02)
        if not samples:
            results[path] = {"error": f"no successful sample, status={sorted(statuses)}"}
            continue
        results[path] = {**summarize(samples), "status": sorted(statuses)}
    return results


def bench_list_ab(iterations: int = 200) -> dict:
    """文献库列表：SQL 分页 vs 全表取回切片（同一进程、同一数据）。"""
    sys.path.insert(0, str(ROOT))
    from data.database.paper_registry import PaperRegistry

    registry = PaperRegistry()
    total = registry.count_papers()
    page_size = 20

    def new_way() -> int:
        return len(registry.list_papers(limit=page_size, offset=0))

    def old_way() -> int:
        rows = registry.list_papers()
        return len(rows[0:page_size])

    for _ in range(5):
        new_way()
        old_way()

    new_samples: list[float] = []
    old_samples: list[float] = []
    for _ in range(iterations):
        started = time.perf_counter()
        new_way()
        new_samples.append((time.perf_counter() - started) * 1000)

        started = time.perf_counter()
        old_way()
        old_samples.append((time.perf_counter() - started) * 1000)

    new_stats = summarize(new_samples)
    old_stats = summarize(old_samples)
    return {
        "papers_total": total,
        "page_size": page_size,
        "sql_pagination": new_stats,
        "full_scan_slice": old_stats,
        "speedup_mean": round(old_stats["mean_ms"] / max(new_stats["mean_ms"], 0.001), 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8601")
    parser.add_argument("--iterations", type=int, default=20)
    args = parser.parse_args()

    started = time.strftime("%Y-%m-%dT%H:%M:%S")
    http_results = bench_http(args.base.rstrip("/"), max(3, args.iterations))
    list_ab = bench_list_ab()

    payload = {
        "generated_at": started,
        "base": args.base,
        "iterations": args.iterations,
        "http": http_results,
        "papers_list_ab": list_ab,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{'endpoint':44} {'p50':>8} {'p95':>8} {'mean':>8}")
    for path, stats in http_results.items():
        if "error" in stats:
            print(f"{path:44} {stats['error']}")
            continue
        print(f"{path:44} {stats['p50_ms']:8.2f} {stats['p95_ms']:8.2f} {stats['mean_ms']:8.2f}")
    print()
    print(
        "list_papers A/B: "
        f"SQL {list_ab['sql_pagination']['mean_ms']}ms vs "
        f"full-scan {list_ab['full_scan_slice']['mean_ms']}ms "
        f"(x{list_ab['speedup_mean']}, total={list_ab['papers_total']})"
    )
    print("written", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
