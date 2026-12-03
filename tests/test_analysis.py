"""解析与分析模块单元测试（**不联网**）。

运行：
    python -m unittest tests.test_analysis -v

覆盖：
    Schema 归一化与容错 / 章节切分规则 / 参考文献切分 / 提示词上下文预算 /
    JSON 清洗与重试 / 证据核验（精确、跨页、页码偏差、改写）/ 持久化与状态流转。

需要 PyMuPDF 的用例在缺少该依赖时会自动跳过（``skipUnless``）。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.analysis.analysis_service import AnalysisService, verify_evidence
from app.analysis.paper_analyzer import (
    PaperAnalyzer,
    StructuredAnalysisError,
    extract_json_object,
    strip_model_noise,
)
from app.analysis.pdf_parser import (
    _apply_sequence_filter,
    _flatten_lines,
    _is_heading,
    _split_authors,
    _split_sections,
    build_llm_context,
    parse_pdf,
)
from app.analysis.schemas import (
    ANALYSIS_FIELDS,
    AnalysisField,
    Evidence,
    PaperAnalysis,
    ParsedPaper,
    Section,
)
from app.analysis.store import (
    ANALYSIS_FAILED,
    ANALYSIS_OK,
    ANALYSIS_SKIPPED,
    PARSE_NEEDS_OCR,
    PARSE_PARSED,
    AnalysisStore,
)
from app.llm.client import OllamaResponse

try:
    import pymupdf

    HAS_PYMUPDF = True
except ImportError:  # pragma: no cover
    pymupdf = None  # type: ignore[assignment]
    HAS_PYMUPDF = False


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


def full_payload(**overrides) -> dict:
    """构造一份完整的 10 字段 LLM 输出。"""
    payload = {
        name: {"summary": f"{name} 的概括", "items": [], "pages": [1],
               "evidence": [{"quote": f"{name} 的原文证据片段内容", "page": 1}]}
        for name in ANALYSIS_FIELDS
    }
    payload.update(overrides)
    return payload


class FakeClient:
    """假 Ollama 客户端：按顺序返回预置响应，并记录调用。"""

    model = "qwen3:4b"

    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []

    def generate_detail(self, prompt: str, **kwargs) -> OllamaResponse:
        self.calls.append(prompt)
        item = self.responses.pop(0) if self.responses else ""
        if isinstance(item, OllamaResponse):
            return item
        if isinstance(item, Exception):
            raise item
        return OllamaResponse(text=item, model=self.model)

    def generate(self, prompt: str, **kwargs) -> str:
        return self.generate_detail(prompt, **kwargs).text

    def is_available(self, timeout: float = 3.0) -> bool:
        return True


class StubRegistry:
    """假 PaperRegistry：只实现解析/分析用到的方法。"""

    def __init__(self, papers: list[dict]) -> None:
        self._papers = {paper["paper_id"]: paper for paper in papers}

    def get_paper(self, paper_id: str):
        return self._papers.get(paper_id)

    def list_papers(self):
        return list(self._papers.values())


def make_parsed(paper_id: str = "P-test", needs_ocr: bool = False) -> ParsedPaper:
    return ParsedPaper(
        paper_id=paper_id,
        title="Test Paper",
        authors=["A. Author"],
        abstract="We propose a test method.",
        sections=[
            Section(heading="1. Introduction", level=1, page_start=1, page_end=1,
                    text="Intro text about the problem."),
            Section(heading="2. Method", level=1, page_start=1, page_end=2,
                    text="Method text describing the model."),
        ],
        page_count=2,
        needs_ocr=needs_ocr,
        warnings=["扫描版"] if needs_ocr else [],
    )


# --------------------------------------------------------------------------- #
# 1. Schema
# --------------------------------------------------------------------------- #


class TestSchemas(unittest.TestCase):
    def test_field_normalizes_pages_and_items(self) -> None:
        field = AnalysisField(
            summary="  一些概括  ",
            items="单个条目",
            pages=[3, 1, 3, 0, "2"],
            evidence=["纯字符串证据", {"quote": "字典证据", "page": "4"}],
        )
        self.assertEqual(field.summary, "一些概括")
        self.assertEqual(field.items, ["单个条目"])
        self.assertEqual(field.pages, [1, 2, 3])  # 去重、排序、丢 0
        self.assertEqual(len(field.evidence), 2)
        self.assertEqual(field.evidence[1].page, 4)

    def test_null_like_values_become_none(self) -> None:
        for value in ("N/A", "null", "未说明", "  ", "unknown"):
            field = AnalysisField(summary=value)
            self.assertIsNone(field.summary, value)
            self.assertTrue(field.is_empty)

    def test_paper_analysis_from_payload_records_missing_fields(self) -> None:
        payload = full_payload()
        payload.pop("limitations")
        analysis = PaperAnalysis.from_llm_payload(
            payload, paper_id="P-1", title="T", model="qwen3:4b", prompt_version="v1"
        )
        self.assertEqual(len(analysis.warnings), 1)
        self.assertIn("研究局限", analysis.warnings[0])
        self.assertIsNone(analysis.limitations.summary)
        self.assertEqual(analysis.filled_field_count(), 9)

    def test_extra_keys_are_ignored(self) -> None:
        payload = full_payload()
        payload["confidence"] = 0.9
        payload["research_problem"]["extra"] = "x"
        analysis = PaperAnalysis.from_llm_payload(
            payload, paper_id="P-1", title="T", model="m", prompt_version="v1"
        )
        self.assertNotIn("confidence", analysis.model_dump())

    def test_iter_fields_order_is_stable(self) -> None:
        analysis = PaperAnalysis(paper_id="P-1")
        self.assertEqual([name for name, _ in analysis.iter_fields()], list(ANALYSIS_FIELDS))


# --------------------------------------------------------------------------- #
# 2. PDF 解析规则
# --------------------------------------------------------------------------- #


class TestParsingRules(unittest.TestCase):
    def test_split_authors_filters_noise(self) -> None:
        raw = "Ashish Vaswani, Noam Shazeer*, University of Toronto, someone@mail.com, Illia Polosukhin"
        self.assertEqual(
            _split_authors(raw),
            ["Ashish Vaswani", "Noam Shazeer", "Illia Polosukhin"],
        )

    def test_flatten_lines_merges_bare_number_with_title(self) -> None:
        pages = {1: "1\nIntroduction\nBody text here.\n2.1\nMethod\nMore body."}
        merged = _flatten_lines(pages)
        texts = [text for _, text in merged]
        self.assertIn("1. Introduction", texts)
        self.assertIn("2.1. Method", texts)
        self.assertNotIn("1", texts)

    def test_flatten_does_not_merge_across_pages(self) -> None:
        pages = {1: "Body text\n3", 2: "Introduction\nmore"}
        merged = _flatten_lines(pages)
        self.assertIn((1, "3"), merged)
        self.assertIn((2, "Introduction"), merged)

    def test_heading_accepts_real_sections(self) -> None:
        for line, level in (
            ("1. Introduction", 1),
            ("3.2. Attention", 2),
            ("3.2.1. Scaled Dot-Product Attention", 3),
            ("5. Training", 1),      # 单词标题必须被接受
            ("Abstract", 1),
            ("References", 1),
        ):
            ok, text, got_level = _is_heading(line, {}, 0.0)
            self.assertTrue(ok, line)
            self.assertEqual(text, line)
            self.assertEqual(got_level, level, line)

    def test_heading_rejects_table_rows_and_captions(self) -> None:
        for line in (
            "96.5. ConvNeXt [48]",          # 表格数值 + 引用编号
            "30.6. PointCLIPv2 [111]",
            "5. I + T + D + P + V + A *",   # 含 + 与 *
            "Pull close",                    # 图注（非 Title Case）
            "Model",                         # 单词图注（弱标题词，无法独立成立）
            "2 times faster than baseline.", # 正文句
        ):
            ok, _, _ = _is_heading(line, {}, 0.0)
            self.assertFalse(ok, line)

    def test_sequence_filter_drops_and_absorbs(self) -> None:
        sections = [
            Section(heading="1. Introduction", level=1, text="intro", page_start=1, page_end=1),
            Section(heading="2. Method", level=1, text="method", page_start=2, page_end=2),
            Section(heading="3. Experiments", level=1, text="exp", page_start=3, page_end=3),
            Section(heading="4. Results", level=1, text="res", page_start=4, page_end=4),
            Section(heading="1. Expert Grouping", level=1, text="图注内容", page_start=4, page_end=4),
        ]
        kept, removed = _apply_sequence_filter(sections)
        self.assertEqual(removed, 1)
        self.assertNotIn("1. Expert Grouping", [s.heading for s in kept])
        # 被剔除章节的正文并入上一节，不丢内容
        self.assertIn("图注内容", kept[-1].text)

    def test_reference_splitting(self) -> None:
        from app.analysis.pdf_parser import _extract_references

        section = Section(
            heading="References",
            text="[1] Vaswani et al. Attention is all you need. 2017.\n"
            "[2] Devlin et al. BERT. 2019.\n"
            "[3] Brown et al. GPT-3. 2020.",
        )
        refs = _extract_references([section])
        self.assertEqual(len(refs), 3)
        self.assertIn("Vaswani", refs[0])

    def test_llm_context_respects_budget_and_has_page_markers(self) -> None:
        parsed = make_parsed()
        context = build_llm_context(parsed, max_chars=400)
        self.assertIn("[[PAGE 1]]", context)
        self.assertLess(len(context), 1200)
        self.assertIn("Test Paper", context)


class TestParserOnRealPdf(unittest.TestCase):
    """用 PyMuPDF 现场生成 PDF，验证端到端解析（不依赖仓库里的样例文件）。"""

    @classmethod
    def setUpClass(cls) -> None:
        if not HAS_PYMUPDF:
            raise unittest.SkipTest("需要 PyMuPDF")

        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.pdf_path = Path(cls.tmp.name) / "synthetic.pdf"

        document = pymupdf.open()
        page1 = document.new_page()
        page1.insert_text((72, 90), "A Synthetic Paper on Testing", fontsize=18)
        page1.insert_text((72, 120), "Alice Author, Bob Writer", fontsize=11)
        page1.insert_text((72, 150), "Abstract", fontsize=13)
        page1.insert_text((72, 170), "We study synthetic parsing in this paper.", fontsize=10)
        page1.insert_text((72, 200), "1. Introduction", fontsize=13)
        page1.insert_text((72, 220), "Parsing PDFs is hard because of layout noise.", fontsize=10)

        page2 = document.new_page()
        page2.insert_text((72, 90), "2. Method", fontsize=13)
        page2.insert_text((72, 110), "Our method extracts sections with page anchors.", fontsize=10)
        page2.insert_text((72, 160), "References", fontsize=13)
        page2.insert_text((72, 180), "[1] A. Author. Prior work. 2020.", fontsize=9)

        document.save(str(cls.pdf_path))
        document.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_parse_synthetic_pdf(self) -> None:
        parsed = parse_pdf(self.pdf_path, paper_id="P-syn")
        self.assertEqual(parsed.page_count, 2)
        self.assertIn("Synthetic", parsed.title)
        self.assertFalse(parsed.needs_ocr)
        headings = [section.heading for section in parsed.sections]
        self.assertTrue(any("Introduction" in h for h in headings), headings)
        self.assertTrue(any("Method" in h for h in headings), headings)
        self.assertTrue(any("References" in h for h in headings), headings)
        self.assertGreaterEqual(len(parsed.references), 1)
        self.assertTrue(parsed.abstract)

    def test_scanned_pdf_flags_needs_ocr(self) -> None:
        """无文本层的 PDF 应标记 needs_ocr，且不抛异常。"""
        blank_path = Path(self.tmp.name) / "blank.pdf"
        document = pymupdf.open()
        document.new_page()  # 完全空白，无文本层
        document.save(str(blank_path))
        document.close()

        parsed = parse_pdf(blank_path, paper_id="P-blank")
        self.assertTrue(parsed.needs_ocr)
        self.assertEqual(parsed.empty_pages, [1])
        self.assertTrue(any("OCR" in warning for warning in parsed.warnings))


# --------------------------------------------------------------------------- #
# 3. LLM 输出清洗与重试
# --------------------------------------------------------------------------- #


class TestAnalyzer(unittest.TestCase):
    def setUp(self) -> None:
        self.parsed = make_parsed()

    def test_strip_think_and_fence(self) -> None:
        raw = "<" + "think" + ">分析中..." + "</" + "think" + ">\n```json\n{\"a\": 1}\n```"
        self.assertEqual(strip_model_noise(raw), '{"a": 1}')

    def test_extract_json_from_surrounding_text(self) -> None:
        self.assertEqual(extract_json_object('说明文字 {"a":1} 结尾'), '{"a":1}')

    def test_success_first_attempt(self) -> None:
        client = FakeClient([json.dumps(full_payload(), ensure_ascii=False)])
        analyzer = PaperAnalyzer(client=client)
        analysis = analyzer.analyze_structured(self.parsed)

        self.assertEqual(analysis.filled_field_count(), 10)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(analysis.model, "qwen3:4b")
        self.assertEqual(analysis.paper_id, self.parsed.paper_id)

    def test_retry_on_invalid_json(self) -> None:
        client = FakeClient([
            "这不是 JSON",
            json.dumps(full_payload(), ensure_ascii=False),
        ])
        analyzer = PaperAnalyzer(client=client)
        analysis = analyzer.analyze_structured(self.parsed, max_retries=1)

        self.assertEqual(len(client.calls), 2)
        self.assertTrue(any("第 2 次尝试" in warning for warning in analysis.warnings))
        self.assertIn("未能通过校验", client.calls[1])  # 重试提示包含失败原因

    def test_retry_exhausted_raises(self) -> None:
        client = FakeClient(["坏输出", "还是坏的"])
        analyzer = PaperAnalyzer(client=client)
        with self.assertRaises(StructuredAnalysisError) as ctx:
            analyzer.analyze_structured(self.parsed, max_retries=1)
        self.assertIn("结构化抽取失败", str(ctx.exception))

    def test_truncated_output_is_flagged(self) -> None:
        response = OllamaResponse(
            text=json.dumps(full_payload(), ensure_ascii=False),
            model="qwen3:4b",
            done_reason="length",
        )
        analyzer = PaperAnalyzer(client=FakeClient([response]))
        analysis = analyzer.analyze_structured(self.parsed)
        self.assertTrue(any("token 上限" in warning for warning in analysis.warnings))

    def test_payload_missing_all_key_fields_is_rejected(self) -> None:
        client = FakeClient(['{"foo": "bar"}', json.dumps(full_payload(), ensure_ascii=False)])
        analyzer = PaperAnalyzer(client=client)
        analyzer.analyze_structured(self.parsed, max_retries=1)
        self.assertEqual(len(client.calls), 2)


# --------------------------------------------------------------------------- #
# 4. 证据核验
# --------------------------------------------------------------------------- #


def make_analysis(quote: str, page: int | None = 1) -> PaperAnalysis:
    payload = {name: {"summary": None, "items": [], "pages": [], "evidence": []}
               for name in ANALYSIS_FIELDS}
    payload["methodology"] = {
        "summary": "方法",
        "pages": [page] if page else [],
        "evidence": [{"quote": quote, "page": page}],
    }
    return PaperAnalysis.from_llm_payload(
        payload, paper_id="P-1", title="T", model="m", prompt_version="v1"
    )


class TestEvidenceVerification(unittest.TestCase):
    PAGES = {
        1: "We propose a new simple network architecture, the Transformer,\nbased solely on attention mechanisms.",
        2: "The encoder is composed of a stack of N = 6 identical layers.\nEach layer has two sub-layers. The ﬁrst is a multi-head attention\n2\n",
        3: "Figure 1: The Transformer architecture.\nmechanism, and the second is a simple, positionwise network.",
    }

    def test_exact_match_on_cited_page(self) -> None:
        analysis = make_analysis("based solely on attention mechanisms", page=1)
        checks, valid = verify_evidence(analysis, self.PAGES)
        self.assertEqual(len(checks), 1)
        self.assertTrue(checks[0].valid)
        self.assertEqual(checks[0].matched_page, 1)
        self.assertTrue(valid)
        self.assertTrue(analysis.methodology.verified)

    def test_page_offset_is_reported(self) -> None:
        analysis = make_analysis("The encoder is composed of a stack", page=1)
        checks, _ = verify_evidence(analysis, self.PAGES)
        self.assertTrue(checks[0].valid)
        self.assertEqual(checks[0].matched_page, 2)
        self.assertIn("实际位于第 2 页", checks[0].note)

    def test_cross_page_with_furniture_noise(self) -> None:
        """页码与图注插在句中时仍能匹配（第 2 页末 + 第 3 页首）。"""
        analysis = make_analysis(
            "Each layer has two sub-layers. The first is a multi-head attention mechanism, "
            "and the second is a simple, positionwise network.",
            page=2,
        )
        checks, valid = verify_evidence(analysis, self.PAGES)
        self.assertTrue(checks[0].valid, checks[0].note)
        self.assertIn("跨页", checks[0].note)
        self.assertTrue(valid)

    def test_ligature_and_punctuation_differences_tolerated(self) -> None:
        """PDF 里的连字 ﬁ 与多余空格不应导致失败。"""
        analysis = make_analysis("The first is a multi-head attention", page=2)
        checks, _ = verify_evidence(analysis, self.PAGES)
        self.assertTrue(checks[0].valid)

    def test_rewritten_quote_is_rejected(self) -> None:
        analysis = make_analysis("The model uses a completely different graph architecture", page=1)
        checks, valid = verify_evidence(analysis, self.PAGES)
        self.assertFalse(checks[0].valid)
        self.assertIn("未在 PDF 原文中找到", checks[0].note)
        self.assertFalse(valid)
        self.assertFalse(analysis.methodology.verified)

    def test_short_quote_is_rejected(self) -> None:
        analysis = make_analysis("the model", page=1)
        checks, _ = verify_evidence(analysis, self.PAGES)
        self.assertFalse(checks[0].valid)
        self.assertIn("过短", checks[0].note)

    def test_no_evidence_returns_none(self) -> None:
        analysis = PaperAnalysis(paper_id="P-1")
        checks, valid = verify_evidence(analysis, self.PAGES)
        self.assertEqual(checks, [])
        self.assertIsNone(valid)

    def test_empty_pages_returns_none(self) -> None:
        analysis = make_analysis("something long enough to verify", page=1)
        checks, valid = verify_evidence(analysis, {})
        self.assertEqual(checks, [])
        self.assertIsNone(valid)


# --------------------------------------------------------------------------- #
# 5. 持久化与编排
# --------------------------------------------------------------------------- #


class TestStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self.tmp.name)
        self.store = AnalysisStore(db_path=base / "t.sqlite", parsed_dir=base / "parsed")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parsed_roundtrip(self) -> None:
        parsed = make_parsed()
        path = self.store.save_parsed(parsed)
        self.assertTrue(path.exists())
        loaded = self.store.load_parsed("P-test")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.title, parsed.title)
        self.assertEqual(len(loaded.sections), 2)

    def test_analysis_roundtrip(self) -> None:
        analysis = PaperAnalysis.from_llm_payload(
            full_payload(), paper_id="P-1", title="T", model="qwen3:4b", prompt_version="v1"
        )
        self.store.save_analysis(analysis, parsed_path="/tmp/x.json", page_count=5)

        record = self.store.get("P-1")
        self.assertEqual(record["analysis_status"], ANALYSIS_OK)
        self.assertEqual(record["parse_status"], PARSE_PARSED)
        self.assertEqual(record["filled_fields"], 10)

        restored = self.store.load_analysis("P-1")
        self.assertIsNotNone(restored)
        self.assertEqual(restored.paper_id, "P-1")
        self.assertEqual(restored.filled_field_count(), 10)

    def test_stats_and_analyzed_ids(self) -> None:
        analysis = PaperAnalysis(paper_id="P-1")
        self.store.save_analysis(analysis)
        self.store.mark_parse("P-2", PARSE_NEEDS_OCR, error_message="扫描版")

        stats = self.store.stats()
        self.assertEqual(stats["analysis"][ANALYSIS_OK], 1)
        self.assertEqual(stats["parse"][PARSE_NEEDS_OCR], 1)
        self.assertEqual(self.store.analyzed_paper_ids(), {"P-1"})

    def test_mark_analysis_failed(self) -> None:
        self.store.mark_analysis_failed("P-3", ANALYSIS_FAILED, "模型超时")
        record = self.store.get("P-3")
        self.assertEqual(record["analysis_status"], ANALYSIS_FAILED)
        self.assertIn("模型超时", record["error_message"])


class TestAnalysisService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self.tmp.name)
        self.pdf = base / "paper.pdf"
        self.pdf.write_bytes(b"%PDF-1.4 placeholder")  # 解析器被 stub，内容无所谓

        self.store = AnalysisStore(db_path=base / "t.sqlite", parsed_dir=base / "parsed")
        self.registry = StubRegistry([
            {"paper_id": "P-1", "title": "Paper One", "file_path": str(self.pdf)},
        ])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _service(self, analyzer=None, parser=None) -> AnalysisService:
        return AnalysisService(
            registry=self.registry,
            store=self.store,
            analyzer=analyzer or PaperAnalyzer(client=FakeClient([json.dumps(full_payload(), ensure_ascii=False)])),
            parser=parser or (lambda path, paper_id: make_parsed(paper_id)),
        )

    def test_success_path_stores_everything(self) -> None:
        service = self._service()
        with patch("app.analysis.analysis_service.load_page_texts", return_value={1: "x" * 200}):
            outcome = service.analyze("P-1")

        self.assertEqual(outcome.analysis_status, ANALYSIS_OK)
        self.assertEqual(outcome.parse_status, PARSE_PARSED)
        self.assertEqual(outcome.filled_fields, 10)
        self.assertTrue(Path(self.store.parsed_path("P-1")).exists())
        self.assertIsNotNone(self.store.load_analysis("P-1"))

    def test_second_call_uses_cache(self) -> None:
        client = FakeClient([json.dumps(full_payload(), ensure_ascii=False)])
        service = self._service(analyzer=PaperAnalyzer(client=client))
        with patch("app.analysis.analysis_service.load_page_texts", return_value={}):
            service.analyze("P-1")
            second = service.analyze("P-1")

        self.assertTrue(second.from_cache)
        self.assertEqual(len(client.calls), 1)  # 没有再次调用模型

    def test_needs_ocr_skips_model(self) -> None:
        client = FakeClient([])
        service = self._service(analyzer=PaperAnalyzer(client=client))
        service._parse = lambda path, paper_id: make_parsed(paper_id, needs_ocr=True)  # type: ignore[assignment]

        outcome = service.analyze("P-1")

        self.assertEqual(outcome.parse_status, PARSE_NEEDS_OCR)
        self.assertEqual(outcome.analysis_status, ANALYSIS_SKIPPED)
        self.assertEqual(client.calls, [])

    def test_analyzer_failure_marks_status(self) -> None:
        service = self._service(analyzer=PaperAnalyzer(client=FakeClient(["坏", "坏"])))
        outcome = service.analyze("P-1", max_retries=1)

        self.assertEqual(outcome.analysis_status, ANALYSIS_FAILED)
        self.assertIn("结构化抽取失败", outcome.error_message)
        self.assertEqual(self.store.get("P-1")["analysis_status"], ANALYSIS_FAILED)

    def test_missing_paper_does_not_raise(self) -> None:
        service = self._service()
        outcome = service.analyze("P-not-exist")
        self.assertEqual(outcome.analysis_status, ANALYSIS_FAILED)
        self.assertIn("不存在", outcome.error_message)

    def test_analyze_pending_skips_done(self) -> None:
        service = self._service()
        with patch("app.analysis.analysis_service.load_page_texts", return_value={}):
            first = service.analyze_pending()
            second = service.analyze_pending()

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])  # 已完成的不再重复处理

    def test_status_summary(self) -> None:
        service = self._service()
        with patch("app.analysis.analysis_service.load_page_texts", return_value={}):
            service.analyze("P-1")
        summary = service.status()
        self.assertEqual(summary["registry_total"], 1)
        self.assertEqual(summary["analyzed"], 1)

    def test_reverify_updates_stored_flags_without_llm(self) -> None:
        """核验规则改进后，可只重跑核验而不重新调用模型。"""
        client = FakeClient([json.dumps(full_payload(), ensure_ascii=False)])
        service = self._service(analyzer=PaperAnalyzer(client=client))

        # 首次分析：核验时没有页面文本 → evidence_valid 为 None
        with patch("app.analysis.analysis_service.load_page_texts", return_value={}):
            first = service.analyze("P-1")
        self.assertIsNone(first.evidence_valid)

        # 重跑核验：这次给定包含引文的页面文本
        pages = {1: "".join(f"{name} 的原文证据片段内容" for name in ANALYSIS_FIELDS)}
        with patch("app.analysis.analysis_service.load_page_texts", return_value=pages):
            outcome = service.reverify("P-1")

        self.assertEqual(outcome.evidence_total, 10)
        self.assertEqual(outcome.evidence_passed, 10)
        self.assertTrue(outcome.evidence_valid)
        self.assertEqual(len(client.calls), 1)  # 没有再次调用模型
        self.assertTrue(self.store.load_analysis("P-1").evidence_valid)

    def test_reverify_without_analysis_fails_gracefully(self) -> None:
        service = self._service()
        outcome = service.reverify("P-1")
        self.assertEqual(outcome.analysis_status, ANALYSIS_FAILED)
        self.assertIn("没有可核验的分析结果", outcome.error_message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
