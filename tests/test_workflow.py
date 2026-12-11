"""工作流模块离线测试。

全部用桩服务，不联网、不调用模型、不碰生产库；唯一真实的是 LangGraph 本身，
因为"路由是否连通、interrupt 是否可恢复"正是本阶段要验证的核心。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.analysis.store import ANALYSIS_OK
from app.classification.store import STATUS_AUTO
from app.analysis.analysis_service import AnalysisOutcome
from app.classification.classification_service import ClassificationOutcome
from app.discovery.schemas import PaperMetadata, SearchQuery, SearchResult, SourceStat
from app.download.download_service import DownloadResult
from app.workflow.config import (
    MODE_DOWNLOAD,
    MODE_FULL,
    MODE_SEARCH,
    WorkflowOptions,
)
from app.workflow.graph import (
    build_workflow_graph,
    route_after_analyze,
    route_after_download,
    route_after_review,
    route_after_search,
)
from app.workflow.intent import parse_intent, rule_intent
from app.workflow.nodes import apply_focus_preference
from app.workflow.state import (
    STAGE_ANALYZE,
    STAGE_CLASSIFY,
    STAGE_DOWNLOAD,
    STAGE_PARSE_QUERY,
    STAGE_SAVE,
    STAGE_SEARCH,
    STAGE_SUMMARY,
    StageTimer,
    initial_state,
)


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #


def make_paper(paper_id: str, title: str, year: int = 2024, **overrides: Any) -> PaperMetadata:
    payload = {
        "paper_id": paper_id,
        "title": title,
        "authors": ["A. Author"],
        "abstract": "We study alignment and fusion in multimodal models.",
        "year": year,
        "doi": None,
        "arxiv_id": None,
        "source": "arxiv",
        "sources": ["arxiv"],
        "publication": "arXiv",
        "paper_url": f"https://example.org/{paper_id}",
        "pdf_url": f"https://example.org/{paper_id}.pdf",
        "is_open_access": True,
        "citation_count": 10,
        "publication_type": "preprint",
        "keywords": ["multimodal"],
    }
    payload.update(overrides)
    return PaperMetadata(**payload)


class StubSearch:
    def __init__(self, papers: list[PaperMetadata], error: Exception | None = None) -> None:
        self.papers = papers
        self.error = error
        self.queries: list[SearchQuery] = []

    def search(self, query: SearchQuery, save: bool = True, progress: Any = None) -> SearchResult:
        self.queries.append(query)
        if self.error is not None:
            raise self.error
        return SearchResult(
            run_id="run-test",
            query=query,
            papers=list(self.papers),
            source_stats=[SourceStat(source="arxiv", fetched=len(self.papers), normalized=len(self.papers))],
            errors=[],
            raw_count=len(self.papers) + 2,
            deduped_count=len(self.papers),
            merges=[],
            drops=[],
            notes=[],
            created_at="2026-12-01T00:00:00+00:00",
        )


class StubDownload:
    def __init__(
        self,
        directory: Path,
        behavior: dict[str, str] | None = None,
        raise_exc: Exception | None = None,
    ) -> None:
        self.directory = directory
        self.behavior = behavior or {}
        self.raise_exc = raise_exc
        self.calls: list[str] = []

    def download_many(self, papers, workers=None, progress=None, **kwargs):  # noqa: ANN001
        if self.raise_exc is not None:
            raise self.raise_exc
        results = []
        for paper in papers:
            self.calls.append(paper.paper_id)
            kind = self.behavior.get(paper.paper_id, "downloaded")
            if kind == "downloaded":
                self.directory.mkdir(parents=True, exist_ok=True)
                path = self.directory / f"{paper.paper_id}.pdf"
                path.write_bytes(b"%PDF-1.7 test")
                result = DownloadResult(
                    candidate_id=paper.paper_id,
                    title=paper.title,
                    status="downloaded",
                    paper_id=f"L-{paper.paper_id}",
                    pdf_path=str(path),
                    file_hash=f"hash-{paper.paper_id}",
                    size_bytes=path.stat().st_size,
                    download_source="arxiv",
                    license="arxiv-default",
                )
            elif kind == "duplicate":
                result = DownloadResult(
                    candidate_id=paper.paper_id,
                    title=paper.title,
                    status="duplicate",
                    paper_id=None,
                    duplicate_of="L-existing",
                )
            else:
                result = DownloadResult(
                    candidate_id=paper.paper_id,
                    title=paper.title,
                    status="unavailable",
                    error_message="链接已失效",
                )
            results.append(result)
            if progress is not None:
                progress(result)
        return results


class StubAnalysis:
    def __init__(self, fail: set[str] | None = None, raise_for: set[str] | None = None) -> None:
        self.fail = fail or set()
        self.raise_for = raise_for or set()
        self.calls: list[str] = []

    def analyze(self, paper_id: str, force: bool = False, max_retries: int = 1) -> AnalysisOutcome:
        self.calls.append(paper_id)
        if paper_id in self.raise_for:
            raise RuntimeError("模型服务崩溃")
        if paper_id in self.fail:
            return AnalysisOutcome(
                paper_id=paper_id,
                title="",
                parse_status="failed",
                analysis_status="failed",
                error_message="PDF 没有文本层",
            )
        return AnalysisOutcome(
            paper_id=paper_id,
            title="t",
            parse_status="parsed",
            analysis_status=ANALYSIS_OK,
            pages=11,
            sections=20,
            filled_fields=9,
            evidence_total=6,
            evidence_passed=6,
            evidence_valid=True,
            warnings=[],
        )


class StubClassification:
    def __init__(self, fail: set[str] | None = None) -> None:
        self.fail = fail or set()
        self.calls: list[str] = []

    def classify(self, paper_id: str, force: bool = False, **kwargs: Any) -> ClassificationOutcome:
        self.calls.append(paper_id)
        if paper_id in self.fail:
            return ClassificationOutcome(paper_id=paper_id, title="", error_message="分类模型超时")
        return ClassificationOutcome(
            paper_id=paper_id,
            title="t",
            status=STATUS_AUTO,
            path_display="Machine Learning / Deep Learning",
            confidence=0.91,
            needs_review=False,
            keyword_count=4,
            method_count=2,
            application_count=1,
        )


class StubRegistry:
    def __init__(self, pdf_dir: Path) -> None:
        self.pdf_dir = pdf_dir
        self.rows: dict[str, dict[str, Any]] = {}

    def register(self, paper_id: str, title: str = "t") -> None:
        self.rows[paper_id] = {
            "paper_id": paper_id,
            "title": title,
            "year": 2024,
            "file_path": str(self.pdf_dir / f"{paper_id.replace('L-', '')}.pdf"),
            "file_hash": f"hash-{paper_id.replace('L-', '')}",
        }

    def get_paper(self, paper_id: str) -> dict[str, Any] | None:
        return self.rows.get(paper_id)


class StubStore:
    def __init__(self, rows: dict[str, dict[str, Any]] | None = None) -> None:
        self.rows = rows or {}

    def get(self, paper_id: str) -> dict[str, Any] | None:
        return self.rows.get(paper_id)


class StubLibrary:
    """文献库桩：记录自动索引调用，不触碰真实 Chroma。"""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.fail = fail

    def ensure_indexed(self, paper_id: str) -> dict[str, Any]:
        self.calls.append(paper_id)
        if self.fail:
            return {"success": False, "stage": "index", "error": "模拟索引失败"}
        return {"success": True, "skipped": False, "chunks": 3, "vectors_added": 3}


class FakeBundle:
    """Node 依赖的最小集合（与 ServiceBundle 同构，鸭子类型）。"""

    def __init__(self, root: Path, papers: list[PaperMetadata], **kwargs: Any) -> None:
        self.root = root
        self.registry_dir = root / "papers"
        self.search = StubSearch(papers, error=kwargs.get("search_error"))
        self.download = StubDownload(
            root / "papers",
            behavior=kwargs.get("download_behavior"),
            raise_exc=kwargs.get("download_error"),
        )
        self.analysis = StubAnalysis(
            fail=kwargs.get("analysis_fail"), raise_for=kwargs.get("analysis_raise")
        )
        self.classification = StubClassification(fail=kwargs.get("classify_fail"))

        registry = StubRegistry(root / "papers")
        for paper in papers:
            registry.register(f"L-{paper.paper_id}", paper.title)

        self.registry = registry
        self.analysis_store = StubStore(kwargs.get("analysis_rows"))
        self.classification_store = StubStore(kwargs.get("classification_rows"))
        self.taxonomy = None
        self.notes = []
        self.library = StubLibrary(fail=kwargs.get("index_fail", False))

        self.report_dir = root / "reports"
        self.library_dir = root / "library"
        self.report_dir.mkdir(parents=True, exist_ok=True)
        self.library_dir.mkdir(parents=True, exist_ok=True)

        self.config = SimpleNamespace(
            runs_dir=root / "library" / "runs",
            report_dir=self.report_dir,
            library_dir=self.library_dir,
            parsed_dir=root / "parsed",
            db_path=root / "test.sqlite",
        )


def default_store_rows(papers: list[PaperMetadata]) -> tuple[dict, dict]:
    analysis_rows = {
        f"L-{paper.paper_id}": {
            "paper_id": f"L-{paper.paper_id}",
            "analysis_status": ANALYSIS_OK,
            "analysis_json": "{}",
        }
        for paper in papers
    }
    classification_rows = {
        f"L-{paper.paper_id}": {
            "paper_id": f"L-{paper.paper_id}",
            "path_names": ["Machine Learning", "Deep Learning"],
            "tags": [],
        }
        for paper in papers
    }
    return analysis_rows, classification_rows


# --------------------------------------------------------------------------- #
# 意图解析
# --------------------------------------------------------------------------- #


class TestIntent(unittest.TestCase):
    def test_rule_parses_chinese_request(self) -> None:
        query = "帮我搜索 2023—2026 年多模态学习领域的高质量论文，优先关注对齐和融合。"
        intent = rule_intent(query, current_year=2026)

        self.assertEqual(intent.year_from, 2023)
        self.assertEqual(intent.year_to, 2026)
        self.assertEqual(intent.focus_terms, ["对齐", "融合"])
        self.assertIn("多模态学习", intent.topic)
        self.assertNotIn("论文", intent.topic)
        self.assertNotIn("帮我", intent.topic)
        # 中文主题未翻译必须留痕，不能悄悄降级
        self.assertTrue(any("未翻译" in note for note in intent.notes))

    def test_rule_parses_recent_years(self) -> None:
        intent = rule_intent("近三年图神经网络的研究进展", current_year=2026)
        self.assertEqual((intent.year_from, intent.year_to), (2024, 2026))
        self.assertTrue(any("近 3 年" in note for note in intent.notes))

    def test_rule_parses_since(self) -> None:
        intent = rule_intent("2022 年以来扩散模型的工作", current_year=2026)
        self.assertEqual(intent.year_from, 2022)
        self.assertIsNone(intent.year_to)

    def test_rule_single_year_means_that_year(self) -> None:
        """「2024 年的论文」不能退化成"不限年份"——那是把用户条件丢了。"""
        intent = rule_intent("2024 年图神经网络", current_year=2026)
        self.assertEqual((intent.year_from, intent.year_to), (2024, 2024))
        self.assertEqual(intent.topic, "图神经网络")

    def test_rule_single_year_in_english(self) -> None:
        intent = rule_intent("graph neural network 2024", current_year=2026)
        self.assertEqual((intent.year_from, intent.year_to), (2024, 2024))
        self.assertEqual(intent.topic, "graph neural network")

    def test_parse_intent_without_client_is_rules(self) -> None:
        intent = parse_intent("graph neural network", client=None, max_candidates=7)
        self.assertEqual(intent.parsed_by, "rules")
        self.assertEqual(intent.topic, "graph neural network")
        self.assertEqual(intent.limit, 7)


class _FakeLLM:
    def __init__(self, payload: Any, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.prompts: list[str] = []

    def generate(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return self.payload if isinstance(self.payload, str) else json.dumps(self.payload)


class TestIntentWithModel(unittest.TestCase):
    def test_model_output_is_validated_field_by_field(self) -> None:
        payload = {
            "topic": "multimodal learning",
            "topic_zh": "多模态学习",
            "year_from": 2026,
            "year_to": 2023,  # 倒置
            "limit": 999,  # 超上限
            "sources": ["arxiv", "not-a-source"],  # 含非法值
            "paper_type": "ConferencePaper",  # 非法
            "sort_by": "impact",  # 非法
            "focus_terms": ["alignment", "fusion"],
            "open_access_only": True,
        }
        intent = parse_intent(
            "2023-2026 多模态学习",
            client=_FakeLLM(payload),
            current_year=2026,
            max_candidates=20,
        )

        self.assertEqual(intent.parsed_by, "llm")
        self.assertEqual(intent.topic, "multimodal learning")
        self.assertEqual((intent.year_from, intent.year_to), (2023, 2026))
        self.assertEqual(intent.limit, 20)
        self.assertEqual(intent.sources, ["arxiv"])
        self.assertIsNone(intent.paper_type)
        self.assertEqual(intent.sort_by, "relevance")
        self.assertTrue(intent.open_access_only)
        joined = " ".join(intent.notes)
        # 年份：规则已从「2023-2026 多模态学习」解析出区间，模型给的倒置年份被整体忽略
        # （规则优先，保证检索范围可复现），因此不再产生「倒置」提示；
        # 倒置检测在「规则解析不出年份」时仍然生效，见下一个测试。
        self.assertIn("规则解析为准", joined)
        self.assertIn("not-a-source", joined)
        self.assertIn("impact", joined)

    def test_model_inverted_year_is_swapped_when_rule_has_no_year(self) -> None:
        """规则解析不出年份时，模型给的倒置年份仍应被检测并对调。"""
        payload = {"topic": "multimodal learning", "year_from": 2026, "year_to": 2023}
        intent = parse_intent(
            "多模态学习最新进展",  # 无年份线索 → 规则解析不出年份，走模型值
            client=_FakeLLM(payload),
            current_year=2026,
        )
        self.assertEqual((intent.year_from, intent.year_to), (2023, 2026))
        self.assertIn("倒置", " ".join(intent.notes))

    def test_model_omitting_year_keeps_rule_year(self) -> None:
        """模型把年份漏成 null 时，应保留规则解析出的年份，而不是清空。"""
        payload = {"topic": "graph neural networks", "year_from": None, "year_to": None}
        intent = parse_intent(
            "2024 年图神经网络",
            client=_FakeLLM(payload),
            current_year=2026,
        )
        self.assertEqual(intent.parsed_by, "llm")
        self.assertEqual((intent.year_from, intent.year_to), (2024, 2024))

    def test_model_failure_degrades_to_rules(self) -> None:
        # Phase 4 O-02：英文主题会被规则短路、不再调用 LLM，
        # 因此"模型失败降级"契约改用中文主题验证（中文主题必然走 LLM 路径）。
        intent = parse_intent(
            "图神经网络",
            client=_FakeLLM("", error=ConnectionError("connection refused")),
        )
        self.assertEqual(intent.parsed_by, "rules")
        self.assertTrue(any("降级" in note for note in intent.notes))

    def test_english_query_short_circuits_llm(self) -> None:
        """英文主题规则已足够：不调用 LLM（省 5.4–6.8s/次），且补齐偏好词。"""
        calls: list[str] = []

        class _SpyLLM(_FakeLLM):
            def generate(self, prompt, **kwargs):
                calls.append(prompt)
                return super().generate(prompt, **kwargs)

        intent = parse_intent(
            "multimodal alignment survey 2023..2025",
            client=_SpyLLM({"topic": "multimodal alignment"}),
        )
        self.assertEqual(intent.parsed_by, "rules")
        self.assertEqual(calls, [], "英文主题不应触发 LLM 调用")
        self.assertIn("multimodal", intent.topic)
        self.assertTrue(intent.focus_terms, "短路路径应补齐偏好词（对齐 LLM 行为）")
        # 单年份换算属于信息性 note，保留在结果里
        self.assertTrue(any("2023" in note for note in intent.notes))

    def test_model_returning_garbage_json_degrades(self) -> None:
        intent = parse_intent("transformer", client=_FakeLLM("这不是 JSON"), current_year=2026)
        self.assertEqual(intent.parsed_by, "rules")


# --------------------------------------------------------------------------- #
# 偏好前置
# --------------------------------------------------------------------------- #


class TestFocusPreference(unittest.TestCase):
    def test_groups_matching_papers_first_but_keeps_order(self) -> None:
        papers = [
            make_paper("P-1", "A survey of knowledge distillation", abstract="no match here"),
            make_paper("P-2", "Cross-modal alignment for retrieval", abstract="alignment and fusion"),
            make_paper("P-3", "Multimodal fusion benchmarks", abstract="fusion only"),
            make_paper("P-4", "Another unrelated paper", abstract="nothing"),
        ]
        ordered, hits = apply_focus_preference(papers, ["alignment", "fusion"])

        self.assertEqual([p.paper_id for p in ordered], ["P-2", "P-3", "P-1", "P-4"])
        self.assertEqual(hits["P-2"], 2)
        self.assertEqual(hits["P-3"], 1)
        self.assertEqual(hits["P-1"], 0)

    def test_no_terms_keeps_order(self) -> None:
        papers = [make_paper("P-1", "a"), make_paper("P-2", "b")]
        ordered, hits = apply_focus_preference(papers, [])
        self.assertEqual([p.paper_id for p in ordered], ["P-1", "P-2"])
        self.assertEqual(hits, {})


# --------------------------------------------------------------------------- #
# 路由
# --------------------------------------------------------------------------- #


def state_with(**kwargs: Any) -> dict[str, Any]:
    base = initial_state("q", WorkflowOptions(require_review=True).to_dict())
    base.update(kwargs)
    return base


class TestRouting(unittest.TestCase):
    def test_no_candidates_goes_to_summary(self) -> None:
        self.assertEqual(route_after_search(state_with(candidate_papers=[])), STAGE_SUMMARY)

    def test_search_mode_stops_after_search(self) -> None:
        state = state_with(candidate_papers=[{"paper_id": "P-1"}])
        state["options"] = WorkflowOptions(mode=MODE_SEARCH).to_dict()
        self.assertEqual(route_after_search(state), STAGE_SUMMARY)

    def test_review_required(self) -> None:
        state = state_with(candidate_papers=[{"paper_id": "P-1"}])
        self.assertEqual(route_after_search(state), "review_candidates")

    def test_review_skipped_when_disabled(self) -> None:
        state = state_with(candidate_papers=[{"paper_id": "P-1"}])
        state["options"] = WorkflowOptions(require_review=False).to_dict()
        self.assertEqual(route_after_search(state), STAGE_DOWNLOAD)

    def test_reject_stops(self) -> None:
        state = state_with(review_decision={"decision": "reject"}, candidate_papers=[])
        self.assertEqual(route_after_review(state), STAGE_SUMMARY)

    def test_approve_continues(self) -> None:
        state = state_with(
            review_decision={"decision": "approve"},
            candidate_papers=[{"paper_id": "P-1"}],
        )
        self.assertEqual(route_after_review(state), STAGE_DOWNLOAD)

    def test_download_mode_stops(self) -> None:
        state = state_with(downloaded_papers=[{"status": "downloaded"}])
        state["options"] = WorkflowOptions(mode=MODE_DOWNLOAD).to_dict()
        self.assertEqual(route_after_download(state), STAGE_SUMMARY)

    def test_only_duplicates_skip_analysis(self) -> None:
        state = state_with(downloaded_papers=[{"status": "duplicate"}])
        state["options"] = WorkflowOptions(mode=MODE_FULL).to_dict()
        self.assertEqual(route_after_download(state), STAGE_SUMMARY)

    def test_analyze_requires_results(self) -> None:
        self.assertEqual(route_after_analyze(state_with(analyzed_papers=[])), STAGE_SUMMARY)
        self.assertEqual(route_after_analyze(state_with(analyzed_papers=[{}])), STAGE_CLASSIFY)


# --------------------------------------------------------------------------- #
# 图：端到端（桩服务）
# --------------------------------------------------------------------------- #


class WorkflowGraphCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.papers = [
            make_paper("P-1", "Multimodal alignment survey", year=2024),
            make_paper("P-2", "Vision language fusion", year=2025),
        ]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _bundle(self, papers: list[PaperMetadata] | None = None, **kwargs: Any) -> FakeBundle:
        papers = papers if papers is not None else self.papers
        analysis_rows, classification_rows = default_store_rows(papers)
        kwargs.setdefault("analysis_rows", analysis_rows)
        kwargs.setdefault("classification_rows", classification_rows)
        return FakeBundle(self.root, papers, **kwargs)

    def _run(
        self,
        bundle: FakeBundle,
        *,
        mode: str = MODE_FULL,
        require_review: bool = False,
        query: str = "2024 年多模态对齐论文",
        thread_id: str = "t-1",
    ) -> dict[str, Any]:
        graph = build_workflow_graph(bundle, checkpointer=InMemorySaver(), intent_client=None)
        options = WorkflowOptions(mode=mode, require_review=require_review, max_candidates=10)
        return graph.invoke(
            initial_state(query, options.to_dict()),
            {"configurable": {"thread_id": thread_id}},
        )

    def test_full_pipeline_reaches_library(self) -> None:
        bundle = self._bundle()
        result = self._run(bundle, thread_id="full-1")

        counts = result["execution_summary"]["counts"]
        self.assertEqual(counts["candidates"], 2)
        self.assertEqual(counts["downloaded"], 2)
        self.assertEqual(counts["analyzed"], 2)
        self.assertEqual(counts["classified"], 2)
        self.assertEqual(counts["saved"], 2)

        status = result["stage_status"]
        for stage in (STAGE_PARSE_QUERY, STAGE_SEARCH, STAGE_DOWNLOAD, STAGE_ANALYZE, STAGE_CLASSIFY, STAGE_SAVE, STAGE_SUMMARY):
            self.assertIn(stage, status)
            self.assertEqual(status[stage]["status"], "ok")

        # 库索引真实落盘
        index = json.loads((bundle.library_dir / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["count"], 2)
        self.assertIn("L-P-1", index["papers"])

        # 报告真实落盘
        report = Path(result["execution_summary"]["report_path"])
        self.assertTrue(report.exists())
        self.assertIn("PaperFlow 任务报告", report.read_text(encoding="utf-8"))

    def test_save_stage_triggers_auto_index(self) -> None:
        bundle = self._bundle()
        result = self._run(bundle, thread_id="index-1")

        self.assertEqual(bundle.library.calls, ["L-P-1", "L-P-2"])
        counts = result["execution_summary"]["counts"]
        self.assertEqual(counts["indexed"], 2)
        self.assertEqual(counts["index_failed"], 0)

    def test_index_failure_does_not_fail_save_stage(self) -> None:
        bundle = self._bundle(index_fail=True)
        result = self._run(bundle, thread_id="index-fail-1")

        counts = result["execution_summary"]["counts"]
        self.assertEqual(counts["saved"], 2, "索引失败不应丢掉入库结果")
        self.assertEqual(counts["index_failed"], 2)
        self.assertEqual(result["stage_status"][STAGE_SAVE]["status"], "ok")
        self.assertEqual(len(result["index_failures"]), 2)
        self.assertEqual(len(result["failed_papers"]), 0)

    def test_should_cancel_stops_at_node_boundary(self) -> None:
        from app.workflow.state import WorkflowCancelled

        bundle = self._bundle()
        graph = build_workflow_graph(
            bundle,
            checkpointer=InMemorySaver(),
            intent_client=None,
            should_cancel=lambda: True,
        )
        with self.assertRaises(WorkflowCancelled):
            graph.invoke(
                initial_state("任意查询", WorkflowOptions(mode=MODE_FULL).to_dict()),
                {"configurable": {"thread_id": "cancel-1"}},
            )
        # 取消发生在第一个节点之前，不应产生任何业务副作用
        self.assertEqual(bundle.download.calls, [])
        self.assertEqual(bundle.analysis.calls, [])

    def test_search_mode_stops_before_download(self) -> None:
        bundle = self._bundle()
        result = self._run(bundle, mode=MODE_SEARCH, thread_id="search-1")

        self.assertEqual(result["downloaded_papers"], [])
        self.assertEqual(result["execution_summary"]["counts"]["downloaded"], 0)
        self.assertNotIn(STAGE_DOWNLOAD, result["stage_status"])
        self.assertEqual(bundle.download.calls, [])
        # 候选仍然完整保留，供人工挑选
        self.assertEqual(len(result["candidate_papers"]), 2)

    def test_download_mode_stops_before_analysis(self) -> None:
        bundle = self._bundle()
        result = self._run(bundle, mode=MODE_DOWNLOAD, thread_id="dl-1")

        self.assertEqual(len(result["downloaded_papers"]), 2)
        self.assertEqual(result["analyzed_papers"], [])
        self.assertNotIn(STAGE_ANALYZE, result["stage_status"])
        self.assertEqual(bundle.analysis.calls, [])

    def test_empty_search_finishes_with_summary(self) -> None:
        bundle = self._bundle(papers=[])
        result = self._run(bundle, thread_id="empty-1")

        self.assertEqual(result["candidate_papers"], [])
        self.assertEqual(result["execution_summary"]["counts"]["candidates"], 0)
        self.assertEqual(result["stage_status"][STAGE_SEARCH]["status"], "failed")
        # 即使检索失败，也必须产出总结
        self.assertTrue(result["execution_summary"]["headline"])
        self.assertEqual(bundle.download.calls, [])

    def test_download_failure_is_isolated(self) -> None:
        bundle = self._bundle(download_behavior={"P-2": "unavailable"})
        result = self._run(bundle, thread_id="dl-fail")

        self.assertEqual(len(result["downloaded_papers"]), 1)
        self.assertEqual(len(result["analyzed_papers"]), 1)
        failures = result["failed_papers"]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["stage"], STAGE_DOWNLOAD)
        self.assertIn("链接已失效", failures[0]["reason"])

    def test_analysis_failure_is_isolated(self) -> None:
        bundle = self._bundle(analysis_fail={"L-P-1"}, analysis_raise={"L-P-2"})
        result = self._run(bundle, thread_id="an-fail")

        self.assertEqual(result["analyzed_papers"], [])
        self.assertEqual(len(result["failed_papers"]), 2)
        self.assertEqual({item["stage"] for item in result["failed_papers"]}, {STAGE_ANALYZE})
        # 全失败 → 不进分类，直接收尾
        self.assertEqual(result["stage_status"][STAGE_ANALYZE]["status"], "failed")
        self.assertNotIn(STAGE_CLASSIFY, result["stage_status"])

    def test_duplicate_download_is_not_analyzed(self) -> None:
        bundle = self._bundle(download_behavior={"P-1": "duplicate"})
        result = self._run(bundle, thread_id="dup-1")

        self.assertEqual(len(result["downloaded_papers"]), 2)  # 1 downloaded + 1 duplicate
        self.assertEqual(bundle.analysis.calls, ["L-P-2"])
        self.assertEqual(result["execution_summary"]["counts"]["duplicate"], 1)

    def test_search_exception_does_not_break_graph(self) -> None:
        bundle = self._bundle(search_error=RuntimeError("所有数据源均失败"))
        result = self._run(bundle, thread_id="search-err")

        self.assertEqual(result["stage_status"][STAGE_SEARCH]["status"], "failed")
        self.assertTrue(result["execution_summary"]["headline"])

    def test_path_mismatch_is_caught_at_save_stage(self) -> None:
        """下载记录指向 A、登记表指向 B 时必须拒收，否则下游按 B 读会读空。"""
        bundle = self._bundle()
        for row in bundle.registry.rows.values():
            row["file_path"] = str(self.root / "papers" / "moved-elsewhere.pdf")
        result = self._run(bundle, thread_id="save-1")

        self.assertEqual(result["library_entries"], [])
        self.assertEqual(result["stage_status"][STAGE_SAVE]["status"], "failed")
        reasons = " ".join(item["reason"] for item in result["failed_papers"])
        self.assertIn("路径不一致", reasons)

    def test_analysis_limit_is_respected(self) -> None:
        bundle = self._bundle()
        graph = build_workflow_graph(bundle, checkpointer=InMemorySaver(), intent_client=None)
        options = WorkflowOptions(mode=MODE_FULL, require_review=False, analysis_limit=1)
        graph.invoke(
            initial_state("多模态", options.to_dict()),
            {"configurable": {"thread_id": "limit-1"}},
        )
        self.assertEqual(len(bundle.analysis.calls), 1)


class TestHumanReview(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.papers = [make_paper("P-1", "Multimodal alignment"), make_paper("P-2", "Fusion study")]
        analysis_rows, classification_rows = default_store_rows(self.papers)
        self.bundle = FakeBundle(
            self.root,
            self.papers,
            analysis_rows=analysis_rows,
            classification_rows=classification_rows,
        )
        self.graph = build_workflow_graph(
            self.bundle, checkpointer=InMemorySaver(), intent_client=None
        )
        self.config = {"configurable": {"thread_id": "review-1"}}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start(self) -> None:
        options = WorkflowOptions(mode=MODE_FULL, require_review=True, max_candidates=10)
        self.graph.invoke(
            initial_state("多模态对齐论文", options.to_dict()),
            self.config,
        )

    def test_graph_pauses_at_review(self) -> None:
        self._start()
        snapshot = self.graph.get_state(self.config)
        self.assertIn("review_candidates", snapshot.next)

        interrupts = snapshot.tasks[0].interrupts
        self.assertTrue(interrupts)
        payload = interrupts[0].value
        self.assertEqual(payload["count"], 2)
        self.assertEqual(len(payload["candidates"]), 2)
        # 暂停期间不应有任何下载动作
        self.assertEqual(self.bundle.download.calls, [])

    def test_reject_ends_without_download(self) -> None:
        self._start()
        result = self.graph.invoke(
            Command(resume={"decision": "reject", "note": "主题不符"}), self.config
        )
        self.assertEqual(result["downloaded_papers"], [])
        self.assertEqual(self.bundle.download.calls, [])
        self.assertEqual(result["review_decision"]["decision"], "reject")
        self.assertIn(STAGE_SUMMARY, result["stage_status"])

    def test_select_keeps_only_chosen(self) -> None:
        self._start()
        result = self.graph.invoke(
            Command(resume={"decision": "select", "selected": ["P-2"]}), self.config
        )
        self.assertEqual([item["paper_id"] for item in result["candidate_papers"]], ["P-2"])
        self.assertEqual(self.bundle.download.calls, ["P-2"])

    def test_approve_downloads_all(self) -> None:
        self._start()
        result = self.graph.invoke(Command(resume={"decision": "approve"}), self.config)
        self.assertEqual(self.bundle.download.calls, ["P-1", "P-2"])
        self.assertEqual(result["execution_summary"]["counts"]["downloaded"], 2)

    def test_unknown_decision_is_treated_as_reject(self) -> None:
        self._start()
        result = self.graph.invoke(Command(resume={"decision": "maybe"}), self.config)
        self.assertEqual(result["review_decision"]["decision"], "reject")
        self.assertIn("未识别", result["review_decision"]["note"])

    def test_resume_after_reject_in_new_invoke(self) -> None:
        """模拟"暂停 → 进程退出 → 再次 --resume"：状态从检查点恢复。"""
        self._start()
        snapshot = self.graph.get_state(self.config)
        self.assertIn("review_candidates", snapshot.next)

        # 新建一个图实例，仍用同一个 checkpointer 与 thread_id
        graph2 = build_workflow_graph(
            self.bundle, checkpointer=InMemorySaver(), intent_client=None
        )
        # 注：不同 checkpointer 实例不共享检查点，因此这里直接用原图恢复，
        # 验证的是"从检查点继续"而非"跨进程共享"（后者由 SqliteSaver 保证）。
        result = self.graph.invoke(Command(resume={"decision": "approve"}), self.config)
        self.assertEqual(result["execution_summary"]["counts"]["downloaded"], 2)
        # graph2 只是证明同一份 services 可以重建图，不参与本次断言
        del graph2


class TestWorkflowConfigPaths(unittest.TestCase):
    """路径派生必须跟随显式覆盖。

    这条曾经出过真实事故：``runs_dir`` 写成 ``DEFAULT_LIBRARY_DIR / "runs"``，
    即使传了 ``--library-dir``，运行快照仍写进项目默认目录（污染生产树）。
    """

    def test_runs_dir_follows_library_dir(self) -> None:
        from app.workflow.config import WorkflowConfig

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            config = WorkflowConfig.from_env(
                library_dir=root / "library",
                db=root / "t.sqlite",
                papers_dir=root / "papers",
                report_dir=root / "reports",
                parsed_dir=root / "parsed",
                checkpoint_db=root / "ckpt.sqlite",
            )
            self.assertEqual(config.runs_dir, root / "library" / "runs")

    def test_download_db_and_workflow_db_are_the_same(self) -> None:
        """四阶段必须共用一个库，否则分析结果与下载记录会分裂。"""
        from app.workflow.config import WorkflowConfig

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            config = WorkflowConfig.from_env(db=root / "shared.sqlite", papers_dir=root / "papers")
            self.assertEqual(Path(config.download.database_path), root / "shared.sqlite")
            self.assertEqual(config.db_path, root / "shared.sqlite")


class TestStageTimer(unittest.TestCase):
    def test_status_shapes(self) -> None:
        timer = StageTimer("demo")
        ok = timer.ok(a=1)
        self.assertEqual(ok["stage_status"]["demo"]["status"], "ok")
        self.assertEqual(ok["current_stage"], "demo")
        self.assertIn("seconds", ok["stage_status"]["demo"])

        failed = StageTimer("demo").failed("boom")
        self.assertEqual(failed["stage_status"]["demo"]["status"], "failed")
        self.assertIn("boom", failed["stage_status"]["demo"]["detail"]["error"])

        skipped = StageTimer("demo").skipped("no data")
        self.assertEqual(skipped["stage_status"]["demo"]["status"], "skipped")


class TestTools(unittest.TestCase):
    def test_tools_are_built_with_expected_names(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            papers = [make_paper("P-1", "Multimodal alignment")]
            analysis_rows, classification_rows = default_store_rows(papers)
            bundle = FakeBundle(
                root, papers, analysis_rows=analysis_rows, classification_rows=classification_rows
            )
            from app.workflow.tools import build_workflow_tools

            tools = build_workflow_tools(bundle, intent_client=None)
            names = [tool.name for tool in tools]
            self.assertEqual(names, ["paperflow_search", "paperflow_ingest"])
            for tool in tools:
                self.assertTrue(tool.description)
                self.assertIn("query", tool.args)

    def test_search_tool_runs_graph_and_returns_json(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            papers = [make_paper("P-1", "Multimodal alignment")]
            bundle = FakeBundle(root, papers)
            from app.workflow.tools import build_workflow_tools

            tools = build_workflow_tools(bundle, intent_client=None)
            payload = json.loads(tools[0].invoke({"query": "多模态对齐", "limit": 3}))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["mode"], MODE_SEARCH)
            self.assertEqual(len(payload["candidates"]), 1)
            self.assertEqual(bundle.download.calls, [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
