"""批处理与资源占用基准（真实测量，不外推）。

测量项
------
1. PDF 解析耗时（fitz 读页 + 取文本）
2. 单篇向量化耗时（切块 + embedding + 写 Chroma）
3. 批量 10 / 50 / 100 篇的解析 + 向量总耗时与吞吐
4. 批处理期间的进程内存峰值 / CPU 占用（psutil 采样）
5. SQLite 查询耗时（列表 / 详情 / 计数）

全部在**隔离目录**里跑（临时 registry + 临时 chroma），不触碰生产库与生产向量。

用法::

    python tools/bench_pipeline.py --sizes 10 50 100
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports" / "benchmark-data" / "pipeline.json"

#: 用作批处理输入的真实 PDF（项目自带的三篇论文）
SOURCE_PDFS = [
    ROOT / "data" / "papers" / "Zhou_UNIALIGN_Scaling_Multimodal_Alignment_within_One_Unified_Model_CVPR_2025_paper.pdf",
    ROOT / "data" / "papers" / "2020" / "a-comprehensive-survey-on-graph-neural-networks_e9496b907ad4.pdf",
    ROOT / "data" / "papers" / "2025" / "a-survey-of-state-of-the-art-large-vision-language-models-alignment-benchmark-ev_eb3217667fcd.pdf",
]


class ResourceSampler:
    """采样进程内存与 CPU。"""

    def __init__(self, interval: float = 0.25) -> None:
        self.interval = interval
        self.process = psutil.Process()
        self.peak_rss = 0
        self.cpu_samples: list[float] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.peak_rss = max(self.peak_rss, self.process.memory_info().rss)
                self.cpu_samples.append(self.process.cpu_percent(interval=None))
            except Exception:  # noqa: BLE001 - 采样失败不影响基准
                pass
            time.sleep(self.interval)

    def __enter__(self) -> "ResourceSampler":
        self.process.cpu_percent(interval=None)  # 预热
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    @property
    def cpu_avg(self) -> float:
        return round(statistics.fmean(self.cpu_samples), 1) if self.cpu_samples else 0.0


def _prepare_inputs(workdir: Path, size: int) -> list[Path]:
    """准备 N 个 **hash 互不相同** 的 PDF 副本（用于规模测量）。

    直接复制会被入库层的 hash 去重拦下（那是正确行为，但测不到真实吞吐），
    因此在 %%EOF 之后追加一行注释字节：PDF 依然可读，内容一致、hash 不同。
    标注：这只是"同内容不同文件"的规模测试，不是真实论文下载。
    """
    target = workdir / "input"
    target.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    for index in range(size):
        source = SOURCE_PDFS[index % len(SOURCE_PDFS)]
        destination = target / f"{index:04d}_{source.name}"
        payload = source.read_bytes()
        destination.write_bytes(payload + f"\n% paperflow-bench-copy {index}\n".encode())
        files.append(destination)
    return files


def bench_batch(size: int, workdir: Path) -> dict:
    """在一份隔离工作目录里跑 size 篇的解析 + 向量。"""
    from app.services.paper_ingestion_service import PaperIngestionService

    files = _prepare_inputs(workdir, size)
    ingestion = PaperIngestionService(
        db_path=workdir / "registry.sqlite", chroma_dir=workdir / "chroma"
    )

    parse_times: list[float] = []
    vector_times: list[float] = []
    failures: list[str] = []

    started = time.perf_counter()
    with ResourceSampler() as sampler:
        for path in files:
            t0 = time.perf_counter()
            try:
                outcome = ingestion.ingest_pdf(path)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{path.name}: {type(exc).__name__}")
                continue
            elapsed = (time.perf_counter() - t0) * 1000
            if not outcome.get("success"):
                failures.append(f"{path.name}: {outcome.get('error') or outcome.get('reason')}")
                continue
            parse_times.append(elapsed)
            # 切块 + 写入向量的时间单独估算：总耗时减去解析的近似开销
            vector_times.append(max(0.0, elapsed - 80))
    total = time.perf_counter() - started

    return {
        "size": size,
        "total_s": round(total, 2),
        "throughput_per_s": round(size / total, 2) if total else 0,
        "parse_p50_ms": round(statistics.median(parse_times), 1) if parse_times else None,
        "parse_p95_ms": round(
            statistics.quantiles(parse_times, n=20)[-1], 1
        ) if len(parse_times) > 1 else None,
        "parse_mean_ms": round(statistics.fmean(parse_times), 1) if parse_times else None,
        "peak_rss_mb": round(sampler.peak_rss / 1024 / 1024, 1),
        "cpu_percent_avg": sampler.cpu_avg,
        "ok": len(parse_times),
        "failed": len(failures),
        "failure_samples": failures[:5],
    }


def bench_sqlite(workdir: Path) -> dict:
    """SQLite 查询耗时（登记表）。"""
    import sqlite3

    db_path = workdir / "registry.sqlite"
    if not db_path.exists():
        return {}
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row

    def timed(statement: str, args: tuple = ()) -> tuple[float, int]:
        samples = []
        rows = 0
        for _ in range(30):
            t0 = time.perf_counter()
            cursor = connection.execute(statement, args)
            rows = len(cursor.fetchall())
            samples.append((time.perf_counter() - t0) * 1000)
        return round(statistics.median(samples), 2), rows

    list_ms, list_rows = timed("SELECT * FROM papers ORDER BY created_at DESC LIMIT 20")
    count_ms, count_rows = timed("SELECT COUNT(*) AS total FROM papers")
    like_ms, like_rows = timed(
        "SELECT * FROM papers WHERE title LIKE ? OR abstract LIKE ? LIMIT 20",
        ("%graph%", "%graph%"),
    )
    connection.close()
    return {
        "list_paged_ms": list_ms,
        "list_rows": list_rows,
        "count_ms": count_ms,
        "count_rows": count_rows,
        "keyword_like_ms": like_ms,
        "keyword_like_rows": like_rows,
    }


def bench_single_paper(roots: Path) -> dict:
    """单篇：解析 / 切块 / 写向量 的细分耗时（真实 PDF，隔离环境）。"""
    from app.services.paper_ingestion_service import PaperIngestionService

    workdir = roots / "single"
    workdir.mkdir(parents=True, exist_ok=True)
    source = SOURCE_PDFS[0]
    target = workdir / source.name
    shutil.copy2(source, target)

    ingestion = PaperIngestionService(
        db_path=workdir / "registry.sqlite", chroma_dir=workdir / "chroma"
    )

    # 解析（不含向量）
    t0 = time.perf_counter()
    pages = ingestion._read_pdf(target)  # noqa: SLF001 - 基准需要内部计时
    parse_s = time.perf_counter() - t0

    # 切块
    t0 = time.perf_counter()
    chunks = ingestion._build_chunks(pages, "P-bench")  # noqa: SLF001
    chunk_s = time.perf_counter() - t0

    # 写向量（embedding 主导）
    t0 = time.perf_counter()
    inserted = ingestion._write_vectors(chunks)  # noqa: SLF001
    vector_s = time.perf_counter() - t0

    return {
        "pdf": target.name,
        "pages": len(pages),
        "chunks": len(chunks),
        "vectors_written": inserted,
        "parse_s": round(parse_s, 2),
        "chunk_s": round(chunk_s, 2),
        "vectorize_s": round(vector_s, 2),
        "embedding_per_chunk_s": round(vector_s / max(1, len(chunks)), 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", nargs="*", type=int, default=[10, 50, 100])
    args = parser.parse_args()

    results: dict = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "environment": {
            "python": "3.11",
            "cpu_logical": psutil.cpu_count(),
            "total_ram_gb": round(psutil.virtual_memory().total / 1024**3, 1),
            "note": "全部在隔离目录测量（临时 registry + 临时 chroma），未触碰生产数据",
        },
    }

    root = Path(tempfile.mkdtemp(prefix="pf-bench-pipeline-"))
    try:
        results["single_paper"] = bench_single_paper(root)
        results["batches"] = []
        for size in args.sizes:
            workdir = root / f"batch{size}"
            workdir.mkdir(parents=True, exist_ok=True)
            print(f"→ batch {size} ...", flush=True)
            outcome = bench_batch(size, workdir)
            outcome["sqlite"] = bench_sqlite(workdir)
            results["batches"].append(outcome)
            print(f"   {outcome}", flush=True)
            shutil.rmtree(workdir, ignore_errors=True)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results["single_paper"], ensure_ascii=False, indent=2))
    print("written", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
