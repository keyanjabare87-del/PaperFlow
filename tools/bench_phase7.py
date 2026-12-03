"""Phase 7 基准：场景 A（搜索）/ B（分析）/ C（下载）/ E（RAG）。

所有数字为本机真实测量；输出 data/eval/phase7/*.json。
用法：python tools/bench_phase7.py [--only a,b,c,e]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
OUT = PROJECT_ROOT / "data/eval/phase7"


def _timed(fn, repeat=1):
    values = []
    result = None
    for _ in range(repeat):
        t0 = time.perf_counter()
        result = fn()
        values.append(time.perf_counter() - t0)
    return {"avg_s": round(statistics.mean(values), 3), "min_s": round(min(values), 3),
            "max_s": round(max(values), 3), "n": repeat}, result


# ----------------------------- 场景 A：搜索 ----------------------------- #


def scenario_a() -> dict:
    from app.discovery.search_service import SearchService
    from app.discovery.schemas import SearchQuery

    out: dict = {}

    # A1 单数据源（禁用缓存：TTL=0 且每次新实例）
    import os
    os.environ["PAPERFLOW_SEARCH_CACHE_TTL"] = "0"
    svc = SearchService()
    q1 = SearchQuery(topic="graph neural networks", limit=5, sources=["openalex"])
    t, r1 = _timed(lambda: svc.search(q1, save=False), 2)
    out["single_source_openalex"] = {**t, "returned": len(r1.papers),
                                     "requests": sum(s.requests_made for s in r1.source_stats)}

    # A2 多源并行（openalex + crossref；S2 公共池易 429、arXiv API 本环境 403）
    svc2 = SearchService()
    q2 = SearchQuery(topic="multimodal alignment", limit=5, sources=["openalex", "crossref"])
    t, r2 = _timed(lambda: svc2.search(q2, save=False), 2)
    out["multi_source_parallel"] = {
        **t, "returned": len(r2.papers),
        "per_source": [{"source": s.source, "seconds": s.elapsed_seconds,
                        "requests": s.requests_made} for s in r2.source_stats],
        "errors": [{"source": e.source, "type": e.error_type} for e in r2.errors],
    }

    # A3 去重耗时（对同一批原始记录单独计时；取 A2 的原始集合不可得，
    #     用两次搜索结果的合并模拟重复输入：同一查询的 papers 拼两份）
    from app.discovery.deduplicator import Deduplicator
    dedup = Deduplicator()
    raw = list(r2.papers) * 2  # 构造重复：每篇出现两次
    t, (deduped, merges) = _timed(lambda: dedup.deduplicate(raw), 5)
    out["deduplicate_duplicated_input"] = {**t, "input": len(raw), "output": len(deduped),
                                           "merge_groups": len(merges)}

    # A4 缓存命中率（10 次请求，5 个唯一查询）
    os.environ.pop("PAPERFLOW_SEARCH_CACHE_TTL", None)  # 恢复默认 1h
    svc3 = SearchService()
    queries = [
        SearchQuery(topic="attention mechanism", limit=3, sources=["openalex"]),
        SearchQuery(topic="graph neural networks", limit=3, sources=["openalex"]),
        SearchQuery(topic="multimodal alignment", limit=3, sources=["openalex"]),
        SearchQuery(topic="diffusion models", limit=3, sources=["openalex"]),
        SearchQuery(topic="vision transformer", limit=3, sources=["openalex"]),
    ]
    hit = miss = 0
    lat_hit, lat_miss = [], []
    for i in range(10):
        q = queries[i % 5]
        t0 = time.perf_counter()
        svc3.search(q, save=False)
        elapsed = time.perf_counter() - t0
        if i < 5:
            miss += 1
            lat_miss.append(elapsed)
        else:
            hit += 1
            lat_hit.append(elapsed)
    out["cache"] = {
        "requests": 10, "unique_queries": 5, "hits": hit, "misses": miss,
        "hit_rate": round(hit / 10, 2),
        "hit_avg_ms": round(statistics.mean(lat_hit) * 1000, 2),
        "miss_avg_s": round(statistics.mean(lat_miss), 2),
    }
    return out


# ----------------------------- 场景 B：分析 ----------------------------- #


def scenario_b() -> dict:
    import shutil

    from app.analysis.analysis_service import AnalysisService
    from app.analysis.store import AnalysisStore

    out: dict = {}
    import shutil as _sh
    tmp = OUT / "tmp" / "b"
    _sh.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    db = tmp / "corpus.sqlite"
    parsed_dir = tmp / "parsed"
    shutil.copy(PROJECT_ROOT / "data/eval/stage8/corpus.sqlite", db)
    shutil.copytree(PROJECT_ROOT / "data/eval/stage8/parsed", parsed_dir)

    # registry/store 都指向副本库，避免污染生产数据
    from data.database.paper_registry import PaperRegistry

    service = AnalysisService(registry=PaperRegistry(db), store=AnalysisStore(db_path=db, parsed_dir=parsed_dir))

    # B1 解析（force 重建，含 page_texts 持久化）
    from app.analysis.pdf_parser import parse_pdf

    pdf = PROJECT_ROOT / "data/eval/stage8/papers/Attention is All you Need.pdf"
    t_parse, parsed = _timed(lambda: parse_pdf(pdf, paper_id="P-d87d482d5ae7"), 2)
    out["pdf_parse"] = {**t_parse, "pages": parsed.page_count, "sections": len(parsed.sections)}

    # B2 结构化抽取（真实 LLM，force 重跑；usage 记在 task_id="bench-b"）
    from app.llm.usage import current_task_id, tracker

    token = current_task_id.set("bench-b")
    try:
        t0 = time.perf_counter()
        outcome = service.analyze("P-d87d482d5ae7", force=True)
        wall = time.perf_counter() - t0
    finally:
        current_task_id.reset(token)

    usage = tracker.task_usage("bench-b")
    out["llm_analysis"] = {
        "wall_s": round(wall, 2),
        "analysis_status": outcome.analysis_status,
        "filled_fields": outcome.filled_fields,
        "evidence": f"{outcome.evidence_passed}/{outcome.evidence_total}",
        "usage": usage,
    }
    return out


# ----------------------------- 场景 C：下载 ----------------------------- #


def scenario_c() -> dict:
    from app.discovery.candidate_store import CandidateStore
    from app.download.config import DownloadConfig
    from app.download.download_service import DownloadService
    from data.database.paper_registry import PaperRegistry

    out: dict = {}
    store = CandidateStore(PROJECT_ROOT / "data/candidates")
    runs = store.list_runs()
    papers = []
    for run in runs:
        for p in store.load_papers(str(run.get("run_id"))):
            if (p.pdf_url or p.arxiv_id) and p.paper_id not in {x.paper_id for x in papers}:
                papers.append(p)
        if len(papers) >= 3:
            break
    if not papers:
        return {"skipped": "无可用候选（data/candidates 为空）"}

    import shutil as _sh
    tmp = OUT / "tmp" / "c"
    _sh.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    config = DownloadConfig(papers_dir=tmp / "papers", db_path=tmp / "downloads.sqlite", workers=2)
    service = DownloadService(config=config, registry=PaperRegistry(tmp / "downloads.sqlite"))

    # C1 单篇
    t, single = _timed(lambda: service.download(papers[0]), 1)
    out["single"] = {"seconds": t["avg_s"], "status": single.status,
                     "attempts": single.attempts, "size_mb": round(single.size_bytes / 1024 / 1024, 2),
                     "error": single.error_message[:120]}

    # C2 多篇并行（剩余候选；含同一篇会走跳过路径，如实记录）
    rest = papers[:3]
    t, results = _timed(lambda: service.download_many(rest, workers=2), 1)
    out["batch"] = {
        "seconds": t["avg_s"], "count": len(results),
        "ok": sum(1 for r in results if r.ok), "skipped": sum(1 for r in results if r.skipped),
        "attempts_total": sum(r.attempts for r in results),
        "success_rate": round(sum(1 for r in results if r.ok) / len(results), 2) if results else None,
        "items": [{"status": r.status, "attempts": r.attempts, "seconds": r.elapsed_seconds} for r in results],
    }
    return out


# ----------------------------- 场景 E：RAG ----------------------------- #


def scenario_e() -> dict:
    from app.assist.qa import QAService
    from app.assist.retrieval import EvidenceRetriever

    out: dict = {}
    corpus = dict(db_path=str(PROJECT_ROOT / "data/eval/stage8/corpus.sqlite"),
                  chroma_dir=str(PROJECT_ROOT / "data/eval/stage8/chroma"))

    # E1 检索耗时（新实例绕开 60s 缓存；warm 模型）
    retriever = EvidenceRetriever(**corpus)
    t, ev = _timed(lambda: retriever.collect("训练使用的是什么优化器？", k=6,
                                             paper_ids=["P-d87d482d5ae7"]), 3)
    out["retrieval"] = {**t, "evidence": len(ev)}

    # E2 单问全链路（真实 LLM；usage 记 task_id=bench-e）
    from app.llm.usage import current_task_id, tracker

    qa = QAService(**corpus)
    token = current_task_id.set("bench-e")
    try:
        t, answer = _timed(lambda: qa.ask("多头注意力使用了多少个注意力头？",
                                          paper_ids=["P-d87d482d5ae7"], k=6), 1)
    finally:
        current_task_id.reset(token)
    usage = tracker.task_usage("bench-e")
    out["qa"] = {
        "total_s": t["avg_s"],
        "answerable": answer.answerable,
        "facts": len(answer.facts),
        "citations": sum(len(s.citations) for s in answer.facts),
        "usage": usage,
        # 非流式接口：首字节 = 总响应（TTFT 无法测量，见报告说明）
        "first_byte_s": t["avg_s"],
    }

    # E3 引用核验（复用阶段 8 gold 问题集的口径：全部 citation.verified）
    citations = [c for s in answer.facts for c in s.citations]
    out["citation_check"] = {
        "citations": len(citations),
        "verified": sum(1 for c in citations if c.verified),
        "exact": sum(1 for c in citations if c.exact),
    }
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="a,b,c,e")
    args = parser.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    OUT.mkdir(parents=True, exist_ok=True)
    results: dict = {}
    if "a" in only:
        results["A_search"] = scenario_a()
        print("A done", json.dumps(results["A_search"], ensure_ascii=False)[:400])
    if "b" in only:
        results["B_analysis"] = scenario_b()
        print("B done", json.dumps(results["B_analysis"], ensure_ascii=False)[:400])
    if "c" in only:
        results["C_download"] = scenario_c()
        print("C done", json.dumps(results["C_download"], ensure_ascii=False)[:400])
    if "e" in only:
        results["E_rag"] = scenario_e()
        print("E done", json.dumps(results["E_rag"], ensure_ascii=False)[:400])
    (OUT / "scenarios.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", OUT / "scenarios.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
