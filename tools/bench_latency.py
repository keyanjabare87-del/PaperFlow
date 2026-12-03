"""PaperFlow 延迟基准（Phase 4）。

用法::

    D:/anaconda3/envs/local-agent/python.exe tools/bench_latency.py --out data/eval/phase4/baseline.json

只读测量（除 Ollama 模型驻留状态外，不修改任何数据）。结果 JSON 分节：
llm（冷/热生成、prompt token 数）、embedding、retrieval、intent、parse、ingest。
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

CORPUS_DB = PROJECT_ROOT / "data/eval/stage8/corpus.sqlite"
CORPUS_PARSED = PROJECT_ROOT / "data/eval/stage8/parsed"
CORPUS_CHROMA = PROJECT_ROOT / "data/eval/stage8/chroma"
ATTENTION_PDF = PROJECT_ROOT / "data/eval/stage8/papers/Attention is All you Need.pdf"
ATTENTION_PID = "P-d87d482d5ae7"


def _timed(fn, repeat=3):
    values = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        value = fn()
        values.append(time.perf_counter() - t0)
    return {"avg_s": round(statistics.mean(values), 3), "min_s": round(min(values), 3), "max_s": round(max(values), 3), "n": repeat}, value


def bench_llm(out):
    from app.llm.client import OllamaClient
    import requests

    client = OllamaClient()

    # 冷启动：先显式卸载（keep_alive=0），再测量下一次生成（含模型加载）
    requests.post(f"{client.base_url}/api/generate", json={"model": client.model, "keep_alive": 0, "prompt": " ", "stream": False}, timeout=60)
    t0 = time.perf_counter()
    client.generate("回答一个字：好", num_predict=1, think=False, temperature=0)
    cold_generate = round(time.perf_counter() - t0, 3)

    warm, _ = _timed(lambda: client.generate("回答一个字：好", num_predict=1, think=False, temperature=0), 5)
    gen32, _ = _timed(lambda: client.generate("用一句话解释注意力机制", num_predict=32, think=False, temperature=0), 3)

    out["llm"] = {
        "cold_generate_unloaded_s": cold_generate,
        "warm_generate_num1": warm,
        "generate_32_tokens": gen32,
    }

    # 嵌入模型冷/热
    from app.rag.vector_store import embeddings

    requests.post(f"{client.base_url}/api/generate", json={"model": "nomic-embed-text", "keep_alive": 0, "prompt": " ", "stream": False}, timeout=60)
    t0 = time.perf_counter()
    embeddings.embed_query("attention mechanism")
    out["embedding"] = {"cold_embed_query_s": round(time.perf_counter() - t0, 3)}
    warm_e, _ = _timed(lambda: embeddings.embed_query("attention mechanism"), 5)
    batch_e, _ = _timed(lambda: embeddings.embed_documents([f"chunk {i} attention mechanism" for i in range(8)]), 3)
    out["embedding"]["warm_query"] = warm_e
    out["embedding"]["batch_8"] = batch_e

    # 意图解析（含 LLM）——英文与中文各一次；同时记录输出 token
    from app.workflow.intent import parse_intent, rule_intent

    en_intent = rule_intent("multimodal alignment survey 2023..2025", 2026)
    out["intent"] = {"rules_en_notes": len(en_intent.notes), "rules_topic": en_intent.topic}
    for label, q in (("en", "multimodal alignment survey"), ("zh", "多模态对齐 综述")):
        t0 = time.perf_counter()
        intent = parse_intent(q, client=client)
        out["intent"][f"llm_{label}_s"] = round(time.perf_counter() - t0, 3)
        out["intent"][f"llm_{label}_topic"] = intent.topic
        out["intent"][f"llm_{label}_notes"] = len(intent.notes)


def bench_ctx_tokens(out):
    """分析提示词的真实 token 数（num_predict=1，读 prompt_eval_count）。"""
    from app.analysis.store import AnalysisStore
    from app.analysis.paper_analyzer import PaperAnalyzer
    from app.llm.client import OllamaClient

    store = AnalysisStore(db_path=CORPUS_DB, parsed_dir=CORPUS_PARSED)
    parsed = store.load_parsed(ATTENTION_PID)
    analyzer = PaperAnalyzer()
    prompt = analyzer.build_prompt(parsed)
    resp = OllamaClient().generate_detail(prompt, num_predict=1, think=False, temperature=0)
    out["ctx_check"] = {
        "prompt_chars": len(prompt),
        "prompt_eval_tokens": resp.prompt_tokens,
        "elapsed_s": round(resp.total_duration_ns / 1e9, 2) if resp.total_duration_ns else None,
    }


def bench_retrieval(out):
    from app.assist.retrieval import EvidenceRetriever

    retriever = EvidenceRetriever(db_path=CORPUS_DB, chroma_dir=CORPUS_CHROMA)
    en, _ = _timed(lambda: retriever.collect("how many attention heads", k=6, paper_ids=[ATTENTION_PID]), 3)
    zh, _ = _timed(lambda: retriever.collect("训练使用的是什么优化器？", k=6, paper_ids=[ATTENTION_PID]), 3)
    zh2, _ = _timed(lambda: retriever.collect("训练使用的是什么优化器？", k=6, paper_ids=[ATTENTION_PID]), 3)
    out["retrieval"] = {"en_k6": en, "zh_k6_first": zh, "zh_k6_repeat": zh2}


def bench_qa(out):
    from app.assist.qa import QAService

    qa = QAService(db_path=CORPUS_DB, chroma_dir=CORPUS_CHROMA)
    t0 = time.perf_counter()
    answer = qa.ask("编码器由多少层堆叠而成？", paper_ids=[ATTENTION_PID], k=6)
    out["qa"] = {
        "answerable": answer.answerable,
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "facts": len(answer.facts),
    }


def bench_parse(out):
    from app.analysis.analysis_service import AnalysisService

    service = AnalysisService()
    t0 = time.perf_counter()
    parsed = service.parse_only(ATTENTION_PID, force=True)
    out["parse"] = {"elapsed_s": round(time.perf_counter() - t0, 3), "sections": len(parsed.sections), "pages": parsed.page_count}


def bench_ingest(out):
    """全新入库 vs 同文件重复入库（当前实现会重新嵌入）。"""
    from app.discovery.schemas import PaperMetadata  # noqa: F401

    from app.services.paper_ingestion_service import PaperIngestionService

    tmp = Path(tempfile.mkdtemp(prefix="bench-ingest-"))
    db = tmp / "bench.sqlite"
    chroma = tmp / "chroma"
    service = PaperIngestionService(db_path=db, chroma_dir=chroma)
    t0 = time.perf_counter()
    first = service.ingest_pdf(ATTENTION_PDF)
    cold = round(time.perf_counter() - t0, 3)
    t0 = time.perf_counter()
    second = service.ingest_pdf(ATTENTION_PDF)
    repeat = round(time.perf_counter() - t0, 3)
    out["ingest"] = {
        "cold_full_s": cold,
        "repeat_same_pdf_s": repeat,
        "first_message": first.get("message"),
        "second_reason": second.get("reason"),
        "second_status_indexed": (second.get("paper") or {}).get("index_status"),
    }


def bench_cold_import(out):
    for module in ("app.assist.qa", "app.workflow.run_workflow"):
        t0 = time.perf_counter()
        subprocess.run([sys.executable, "-c", f"import {module}"], cwd=str(PROJECT_ROOT), capture_output=True)
        out.setdefault("cold_import", {})[module] = round(time.perf_counter() - t0, 2)


ARGS_PHASE = "run"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(PROJECT_ROOT / "data/eval/phase4/baseline.json"))
    parser.add_argument("--phase", default="run")
    parser.add_argument("--skip", default="", help="逗号分隔的跳过节：llm,ctx,retrieval,qa,parse,ingest,import")
    args = parser.parse_args()
    skip = {s.strip() for s in args.skip.split(",") if s.strip()}
    global ARGS_PHASE
    ARGS_PHASE = args.phase

    out: dict = {"phase": ARGS_PHASE}
    if "llm" not in skip:
        bench_llm(out)
    if "ctx" not in skip:
        bench_ctx_tokens(out)
    if "retrieval" not in skip:
        bench_retrieval(out)
    if "qa" not in skip:
        bench_qa(out)
    if "parse" not in skip:
        bench_parse(out)
    if "ingest" not in skip:
        bench_ingest(out)
    if "import" not in skip:
        bench_cold_import(out)

    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"\n结果已写入 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
