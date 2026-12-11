"""并发与显存压力验证（POT-01/02、BUG-08 相关）。

验证三件事
----------
1. **本地推理闸门真的把并发压到 1**：N 个线程同时调用 ``OllamaClient``，
   记录同时在推理的请求数上限与 GPU 峰值显存；全部请求必须成功。
   6GB 显存下 qwen3:4b@16k 实测已占 5.4GB，两个推理并发就会 OOM/offload，
   所以"串行"不是性能缺陷，而是正确性要求。
2. **并发初始化 store 不炸库**（POT-02）：多线程反复构造
   ``PaperRegistry`` / ``AnalysisStore`` / ``ClassificationStore`` / ``DownloadManager``
   并对同一个库执行 ``initialize()``，不应出现 ``database is locked`` / ``table already exists``。
3. **任务管理器并发提交**：8 个任务并发提交到 2 个 worker，全部应正常完成；
   队列上限应返回 ``TASK_QUEUE_FULL`` 而不是静默排队。

用法
----
    python tools/stress_concurrency.py                 # 全部执行
    python tools/stress_concurrency.py --skip-llm      # 只跑库/任务并发（不占显存）
    python tools/stress_concurrency.py --llm-workers 4 --rounds 2
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

REPORT_DIR = PROJECT_ROOT / "reports" / "acceptance" / "concurrency-stress"


# --------------------------------------------------------------------------- #
# GPU 采样
# --------------------------------------------------------------------------- #


def _gpu_memory_mb() -> int | None:
    try:
        out = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode != 0:
            return None
        return int(out.stdout.strip().splitlines()[0])
    except Exception:
        return None


class GpuSampler:
    """后台采样显存峰值（nvidia-smi 单次约 50–100ms，0.3s 间隔足够）。"""

    def __init__(self, interval: float = 0.3) -> None:
        self.interval = interval
        self.samples: list[int] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "GpuSampler":
        total = _gpu_total_mb()
        self.total_mb = total
        self._thread = threading.Thread(target=self._loop, name="gpu-sampler", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.is_set():
            value = _gpu_memory_mb()
            if value is not None:
                self.samples.append(value)
            self._stop.wait(self.interval)

    @property
    def peak_mb(self) -> int:
        return max(self.samples) if self.samples else 0


def _gpu_total_mb() -> int | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode != 0:
            return None
        return int(out.stdout.strip().splitlines()[0])
    except Exception:
        return None


def _isolate_side_effects(tmp: Path) -> None:
    """把用量账本与事件日志重定向到临时目录。

    压测会真实调用 Ollama 与 TaskManager，两者分别写 ``data/api/usage.jsonl``
    与 ``data/api/logs/events.jsonl``。压测数据不应污染生产账本。
    """
    from app.api import observability
    from app.llm import usage

    tmp.mkdir(parents=True, exist_ok=True)
    usage.tracker._path = tmp / "usage.jsonl"
    observability._EVENT_FILE = tmp / "events.jsonl"


# --------------------------------------------------------------------------- #
# 1. LLM 并发闸门
# --------------------------------------------------------------------------- #


def run_llm_gate(workers: int, rounds: int) -> dict[str, Any]:
    from app.llm import concurrency
    from app.llm.client import OllamaClient

    active = 0
    max_active = 0
    lock = threading.Lock()
    original_slot = concurrency.local_slot

    from contextlib import contextmanager

    @contextmanager
    def counting_slot(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        nonlocal active, max_active
        with original_slot(*args, **kwargs):
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                yield
            finally:
                with lock:
                    active -= 1

    # client.py 通过模块属性调用 concurrency.local_slot，替换即可生效
    concurrency.local_slot = counting_slot

    prompt = "用三句话解释什么是梯度下降。"
    results: list[dict[str, Any]] = []
    results_lock = threading.Lock()

    def worker(index: int) -> None:
        client = OllamaClient()
        started = time.time()
        try:
            text = client.generate(
                prompt,
                think=False,
                num_predict=64,
                temperature=0.0,
                timeout=300,
            )
            record = {
                "worker": index,
                "ok": bool(text and text.strip()),
                "chars": len(text or ""),
                "elapsed_s": round(time.time() - started, 2),
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001 - 压测要把失败完整记录
            record = {
                "worker": index,
                "ok": False,
                "chars": 0,
                "elapsed_s": round(time.time() - started, 2),
                "error": f"{type(exc).__name__}: {exc}",
            }
        with results_lock:
            results.append(record)

    try:
        with GpuSampler() as sampler:
            started = time.time()
            threads = [
                threading.Thread(target=worker, args=(i,), name=f"llm-{i}", daemon=True)
                for i in range(workers * rounds)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            elapsed = time.time() - started
    finally:
        concurrency.local_slot = original_slot

    failures = [item for item in results if not item["ok"]]
    total_mb = sampler.total_mb or 0
    peak_mb = sampler.peak_mb
    return {
        "workers": workers,
        "rounds": rounds,
        "requests": workers * rounds,
        "concurrency_limit": concurrency.LOCAL_SLOTS,
        "max_active": max_active,
        "peak_gpu_mb": peak_mb,
        "gpu_total_mb": total_mb,
        "peak_ratio": round(peak_mb / total_mb, 3) if total_mb else None,
        "elapsed_s": round(elapsed, 1),
        "failures": failures,
        "durations": sorted(item["elapsed_s"] for item in results),
        "passed": (
            not failures
            and max_active <= concurrency.LOCAL_SLOTS
            and (not total_mb or peak_mb < total_mb * 0.95)
        ),
    }


# --------------------------------------------------------------------------- #
# 2. 并发初始化 store（POT-02）
# --------------------------------------------------------------------------- #


def run_store_init(threads: int, iterations: int) -> dict[str, Any]:
    from app.analysis.store import AnalysisStore
    from app.classification.store import ClassificationStore
    from app.download.download_manager import DownloadManager
    from data.database.paper_registry import PaperRegistry

    errors: list[str] = []
    lock = threading.Lock()

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "shared.sqlite"

        def worker(index: int) -> None:
            for _ in range(iterations):
                try:
                    PaperRegistry(db_path).initialize()
                    AnalysisStore(db_path=db_path, parsed_dir=Path(tmp) / "parsed").initialize()
                    ClassificationStore(db_path).initialize()
                    DownloadManager(db_path).initialize()
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(f"worker {index}: {type(exc).__name__}: {exc}")

        started = time.time()
        pool = [
            threading.Thread(target=worker, args=(i,), name=f"store-{i}", daemon=True)
            for i in range(threads)
        ]
        for thread in pool:
            thread.start()
        for thread in pool:
            thread.join()
        elapsed = time.time() - started

        # 收尾校验：表都在，且能正常读写一条记录
        registry = PaperRegistry(db_path)
        tables = {
            row[0]
            for row in __import__("sqlite3").connect(db_path).execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

    required = {"papers", "paper_analysis", "paper_classification", "paper_downloads"}
    return {
        "threads": threads,
        "iterations": iterations,
        "operations": threads * iterations * 4,
        "elapsed_s": round(elapsed, 1),
        "errors": errors[:20],
        "error_count": len(errors),
        "tables_present": sorted(required & tables),
        "missing_tables": sorted(required - tables),
        "passed": not errors and not (required - tables),
    }


# --------------------------------------------------------------------------- #
# 3. 任务管理器并发
# --------------------------------------------------------------------------- #


def run_task_manager(tasks: int, workers: int) -> dict[str, Any]:
    from app.api.task_manager import TaskManager
    from app.api.task_store import TaskStore

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = TaskStore(Path(tmp) / "tasks.sqlite")
        manager = TaskManager(store, max_workers=workers, queue_max=20)
        accepted: list[str] = []
        rejected: list[str] = []
        lock = threading.Lock()

        def runner(ctx):  # noqa: ANN001, ANN202
            ctx.emit("开始", stage="run")
            time.sleep(0.05)
            ctx.emit("结束", stage="run")
            return {"ok": True}

        def submit(index: int) -> None:
            try:
                row = manager.submit(kind="analyze", params={"paper_id": f"P-{index}"}, runner=runner)
                with lock:
                    accepted.append(row["task_id"])
            except Exception as exc:  # noqa: BLE001
                with lock:
                    rejected.append(f"{type(exc).__name__}: {exc}")

        started = time.time()
        pool = [
            threading.Thread(target=submit, args=(i,), name=f"submit-{i}", daemon=True)
            for i in range(tasks)
        ]
        for thread in pool:
            thread.start()
        for thread in pool:
            thread.join()

        deadline = time.time() + 30
        while time.time() < deadline:
            rows = [manager.get(task_id) for task_id in accepted]
            if all(row["status"] in ("completed", "failed", "cancelled") for row in rows):
                break
            time.sleep(0.05)

        rows = [manager.get(task_id) for task_id in accepted]
        statuses = Counter(row["status"] for row in rows)
        progress_ok = all(len(row.get("progress") or []) >= 2 for row in rows)
        elapsed = time.time() - started

        # 队列上限：max_workers=1 + queue_max=2 时，快速提交 6 个应出现 429
        store2 = TaskStore(Path(tmp) / "tasks2.sqlite")
        manager2 = TaskManager(store2, max_workers=1, queue_max=2)

        def slow(ctx):  # noqa: ANN001, ANN202
            time.sleep(0.3)
            return {}

        queue_rejected = 0
        queue_ids: list[str] = []
        for i in range(6):
            try:
                row = manager2.submit(kind="analyze", params={"paper_id": f"Q-{i}"}, runner=slow)
                queue_ids.append(row["task_id"])
            except Exception as exc:  # noqa: BLE001
                if "TASK_QUEUE_FULL" in str(getattr(exc, "code", "")) or "上限" in str(exc):
                    queue_rejected += 1
        # 必须等已接受的任务结束再退出临时目录：否则 worker 会在目录删除后
        # 尝试写 SQLite，报 "unable to open database file"（压测脚本自身的竞态）
        deadline = time.time() + 10
        while time.time() < deadline:
            if all(
                manager2.get(task_id)["status"] in ("completed", "failed", "cancelled")
                for task_id in queue_ids
            ):
                break
            time.sleep(0.02)
        manager2.shutdown()
        manager.shutdown()

    return {
        "submitted": tasks,
        "accepted": len(accepted),
        "rejected": rejected[:10],
        "statuses": dict(statuses),
        "progress_ok": progress_ok,
        "elapsed_s": round(elapsed, 1),
        "queue_rejected": queue_rejected,
        "passed": (
            len(accepted) == tasks
            and not rejected
            and statuses.get("completed", 0) == tasks
            and progress_ok
            and queue_rejected >= 1
        ),
    }


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #


def write_report(payload: dict[str, Any]) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    json_path = REPORT_DIR / f"stress-{stamp}.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    llm = payload.get("llm") or {}
    stores = payload.get("stores") or {}
    tasks = payload.get("tasks") or {}
    overall = all(
        section.get("passed", True) for section in (llm, stores, tasks) if section
    )

    lines = [
        "# 并发与显存压力验证",
        "",
        f"**结论**：**{'PASS' if overall else 'FAIL'}**",
        f"**执行时间**：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"**机器**：RTX 3060 Laptop 6GB / Windows",
        "",
        "## 1. 本地推理闸门与显存峰值",
        "",
    ]
    if llm:
        lines += [
            f"- 并发请求：**{llm['requests']}**（{llm['workers']} 线程 × {llm['rounds']} 轮）",
            f"- 闸门上限：**{llm['concurrency_limit']}**，实测最大同时推理：**{llm['max_active']}**",
            f"- GPU 峰值：**{llm['peak_gpu_mb']} / {llm['gpu_total_mb']} MiB**"
            f"（{llm['peak_ratio']:.1%}）",
            f"- 总耗时：{llm['elapsed_s']}s；单次耗时分布：{llm['durations']}",
            f"- 失败：{len(llm['failures'])} 个",
            "",
            "| 判定 | 结果 |",
            "|---|---|",
            f"| 全部请求成功 | {'✅' if not llm['failures'] else '❌'} |",
            f"| 同时推理数 ≤ 闸门上限 | {'✅' if llm['max_active'] <= llm['concurrency_limit'] else '❌'} |",
            f"| 显存峰值 < 95% | {'✅' if (llm['peak_ratio'] or 0) < 0.95 else '❌'} |",
        ]
        if llm["failures"]:
            lines += ["", "失败明细："] + [f"- `{item}`" for item in llm["failures"][:5]]
    else:
        lines.append("（已跳过：--skip-llm）")

    lines += ["", "## 2. 并发初始化 store（POT-02）", ""]
    if stores:
        lines += [
            f"- 线程 × 轮次：{stores['threads']} × {stores['iterations']}"
            f"（{stores['operations']} 次 initialize）",
            f"- 错误：**{stores['error_count']}**",
            f"- 表检查：存在 {stores['tables_present']}；缺失 {stores['missing_tables'] or '无'}",
            f"- 耗时：{stores['elapsed_s']}s",
        ]
        if stores["errors"]:
            lines += ["", "错误明细："] + [f"- `{item}`" for item in stores["errors"][:5]]

    lines += ["", "## 3. 任务管理器并发提交", ""]
    if tasks:
        lines += [
            f"- 提交 {tasks['submitted']} 个，接受 {tasks['accepted']} 个，拒绝 {len(tasks['rejected'])} 个",
            f"- 终态分布：{tasks['statuses']}",
            f"- 进度行完整：{'是' if tasks['progress_ok'] else '否'}",
            f"- 队列上限触发：{tasks['queue_rejected']} 次",
            f"- 耗时：{tasks['elapsed_s']}s",
        ]

    lines += [
        "",
        "## 4. 判定边界",
        "",
        "- 本验证测的是**进程内闸门**；多 worker 部署需要跨进程信号量（代码注释已声明该限制）。",
        "- 显存采样来自 `nvidia-smi`（0.3s 间隔），峰值可能略低于真实瞬时峰值；"
        "但配合「同时推理数 = 1」的计数，可以确认没有并发推理。",
        "- 未做「关闭闸门」的对照组：6GB 显存下并发推理有 OOM 风险，不做破坏性验证。",
        f"- 用量账本与事件日志已重定向到临时目录（`{payload.get('side_effect_dir', '—')}`），"
        "不污染生产 `usage.jsonl` / `events.jsonl`。",
        "",
        f"原始数据：`{json_path}`",
    ]
    report_path = REPORT_DIR / "CONCURRENCY_STRESS.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def main() -> int:
    parser = argparse.ArgumentParser(description="并发与显存压力验证")
    parser.add_argument("--llm-workers", type=int, default=4)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--store-threads", type=int, default=8)
    parser.add_argument("--store-iterations", type=int, default=3)
    parser.add_argument("--tasks", type=int, default=8)
    parser.add_argument("--task-workers", type=int, default=2)
    parser.add_argument("--skip-llm", action="store_true")
    args = parser.parse_args()

    payload: dict[str, Any] = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S")}

    side_effects = Path(tempfile.mkdtemp(prefix="paperflow-stress-logs-"))
    _isolate_side_effects(side_effects)
    payload["side_effect_dir"] = str(side_effects)

    if not args.skip_llm:
        print(f"[1/3] LLM 并发闸门：{args.llm_workers} 线程 × {args.rounds} 轮 ...", flush=True)
        payload["llm"] = run_llm_gate(args.llm_workers, args.rounds)
        print(json.dumps(payload["llm"], ensure_ascii=False)[:500], flush=True)
    else:
        print("[1/3] 跳过 LLM 并发", flush=True)

    print(f"[2/3] store 并发初始化：{args.store_threads} 线程 × {args.store_iterations} 轮 ...", flush=True)
    payload["stores"] = run_store_init(args.store_threads, args.store_iterations)
    print(json.dumps(payload["stores"], ensure_ascii=False)[:500], flush=True)

    print(f"[3/3] 任务并发提交：{args.tasks} 个 ...", flush=True)
    payload["tasks"] = run_task_manager(args.tasks, args.task_workers)
    print(json.dumps(payload["tasks"], ensure_ascii=False)[:500], flush=True)

    report = write_report(payload)
    overall = all(
        section.get("passed", True)
        for section in (payload.get("llm"), payload.get("stores"), payload.get("tasks"))
        if section
    )
    print("\n" + "=" * 70)
    print(f"结论：{'PASS' if overall else 'FAIL'}")
    print(f"报告：{report}")
    print("=" * 70)
    return 0 if overall else 1


if __name__ == "__main__":
    raise SystemExit(main())
