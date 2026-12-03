"""评测执行器：每项指标都来自真实执行，不写死数字。

设计约束：

1. **不碰生产数据**。搜索/下载/工作流全部在临时目录 + 独立 SQLite 中跑；
   解析/分类/RAG 读取指定的库（默认是隔离副本），不写入。
2. **每项指标都能算错**。比如"元数据完整率"是按 8 个必填字段逐条统计的，
   少一个字段就掉分；不是"看起来还行"。
3. **可复现**。同一份 gold 数据 + 同一版本代码，结果应当一致；
   网络类指标（搜索/下载）会单独标注是否受外部影响。
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import tracemalloc
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from app.eval.gold import (
    ATTENTION_PAPER_ID,
    CLASSIFICATION_GOLD,
    DEDUP_CASES,
    PARSE_GOLD,
    RAG_CASES,
    REQUIRED_FIELDS,
    SEARCH_CASE,
    classify_field,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PYTHON = sys.executable


# --------------------------------------------------------------------------- #
# 通用
# --------------------------------------------------------------------------- #


def _ratio(numerator: float, denominator: float) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def _normalize(text: Any) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", str(text or "").lower())


def _tokens(text: str) -> set[str]:
    return {token for token in re.split(r"[^a-z0-9]+", (text or "").lower()) if len(token) >= 3}


# --------------------------------------------------------------------------- #
# 1. 去重
# --------------------------------------------------------------------------- #


def evaluate_dedup() -> dict[str, Any]:
    """按标注用例计算去重的 precision / recall / F1。"""
    from app.discovery.deduplicator import Deduplicator
    from app.discovery.schemas import PaperMetadata

    dedup = Deduplicator()
    rows: list[dict[str, Any]] = []
    tp = fp = tn = fn = 0

    for index, case in enumerate(DEDUP_CASES):
        left = PaperMetadata.from_dict({**case.left, "paper_id": f"L{index}"})
        right = PaperMetadata.from_dict({**case.right, "paper_id": f"R{index}"})
        merged, merges = dedup.deduplicate([left, right])
        predicted = len(merged) == 1

        if predicted and case.should_merge:
            tp += 1
            outcome = "TP"
        elif predicted and not case.should_merge:
            fp += 1
            outcome = "FP"
        elif not predicted and case.should_merge:
            fn += 1
            outcome = "FN"
        else:
            tn += 1
            outcome = "TN"

        rows.append(
            {
                "case": case.name,
                "expected_merge": case.should_merge,
                "predicted_merge": predicted,
                "outcome": outcome,
                "reason": case.reason,
                "merges": len(merges),
            }
        )

    precision = _ratio(tp, tp + fp)
    recall = _ratio(tp, tp + fn)
    f1 = round(2 * precision * recall / (precision + recall), 4) if precision + recall else 0.0

    return {
        "cases": len(DEDUP_CASES),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "accuracy": _ratio(tp + tn, len(DEDUP_CASES)),
        "details": rows,
    }


# --------------------------------------------------------------------------- #
# 2. 搜索
# --------------------------------------------------------------------------- #


def evaluate_search(workdir: Path, case=SEARCH_CASE) -> dict[str, Any]:
    """真实检索一次，统计有效率 / 完整率 / 年份合规 / 跨源合并。"""
    from app.discovery.config import DiscoveryConfig
    from app.discovery.schemas import SearchQuery
    from app.discovery.search_service import SearchService

    candidates_dir = workdir / "candidates"
    config = DiscoveryConfig.from_env()
    config.candidates_dir = candidates_dir
    service = SearchService(config)

    query = SearchQuery(
        topic=case.topic,
        year_from=case.year_from,
        limit=case.limit,
        sources=list(case.sources),
    )

    started = time.monotonic()
    result = service.search(query, save=False)
    elapsed = time.monotonic() - started

    papers = [paper.to_dict() for paper in result.papers]
    topic_tokens = _tokens(case.topic)

    relevant = 0
    for paper in papers:
        haystack = f"{paper.get('title') or ''} {paper.get('abstract') or ''} {paper.get('keywords') or ''}".lower()
        if any(token in haystack for token in topic_tokens):
            relevant += 1

    completeness: list[float] = []
    field_hits: Counter[str] = Counter()
    for paper in papers:
        hits = sum(1 for name in REQUIRED_FIELDS if classify_field(name, paper))
        for name in REQUIRED_FIELDS:
            if classify_field(name, paper):
                field_hits[name] += 1
        completeness.append(hits / len(REQUIRED_FIELDS))

    year_ok = sum(
        1
        for paper in papers
        if paper.get("year") is None or (case.year_from or 0) <= int(paper["year"])
    )

    # DedupMerge 没有 sources 字段（早期版本的指标代码读了一个不存在的属性，
    # 结果恒为 0）。改为统计"候选里保留了多个来源"的篇数——这是能直接核对的数字。
    multi_source = sum(1 for paper in papers if len(paper.get("sources") or []) > 1)
    merge_rules = Counter(merge.rule for merge in result.merges)
    fields_filled = sum(len(merge.fields_filled) for merge in result.merges)

    return {
        "query": query.describe(),
        "elapsed_seconds": round(elapsed, 1),
        "returned": len(papers),
        "raw_count": result.raw_count,
        "deduped_count": result.deduped_count,
        "merge_groups": len(result.merges),
        "merge_rules": dict(merge_rules),
        "fields_filled_by_merge": fields_filled,
        "multi_source_candidates": multi_source,
        "multi_source_ratio": _ratio(multi_source, len(papers)),
        "drop_count": len(result.drops),
        "valid_rate": _ratio(relevant, len(papers)),
        "metadata_completeness": round(sum(completeness) / len(completeness), 4) if completeness else 0.0,
        "field_completeness": {
            name: _ratio(field_hits[name], len(papers)) for name in REQUIRED_FIELDS
        },
        "year_compliance": _ratio(year_ok, len(papers)),
        "source_errors": [
            {"source": error.source, "type": error.error_type, "retryable": error.retryable}
            for error in result.errors
        ],
        "sources_used": [stat.source for stat in result.source_stats],
        "sample_titles": [paper.get("title") for paper in papers[:5]],
    }


# --------------------------------------------------------------------------- #
# 3. 下载与校验
# --------------------------------------------------------------------------- #


def evaluate_download(workdir: Path, limit: int = 3) -> dict[str, Any]:
    """真实下载若干篇 arXiv 论文，统计成功率 / PDF 有效率 / 重复下载率。"""
    from app.discovery.config import DiscoveryConfig
    from app.discovery.schemas import SearchQuery
    from app.discovery.search_service import SearchService
    from app.download.config import DownloadConfig
    from app.download.download_service import DownloadService
    from app.download.pdf_validator import validate_pdf

    discovery = DiscoveryConfig.from_env()
    discovery.candidates_dir = workdir / "candidates"
    search = SearchService(discovery)

    # 只取 arXiv（全站开放、直链稳定），避免许可判定干扰下载指标
    query = SearchQuery(
        topic="attention mechanism",
        limit=limit,
        sources=["arxiv"],
        year_from=2020,
    )
    result = search.search(query, save=False)

    papers = [paper for paper in result.papers if paper.arxiv_id][:limit]
    fixture_used = False
    if not papers:
        # arXiv 检索 API 可能 403（本机实测），但 PDF 直链仍然可用。
        # 用固定 arXiv ID 做受控下载验证，并在结果里标明这是 fixture，
        # 避免把"检索不可用"误报成"下载不可用"。
        from app.discovery.schemas import PaperMetadata

        fixture_used = True
        papers = [
            PaperMetadata(
                paper_id=f"C-fixture-{index}",
                title=title,
                authors=["Fixture"],
                year=year,
                arxiv_id=arxiv_id,
                source="arxiv",
            )
            for index, (arxiv_id, title, year) in enumerate(
                [
                    ("1706.03762", "Attention Is All You Need", 2017),
                    ("1810.04805", "BERT: Pre-training of Deep Bidirectional Transformers", 2019),
                ][:limit],
                start=1,
            )
        ]

    download_config = DownloadConfig(
        papers_dir=workdir / "papers",
        temp_dir=workdir / "papers" / ".tmp",
        db_path=workdir / "download.sqlite",
        workers=1,
    )
    service = DownloadService(config=download_config)

    started = time.monotonic()
    results = service.download_many(papers, workers=1)
    elapsed = time.monotonic() - started

    valid = 0
    sizes: list[int] = []
    for item in results:
        if item.status != "downloaded" or not item.pdf_path:
            continue
        check = validate_pdf(Path(item.pdf_path))
        if check.valid:
            valid += 1
            sizes.append(Path(item.pdf_path).stat().st_size)

    # 第二次下载同一批：应全部跳过（缓存命中），不产生重复文件
    before_files = {p.name for p in (workdir / "papers").rglob("*.pdf")}
    second = service.download_many(papers, workers=1)
    after_files = {p.name for p in (workdir / "papers").rglob("*.pdf")}
    skipped = sum(1 for item in second if item.skipped)

    # 损坏文件识别能力：把非 PDF 内容丢给校验器
    broken = workdir / "broken.pdf"
    broken.write_bytes(b"<html>not a pdf</html>")
    broken_check = validate_pdf(broken)

    downloaded = sum(1 for item in results if item.status == "downloaded")
    return {
        "attempted": len(papers),
        "fixture_used": fixture_used,
        "downloaded": downloaded,
        "success_rate": _ratio(downloaded, len(papers)),
        "valid_pdfs": valid,
        "valid_rate": _ratio(valid, downloaded),
        "avg_size_mb": round(sum(sizes) / len(sizes) / 1024 / 1024, 2) if sizes else 0.0,
        "elapsed_seconds": round(elapsed, 1),
        "second_pass_skipped": skipped,
        "duplicate_download_rate": _ratio(len(after_files) - len(before_files), len(papers)),
        "broken_file_detected": not broken_check.valid,
        "statuses": [item.status for item in results],
    }


# --------------------------------------------------------------------------- #
# 4. 解析与结构化抽取
# --------------------------------------------------------------------------- #


def evaluate_parse(db_path: Path, parsed_dir: Path) -> dict[str, Any]:
    """对照 gold 检查解析质量、字段抽取、JSON 结构、证据页码准确率。"""
    from app.analysis.analysis_service import verify_evidence
    from app.analysis.pdf_parser import load_page_texts
    from app.analysis.schemas import PaperAnalysis
    from app.analysis.store import AnalysisStore
    from data.database.paper_registry import PaperRegistry

    store = AnalysisStore(db_path=db_path, parsed_dir=parsed_dir)
    registry = PaperRegistry(db_path)
    rows: list[dict[str, Any]] = []

    page_hits = page_off_by_one = page_missing = 0
    json_parse_ok = json_schema_ok = json_checked = 0

    for gold in PARSE_GOLD:
        record = registry.get_paper(gold.paper_id)
        if not record:
            rows.append({"paper_id": gold.paper_id, "skipped": True, "reason": "库中无此论文"})
            continue

        parsed = store.load_parsed(gold.paper_id)
        analysis = store.load_analysis(gold.paper_id)
        if parsed is None:
            rows.append({"paper_id": gold.paper_id, "skipped": True, "reason": "无解析产物"})
            continue

        # JSON 结构有效性：不是"有没有章节"，而是"落库的 analysis_json
        # 能否被 json.loads 解析，并满足 PaperAnalysis 的字段契约"。
        json_state = {"parse": None, "schema": None}
        raw = store.get(gold.paper_id)
        if raw and raw.get("analysis_json"):
            json_checked += 1
            try:
                payload = json.loads(raw["analysis_json"])
                json_state["parse"] = True
                try:
                    PaperAnalysis.model_validate(payload)
                    json_state["schema"] = True
                    json_schema_ok += 1
                except Exception as exc:  # Schema 不合法要计入指标，不能静默
                    json_state["schema"] = False
                    json_state["schema_error"] = f"{type(exc).__name__}: {exc}"[:200]
            except json.JSONDecodeError as exc:
                json_state["parse"] = False
                json_state["parse_error"] = str(exc)[:200]
            json_parse_ok += int(bool(json_state["parse"]))

        title_norm = _normalize(parsed.title)
        title_ok = all(_normalize(keyword) in title_norm for keyword in gold.title_keywords)
        authors_text = " ".join(parsed.authors or [])
        author_ok = gold.first_author.lower() in authors_text.lower()

        field_results: dict[str, bool] = {}
        if analysis is not None:
            for name, keywords in gold.fields.items():
                field_value = getattr(analysis, name, None)
                if field_value is None:
                    field_results[name] = False
                    continue
                haystack = " ".join(
                    [str(field_value.summary or "")]
                    + [str(item) for item in (field_value.items or [])]
                ).lower()
                field_results[name] = any(keyword.lower() in haystack for keyword in keywords)

        # 证据页码：拿已存的分析结果重跑核验，比对"标注页"与"实际命中页"
        page_stats = {"cited": 0, "hit": 0, "off_by_one": 0, "missing": 0}
        if analysis is not None:
            try:
                pages = (parsed.page_texts if parsed and parsed.page_texts else None) or load_page_texts(
                    Path(record["file_path"])
                )
                checks, _valid = verify_evidence(analysis, pages)
                for check in checks:
                    page_stats["cited"] += 1
                    if check.matched_page is None:
                        page_stats["missing"] += 1
                    elif check.cited_page is not None and check.matched_page == check.cited_page:
                        page_stats["hit"] += 1
                    else:
                        page_stats["off_by_one"] += 1
            except Exception as exc:  # PDF 缺失等情况不该中断整个评测
                page_stats["error"] = f"{type(exc).__name__}: {exc}"

        page_hits += page_stats["hit"]
        page_off_by_one += page_stats["off_by_one"]
        page_missing += page_stats["missing"]

        rows.append(
            {
                "paper_id": gold.paper_id,
                "title_ok": title_ok,
                "author_ok": author_ok,
                "pages_ok": parsed.page_count == gold.page_count,
                "pages_found": parsed.page_count,
                "sections_ok": len(parsed.sections) >= gold.min_sections,
                "sections_found": len(parsed.sections),
                "references_ok": len(parsed.references) >= gold.min_references,
                "references_found": len(parsed.references),
                "needs_ocr": parsed.needs_ocr,
                "json": json_state,
                "fields": field_results,
                "field_accuracy": _ratio(sum(field_results.values()), len(field_results)) if field_results else 0.0,
                "page_stats": page_stats,
            }
        )

    evaluated = [row for row in rows if not row.get("skipped")]
    field_total = sum(len(row.get("fields") or {}) for row in evaluated)
    field_ok = sum(sum((row.get("fields") or {}).values()) for row in evaluated)

    return {
        "papers": len(evaluated),
        "title_accuracy": _ratio(sum(1 for row in evaluated if row["title_ok"]), len(evaluated)),
        "author_accuracy": _ratio(sum(1 for row in evaluated if row["author_ok"]), len(evaluated)),
        "page_count_accuracy": _ratio(sum(1 for row in evaluated if row["pages_ok"]), len(evaluated)),
        "section_ok_rate": _ratio(sum(1 for row in evaluated if row["sections_ok"]), len(evaluated)),
        "reference_ok_rate": _ratio(sum(1 for row in evaluated if row["references_ok"]), len(evaluated)),
        "field_accuracy": _ratio(field_ok, field_total),
        # 兼容旧字段名：真正的 JSON 有效率见 json_validity
        "json_valid_rate": _ratio(json_schema_ok, json_checked),
        "json_validity": {
            "checked": json_checked,
            "parse_ok": json_parse_ok,
            "schema_ok": json_schema_ok,
            "parse_rate": _ratio(json_parse_ok, json_checked),
            "schema_rate": _ratio(json_schema_ok, json_checked),
        },
        "evidence_page": {
            "cited": page_hits + page_off_by_one + page_missing,
            "exact_page_rate": _ratio(page_hits, page_hits + page_off_by_one + page_missing),
            "located_rate": _ratio(
                page_hits + page_off_by_one, page_hits + page_off_by_one + page_missing
            ),
            "not_found": page_missing,
        },
        "details": rows,
    }


# --------------------------------------------------------------------------- #
# 5. 分类
# --------------------------------------------------------------------------- #


def evaluate_classification(db_path: Path) -> dict[str, Any]:
    from app.classification.category_schema import load_taxonomy
    from app.classification.store import ClassificationStore

    store = ClassificationStore(db_path)
    taxonomy = load_taxonomy()
    rows: list[dict[str, Any]] = []
    hits = 0
    l2_hits = 0
    needs_correction = 0
    edited = 0

    for gold in CLASSIFICATION_GOLD:
        record = store.get(gold.paper_id)
        if not record:
            rows.append({"paper_id": gold.paper_id, "skipped": True})
            continue
        l1 = record.get("l1") or ""
        l2 = record.get("l2") or ""
        ok = _normalize(l1) == _normalize(gold.expected_l1)
        l2_ok = any(_normalize(l2) == _normalize(item) for item in gold.acceptable_l2)
        hits += int(ok)
        l2_hits += int(l2_ok or not gold.acceptable_l2)

        # 人工修正率（金标准口径）：一级错、或二级不在可接受集合，就必须人工改
        requires_fix = not ok or (bool(gold.acceptable_l2) and not l2_ok)
        needs_correction += int(requires_fix)

        tags = record.get("tags") or []
        names = [str(tag.get("tag") or "") for tag in tags]
        lowered = [name.lower() for name in names if name]
        path_names = {str(item).lower() for item in (record.get("path_names") or []) if item}
        # 同一标签出现在不同类型下是允许的（"Machine Translation" 既是关键词也是应用领域），
        # 只有**同一类型内重复**才算标签冗余。
        by_type: dict[str, list[str]] = {}
        for tag in tags:
            by_type.setdefault(str(tag.get("tag_type") or ""), []).append(
                str(tag.get("tag") or "").lower()
            )
        duplicate_same_type = sum(
            len(values) - len(set(values)) for values in by_type.values() if values
        )
        cross_type_duplicates = len(lowered) - len(set(lowered)) - duplicate_same_type
        path_name_tags = sum(1 for name in lowered if name in path_names)
        type_counts = Counter(str(tag.get("tag_type") or "") for tag in tags)
        controlled = sum(1 for tag in tags if tag.get("source") == "controlled")

        # 多标签合理性（可自动判定的硬规则，不含"语义是否贴切"的主观判断）：
        # 至少 1 个标签、同类型内无重复、不把分类路径名当标签、每类不超过 10 个。
        reasonable = (
            bool(tags)
            and duplicate_same_type == 0
            and path_name_tags == 0
            and all(count <= 10 for count in type_counts.values())
        )

        status = str(record.get("status") or "")
        was_edited = status == "edited" or bool(record.get("review_note"))
        edited += int(was_edited)

        rows.append(
            {
                "paper_id": gold.paper_id,
                "expected_l1": gold.expected_l1,
                "actual_l1": l1,
                "l1_ok": ok,
                "actual_l2": l2,
                "l2_ok": l2_ok,
                "requires_manual_fix": requires_fix,
                "confidence": record.get("confidence"),
                "needs_review": record.get("needs_review"),
                "review_reasons": record.get("review_reasons"),
                "status": status,
                "edited": was_edited,
                "tags": len(tags),
                "tag_types": dict(type_counts),
                "duplicate_same_type": duplicate_same_type,
                "cross_type_duplicates": cross_type_duplicates,
                "path_name_tags": path_name_tags,
                "multi_label_reasonable": reasonable,
                "controlled_tags": controlled,
                "controlled_ratio": _ratio(controlled, len(tags)),
            }
        )

    evaluated = [row for row in rows if not row.get("skipped")]
    return {
        "papers": len(evaluated),
        "l1_accuracy": _ratio(hits, len(evaluated)),
        "l2_accuracy": _ratio(l2_hits, len(evaluated)),
        "joint_accuracy": _ratio(
            sum(1 for row in evaluated if not row["requires_manual_fix"]), len(evaluated)
        ),
        "needs_review_rate": _ratio(
            sum(1 for row in evaluated if row["needs_review"]), len(evaluated)
        ),
        # 金标准口径：机器结果需要人工改动的比例
        "needs_correction_rate": _ratio(needs_correction, len(evaluated)),
        # 实际发生过人工编辑/确认的比例（评测语料里通常为 0，除非刚做过 edit）
        "edited_rate": _ratio(edited, len(evaluated)),
        "multi_label_reasonable_rate": _ratio(
            sum(1 for row in evaluated if row["multi_label_reasonable"]), len(evaluated)
        ),
        "avg_tags": round(sum(row["tags"] for row in evaluated) / len(evaluated), 2)
        if evaluated
        else 0.0,
        "controlled_tag_ratio": round(
            sum(row["controlled_ratio"] for row in evaluated) / len(evaluated), 4
        )
        if evaluated
        else 0.0,
        "taxonomy_nodes": taxonomy.statistics(),
        "details": rows,
    }


# --------------------------------------------------------------------------- #
# 6. RAG
# --------------------------------------------------------------------------- #


def evaluate_rag(
    db_path: Path,
    chroma_dir: Path | None = None,
    *,
    limit_cases: int | None = None,
) -> dict[str, Any]:
    """逐条跑问答基准，统计检索命中、引用有效性、拒答正确性。"""
    from app.assist.qa import QAService
    from app.assist.retrieval import EvidenceRetriever

    service = QAService(
        retriever=EvidenceRetriever(db_path=db_path, chroma_dir=chroma_dir),
    )

    cases = RAG_CASES[:limit_cases] if limit_cases else RAG_CASES
    rows: list[dict[str, Any]] = []
    retrieval_hits = 0
    answerable_ok = 0
    keyword_hits = 0
    #: 事实级别的引用有效性（分母是"模型给出的事实条数"，不是"问答条数"）
    citation_ok_facts = 0
    citation_total_facts = 0
    positive = 0

    for case in cases:
        started = time.monotonic()
        answer = service.ask(case.question, paper_ids=[ATTENTION_PAPER_ID], k=6)
        elapsed = time.monotonic() - started

        pages = {item.page for item in answer.evidence if item.page}
        retrieval_hit = bool(pages & set(case.expected_pages)) if case.expected_pages else None
        answerable_match = answer.answerable == case.answerable

        text = " ".join(
            [statement.text for statement in answer.statements]
            + [
                citation.quote
                for statement in answer.statements
                for citation in statement.citations
            ]
        ).lower()
        keyword_hit = (
            any(keyword.lower() in text for keyword in case.expected_keywords)
            if case.expected_keywords
            else None
        )
        citations_valid = all(
            citation.verified
            for statement in answer.statements
            for citation in statement.citations
        )
        facts = len(answer.facts)

        if case.answerable:
            positive += 1
            retrieval_hits += int(bool(retrieval_hit))
            keyword_hits += int(bool(keyword_hit))
        answerable_ok += int(answerable_match)
        for statement in answer.facts:
            citation_total_facts += 1
            if statement.citations and all(item.verified for item in statement.citations):
                citation_ok_facts += 1

        rows.append(
            {
                "question": case.question,
                "expected_answerable": case.answerable,
                "answerable": answer.answerable,
                "answerable_match": answerable_match,
                "retrieval_hit": retrieval_hit,
                "expected_pages": list(case.expected_pages),
                "evidence_pages": sorted(pages),
                "keyword_hit": keyword_hit,
                "facts": facts,
                "facts_text": [statement.text[:160] for statement in answer.facts],
                "inferences": len(answer.inferences),
                "rejected": len(answer.rejected),
                "citations_valid": citations_valid,
                "reason": answer.reason,
                "elapsed_seconds": round(elapsed, 1),
            }
        )

    negatives = [row for row in rows if not row["expected_answerable"]]
    return {
        "cases": len(rows),
        "retrieval_recall": _ratio(retrieval_hits, positive),
        "answerability_accuracy": _ratio(answerable_ok, len(rows)),
        "content_hit_rate": _ratio(keyword_hits, positive),
        "citation_validity_rate": _ratio(citation_ok_facts, citation_total_facts),
        "facts_total": citation_total_facts,
        "refusal_accuracy": _ratio(
            sum(1 for row in negatives if not row["answerable"]), len(negatives)
        ),
        "avg_seconds": round(sum(row["elapsed_seconds"] for row in rows) / len(rows), 1) if rows else 0,
        "details": rows,
    }


# --------------------------------------------------------------------------- #
# 7. 工作流
# --------------------------------------------------------------------------- #


def evaluate_workflow(workdir: Path, *, timeout: int = 420) -> dict[str, Any]:
    """跑一次全流程 + 一次"中断后恢复"，统计端到端成功率与耗时。

    arXiv 的检索 API 在部分网络环境下会返回 403（本机实测），此时全流程会
    因为"零候选"而失败。为了区分"代码坏了"和"数据源不可用"，先用 arXiv 跑，
    失败后自动回退到 OpenAlex + Crossref，并记录实际使用的数据源。
    """
    db = workdir / "wf.sqlite"
    common = [
        "--db", str(db),
        "--papers-dir", str(workdir / "papers"),
        "--candidates-dir", str(workdir / "candidates"),
        "--parsed-dir", str(workdir / "parsed"),
        "--report-dir", str(workdir / "reports"),
        "--library-dir", str(workdir / "library"),
        "--checkpoint-db", str(workdir / "ckpt.sqlite"),
    ]

    def run(args: list[str], timeout_s: int = timeout) -> tuple[int, str, float]:
        started = time.monotonic()
        process = subprocess.run(
            [PYTHON, "-m", "app.workflow.run_workflow", *args, *common],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        return process.returncode, (process.stdout or "") + (process.stderr or ""), time.monotonic() - started

    # ---- 全流程 ---- #
    base_args = [
        "multimodal alignment",
        "--mode", "full",
        "--limit", "3",
        "--download-limit", "1",
        "--analysis-limit", "1",
        "--analysis-timeout", "150",
        "--auto-approve",
    ]
    code, output, elapsed = run([*base_args, "--sources", "arxiv"])
    sources_used = "arxiv"
    fallback = False
    if code != 0:
        # 数据源不可用时换一个源再跑，避免把外部 403 记成端到端失败
        fallback = True
        sources_used = "openalex,crossref"
        code, output, elapsed = run([*base_args, "--sources", sources_used])

    analyzed = downloaded = 0
    if db.exists():
        with sqlite3.connect(db) as connection:
            for table in ("paper_downloads", "paper_analysis"):
                exists = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if not exists:
                    continue
                if table == "paper_downloads":
                    downloaded = connection.execute(
                        "SELECT COUNT(*) FROM paper_downloads WHERE download_status='downloaded'"
                    ).fetchone()[0]
                else:
                    analyzed = connection.execute(
                        "SELECT COUNT(*) FROM paper_analysis WHERE analysis_status='ok'"
                    ).fetchone()[0]

    stages = re.findall(r"^\[(\S+)\]", output, flags=re.MULTILINE)
    stage_ok = len(re.findall(r"\| ok \|", output)) + len(re.findall(r"状态.*ok", output))

    # ---- 中断 + 恢复 ---- #
    interrupt_code, interrupt_output, _ = run(
        [
            "retrieval augmented generation",
            "--mode", "download",
            "--limit", "2",
            "--download-limit", "1",
            "--sources", sources_used,
        ],
        timeout_s=200,
    )
    thread_match = re.search(r"thread_id=(\S+)", interrupt_output)
    resume_code = None
    resume_ok = False
    if thread_match and interrupt_code == 3:
        resume_code, resume_output, _ = run(
            ["--resume", thread_match.group(1), "--auto-approve"], timeout_s=200
        )
        resume_ok = resume_code == 0

    report_dir = workdir / "reports"
    reports = list(report_dir.glob("*.md")) if report_dir.exists() else []
    return {
        "e2e_exit_code": code,
        "sources_used": sources_used,
        "source_fallback": fallback,
        # 编排成功 = 进程正常退出且产出报告（即使某篇分析失败，流程也要走完）
        "e2e_orchestration_ok": code == 0 and bool(reports),
        # 内容成功 = 至少一篇完成下载与分析
        "e2e_success": code == 0 and analyzed >= 1 and downloaded >= 1,
        "reports": len(reports),
        "e2e_seconds": round(elapsed, 1),
        "analyzed_papers": analyzed,
        "downloaded_papers": downloaded,
        "per_paper_seconds": round(elapsed / analyzed, 1) if analyzed else None,
        "interrupt_exit_code": interrupt_code,
        "interrupt_paused": interrupt_code == 3,
        "resume_exit_code": resume_code,
        "resume_ok": resume_ok,
        "stage_mentions": len(set(stages)),
        "output_tail": output.strip().splitlines()[-6:],
    }


# --------------------------------------------------------------------------- #
# 8. 工程质量（静态）
# --------------------------------------------------------------------------- #


@dataclass
class StaticReport:
    cycles: list[list[str]] = field(default_factory=list)
    duplicate_defs: dict[str, list[str]] = field(default_factory=dict)
    bare_excepts: list[str] = field(default_factory=list)
    print_calls: Counter[str] = field(default_factory=Counter)
    logging_modules: set[str] = field(default_factory=set)
    hardcoded_paths: list[str] = field(default_factory=list)
    alter_statements: list[str] = field(default_factory=list)
    tool_names: Counter[str] = field(default_factory=Counter)
    modules: int = 0
    lines: int = 0


_APP_IMPORT = re.compile(r"^\s*from\s+(app(?:\.\w+)+)\s+import|^\s*import\s+(app(?:\.\w+)+)", re.MULTILINE)
_DEF = re.compile(r"^(?:async\s+)?def\s+(\w+)\s*\(", re.MULTILINE)
_CLASS = re.compile(r"^class\s+(\w+)", re.MULTILINE)


def _module_name(path: Path) -> str:
    relative = path.relative_to(PROJECT_ROOT).with_suffix("")
    return ".".join(relative.parts)


def evaluate_static(limit_dirs: Sequence[str] = ("app", "data/database")) -> dict[str, Any]:
    """扫描源码结构问题：循环依赖、重名定义、裸 except、硬编码路径等。"""
    files: list[Path] = []
    for directory in limit_dirs:
        files.extend(
            path
            for path in (PROJECT_ROOT / directory).rglob("*.py")
            if "__pycache__" not in path.parts
        )

    graph: dict[str, set[str]] = {}
    defines: dict[str, list[str]] = {}
    report = StaticReport(modules=len(files))

    for path in files:
        text = path.read_text(encoding="utf-8")
        module = _module_name(path)
        report.lines += text.count("\n") + 1

        imports: set[str] = set()
        for match in _APP_IMPORT.finditer(text):
            target = match.group(1) or match.group(2)
            if target.startswith("app") or target.startswith("data"):
                imports.add(target)
        graph[module] = imports

        for name in _DEF.findall(text) + _CLASS.findall(text):
            defines.setdefault(name, []).append(module)

        for index, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if re.match(r"^except\s*:\s*$", stripped):
                report.bare_excepts.append(f"{module}:{index}")
            if re.match(r"^print\(", stripped):
                report.print_calls[module] += 1
            if "logging.getLogger" in stripped:
                report.logging_modules.add(module)
            if re.search(r"[A-Za-z]:\\\\", line) and "paper_registry" not in module:
                report.hardcoded_paths.append(f"{module}:{index}")

        if re.search(r"\bALTER\s+TABLE\b", text, re.IGNORECASE):
            report.alter_statements.append(module)

    # ---- 循环依赖（Tarjan SCC） ---- #
    def strongly_connected() -> list[list[str]]:
        index_counter = [0]
        stack: list[str] = []
        lowlink: dict[str, int] = {}
        index_map: dict[str, int] = {}
        on_stack: dict[str, bool] = {}
        result: list[list[str]] = []

        def expand(node: str) -> None:
            index_map[node] = index_counter[0]
            lowlink[node] = index_counter[0]
            index_counter[0] += 1
            stack.append(node)
            on_stack[node] = True

            for target in graph.get(node, ()):
                # 只认能对应到实际文件的模块（去掉函数级导入的噪音）
                if target not in graph:
                    parent = ".".join(target.split(".")[:-1])
                    if parent not in graph:
                        continue
                    target = parent
                if target not in index_map:
                    expand(target)
                    lowlink[node] = min(lowlink[node], lowlink[target])
                elif on_stack.get(target):
                    lowlink[node] = min(lowlink[node], index_map[target])

            if lowlink[node] == index_map[node]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack[member] = False
                    component.append(member)
                    if member == node:
                        break
                if len(component) > 1:
                    result.append(sorted(component))

        sys.setrecursionlimit(10000)
        for node in list(graph):
            if node not in index_map:
                expand(node)
        return result

    # ---- 工具注册重名 ---- #
    tools_file = PROJECT_ROOT / "app" / "tools" / "paper_tools.py"
    if tools_file.exists():
        text = tools_file.read_text(encoding="utf-8")
        for block in re.split(r"@tool", text)[1:]:
            match = re.match(r"\s*\ndef\s+(\w+)", block)
            if match:
                report.tool_names[match.group(1)] += 1

    duplicates = {
        name: modules
        for name, modules in defines.items()
        if len(modules) > 1 and not name.startswith("_") and name not in {"main"}
    }

    return {
        "modules": report.modules,
        "lines": report.lines,
        "cycles": strongly_connected(),
        "duplicate_definitions": dict(sorted(duplicates.items(), key=lambda item: -len(item[1]))[:15]),
        "duplicate_definition_count": len(duplicates),
        "bare_except_count": len(report.bare_excepts),
        "bare_except_files": sorted({item.split(":")[0] for item in report.bare_excepts}),
        "print_calls": sum(report.print_calls.values()),
        "print_modules": len(report.print_calls),
        "logging_modules": len(report.logging_modules),
        "hardcoded_paths": len(report.hardcoded_paths),
        "hardcoded_path_samples": report.hardcoded_paths[:5],
        "alter_table_modules": report.alter_statements,
        "tool_total": sum(report.tool_names.values()),
        "tool_duplicates": {name: count for name, count in report.tool_names.items() if count > 1},
    }


# --------------------------------------------------------------------------- #
# 9. 内存
# --------------------------------------------------------------------------- #


def evaluate_memory() -> dict[str, Any]:
    """测量一次"检索 + 解析"的峰值内存（tracemalloc，仅 Python 对象）。"""
    from app.analysis.pdf_parser import parse_pdf

    pdf = PROJECT_ROOT / "data" / "papers" / "Attention is All you Need.pdf"
    if not pdf.exists():
        return {"skipped": True, "reason": "示例 PDF 不存在"}

    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    parsed = parse_pdf(pdf, paper_id="MEM-TEST")
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    return {
        "peak_mb": round(peak / 1024 / 1024, 2),
        "baseline_mb": round(baseline / 1024 / 1024, 2),
        "pages": parsed.page_count,
        "sections": len(parsed.sections),
        "chars": sum(len(section.text) for section in parsed.sections),
    }


# --------------------------------------------------------------------------- #
# 汇总
# --------------------------------------------------------------------------- #


def run_all(
    db_path: Path,
    parsed_dir: Path,
    workdir: Path,
    *,
    chroma_dir: Path | None = None,
    skip_network: bool = False,
    skip_llm: bool = False,
    rag_cases: int | None = None,
    only: Sequence[str] | None = None,
    progress: Any = None,
) -> dict[str, Any]:
    """依次执行各评测项，单项失败不影响其他项。

    Args:
        chroma_dir: 向量库目录。评测副本必须与 ``db_path`` 指向同一套数据，
            否则会出现"库里是 A 论文、向量库检索到 B 论文"的假指标。
        only: 只跑这些步骤（None 表示按默认组合）。长任务可以拆开跑，
            避免一次调用超过命令超时。
        progress: 进度回调，收到一行可读文本。
    """
    workdir.mkdir(parents=True, exist_ok=True)
    results: dict[str, Any] = {}
    timings: dict[str, float] = {}
    wanted = {item.strip() for item in only} if only else None

    def emit(message: str) -> None:
        if progress is not None:
            progress(message)

    def step(name: str, func, *args, **kwargs) -> None:
        if wanted is not None and name not in wanted:
            return
        emit(f"[eval] {name} …")
        started = time.monotonic()
        try:
            results[name] = func(*args, **kwargs)
        except Exception as exc:
            results[name] = {"failed": True, "error": f"{type(exc).__name__}: {exc}"}
        timings[name] = round(time.monotonic() - started, 1)
        emit(f"[eval] {name} 完成，用时 {timings[name]}s")

    step("dedup", evaluate_dedup)
    step("static", evaluate_static)
    step("memory", evaluate_memory)
    step("parse", evaluate_parse, db_path, parsed_dir)
    step("classification", evaluate_classification, db_path)

    if wanted is not None or not skip_network:
        step("search", evaluate_search, workdir / "search")
        step("download", evaluate_download, workdir / "download")
    if wanted is not None or not skip_llm:
        step("rag", evaluate_rag, db_path, chroma_dir, limit_cases=rag_cases)
        step("workflow", evaluate_workflow, workdir / "workflow")

    results["timings"] = timings
    return results
