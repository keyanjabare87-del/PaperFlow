"""科研辅助模块离线测试（不联网、不调模型、不碰真实向量库）。

模型用"按顺序返回预设 JSON"的桩替代；向量库用内存替身。
真正被验证的是**校验逻辑**：哪些内容能进"事实"桶，哪些必须被拦下。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.analysis.schemas import AnalysisField, Evidence as AnalysisEvidence, PaperAnalysis
from app.assist.citation import (
    MIN_QUOTE_CHARS,
    citations_from_analysis_field,
    check_refs,
    validate_claims,
)
from app.assist.comparison import Cell, Comparer, comparison_table_text
from app.assist.deep_reading import DeepReader, extract_formulas, select_sections
from app.assist.qa import INSUFFICIENT, QAService
from app.assist.retrieval import merge_evidence
from app.assist.render import (
    LEGEND,
    render_answer,
    render_comparison,
    render_direction,
    render_gaps,
    render_reading,
)
from app.assist.research import ResearchAssistant
from app.assist.schemas import (
    LABEL_FACT,
    LABEL_INFERENCE,
    LABEL_SUGGESTION,
    Evidence,
    Statement,
)


# --------------------------------------------------------------------------- #
# 桩
# --------------------------------------------------------------------------- #


#: 中文问句会先触发一次"翻译成英文检索短语"的调用，桩需要能把两类调用分开
TRANSLATION_MARK = "英文关键词短语"


class _StubClient:
    """按顺序返回预设输出的模型桩（翻译调用单独处理，不占用预设队列）。"""

    def __init__(
        self,
        *responses: Any,
        translation: str = '{"query": "translated query terms"}',
    ) -> None:
        self.responses = list(responses)
        self.translation = translation
        self.prompts: list[str] = []

    def generate(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(prompt)
        if TRANSLATION_MARK in prompt:
            return self.translation
        if not self.responses:
            raise RuntimeError("没有更多预设响应")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)

    @property
    def answer_prompts(self) -> list[str]:
        return [prompt for prompt in self.prompts if TRANSLATION_MARK not in prompt]


class _StubRetriever:
    def __init__(self, evidence: list[Evidence], error: str = "") -> None:
        self.evidence = evidence
        self.last_error = error
        self.calls: list[dict[str, Any]] = []

    def collect(self, query: str, k: int = 6, paper_ids=None, min_score: float = 0.0):
        self.calls.append({"query": query, "k": k, "paper_ids": paper_ids})
        return list(self.evidence[:k])


def make_evidence(
    evidence_id: str = "E1",
    paper_id: str = "P-1",
    title: str = "Attention Is All You Need",
    page: int = 2,
    content: str = (
        "The Transformer is a model architecture relying entirely on an attention "
        "mechanism to draw global dependencies between input and output."
    ),
) -> Evidence:
    return Evidence(
        evidence_id=evidence_id,
        paper_id=paper_id,
        title=title,
        page=page,
        content=content,
        quote=" ".join(content.split()),
        chunk_index=0,
        score=0.82,
    )


def make_analysis(
    paper_id: str = "P-1",
    title: str = "Attention Is All You Need",
    **fields: Any,
) -> PaperAnalysis:
    payload: dict[str, Any] = {"paper_id": paper_id, "title": title}
    payload.update(fields)
    return PaperAnalysis(**payload)


def field_with_evidence(
    summary: str,
    quote: str = "We propose a new simple network architecture, the Transformer",
    page: int = 1,
    items: list[str] | None = None,
    verified: bool | None = True,
) -> AnalysisField:
    return AnalysisField(
        summary=summary,
        items=items or [],
        pages=[page],
        evidence=[AnalysisEvidence(quote=quote, page=page)],
        verified=verified,
    )


def make_sections() -> list[Any]:
    return [
        SimpleNamespace(
            heading="1 Introduction",
            text="Recurrent neural networks have been the standard for sequence modeling. " * 12,
            page_start=1,
            page_end=1,
            level=1,
        ),
        SimpleNamespace(
            heading="3 Model Architecture",
            text=(
                "The encoder is composed of a stack of N = 6 identical layers.\n"
                "Attention(Q, K, V ) = softmax(QK T / √ dk )V\n"
                "Each layer has two sub-layers, and each sub-layer employs a residual connection. "
            )
            * 4,
            page_start=2,
            page_end=3,
            level=1,
        ),
        SimpleNamespace(
            heading="References",
            text="[1] Bahdanau et al. Neural machine translation. " * 20,
            page_start=9,
            page_end=10,
            level=1,
        ),
    ]


# --------------------------------------------------------------------------- #
# 引用校验
# --------------------------------------------------------------------------- #


class TestValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.evidence = [make_evidence()]

    def _fact(self, quote: str, ids: list[str] | None = None) -> dict[str, Any]:
        return {
            "label": "fact",
            "text": "Transformer 完全依赖注意力机制",
            "evidence_ids": ids or ["E1"],
            "quotes": [{"evidence_id": (ids or ["E1"])[0], "quote": quote}],
        }

    def test_exact_quote_passes(self) -> None:
        quote = "relying entirely on an attention mechanism"
        statements, rejected = validate_claims([self._fact(quote)], self.evidence)
        self.assertEqual(len(statements), 1)
        self.assertEqual(rejected, [])
        citation = statements[0].citations[0]
        self.assertTrue(citation.verified)
        self.assertTrue(citation.exact)
        self.assertEqual(citation.page, 2)
        self.assertEqual(citation.title, "Attention Is All You Need")

    def test_normalized_quote_passes_but_flagged(self) -> None:
        """大小写/标点差异不应误杀真证据（PDF 排版差异）。"""
        quote = "RELYING entirely on an attention-mechanism"
        statements, rejected = validate_claims([self._fact(quote)], self.evidence)
        self.assertEqual(len(statements), 1, rejected)
        self.assertFalse(statements[0].citations[0].exact)

    def test_fabricated_quote_rejected(self) -> None:
        quote = "The Transformer uses convolutional layers to encode position information"
        statements, rejected = validate_claims([self._fact(quote)], self.evidence)
        self.assertEqual(statements, [])
        self.assertEqual(len(rejected), 1)
        self.assertIn("找不到", rejected[0]["reason"])

    def test_unknown_evidence_id_rejected(self) -> None:
        claim = self._fact("relying entirely on an attention mechanism", ["E9"])
        statements, rejected = validate_claims([claim], self.evidence)
        self.assertEqual(statements, [])
        self.assertIn("不存在的证据", rejected[0]["reason"])

    def test_missing_quote_rejected(self) -> None:
        claim = {"label": "fact", "text": "某个结论", "evidence_ids": ["E1"], "quotes": []}
        statements, rejected = validate_claims([claim], self.evidence)
        self.assertEqual(statements, [])
        self.assertIn("缺少原文", rejected[0]["reason"])

    def test_short_quote_rejected(self) -> None:
        claim = self._fact("the model")
        statements, rejected = validate_claims([claim], self.evidence)
        self.assertEqual(statements, [])
        self.assertIn("过短", rejected[0]["reason"])
        self.assertLess(len("the model"), MIN_QUOTE_CHARS)

    def test_relocate_to_other_evidence_of_same_paper(self) -> None:
        other = make_evidence(
            evidence_id="E2",
            page=3,
            content="We also show that the Transformer generalizes well to English constituency parsing.",
        )
        quote = "generalizes well to English constituency parsing"
        claim = {
            "label": "fact",
            "text": "模型可迁移到句法分析",
            "evidence_ids": ["E1"],
            "quotes": [{"evidence_id": "E1", "quote": quote}],
        }
        statements, rejected = validate_claims([claim], [self.evidence[0], other])
        self.assertEqual(len(statements), 1, rejected)
        citation = statements[0].citations[0]
        self.assertEqual(citation.evidence_id, "E2")
        self.assertIn("实际来自", citation.note)

    def test_inference_quotes_are_stripped(self) -> None:
        claim = {
            "label": "inference",
            "text": "作者用注意力替代循环是为了并行化",
            "evidence_ids": ["E1"],
            "quotes": [{"evidence_id": "E1", "quote": "relying entirely on an attention mechanism"}],
            "refs": ["F1"],
        }
        statements, _ = validate_claims([claim], self.evidence)
        self.assertEqual(statements[0].label, LABEL_INFERENCE)
        self.assertEqual(statements[0].citations, [])
        self.assertIn("已移除", statements[0].note)
        self.assertEqual(statements[0].refs, ["F1"])

    def test_missing_label_defaults_to_inference(self) -> None:
        """没有 label 时按推断处理——绝不默认升级成事实。"""
        claim = {"text": "这可能是一个通用架构"}
        statements, _ = validate_claims([claim], self.evidence)
        self.assertEqual(statements[0].label, LABEL_INFERENCE)

    def test_analysis_field_converted_with_page_fallback(self) -> None:
        field = AnalysisField(
            summary="s",
            pages=[4],
            evidence=[AnalysisEvidence(quote="some quote here that is long enough", page=None)],
            verified=True,
        )
        citations = citations_from_analysis_field(field, paper_id="P-1", title="T")
        self.assertEqual(citations[0].page, 4)

    def test_check_refs_filters_unknown(self) -> None:
        self.assertEqual(check_refs(["F1", "F9"], ["F1", "F2"]), ["F1"])


# --------------------------------------------------------------------------- #
# 问答
# --------------------------------------------------------------------------- #


class TestQA(unittest.TestCase):
    def _service(self, client: Any, evidence: list[Evidence] | None = None, error: str = "") -> QAService:
        return QAService(
            retriever=_StubRetriever(evidence if evidence is not None else [make_evidence()], error),
            client=client,
        )

    def test_no_evidence_answers_not_found(self) -> None:
        client = _StubClient()
        service = self._service(client, evidence=[])
        answer = service.ask("这篇论文用了什么架构？")
        self.assertFalse(answer.answerable)
        self.assertIn(INSUFFICIENT, answer.reason)
        # 允许"把中文问题翻译成检索短语"的调用，但绝不允许生成答案的调用
        self.assertEqual(client.answer_prompts, [], "没有证据时不应该让模型作答")

    def test_retrieval_error_is_reported(self) -> None:
        service = self._service(_StubClient(), evidence=[], error="向量库不可用")
        answer = service.ask("问题")
        self.assertFalse(answer.answerable)
        self.assertIn("检索失败", answer.reason)

    def test_valid_fact_answer(self) -> None:
        payload = {
            "claims": [
                {
                    "label": "fact",
                    "text": "模型只使用注意力机制建立全局依赖",
                    "evidence_ids": ["E1"],
                    "quotes": [
                        {
                            "evidence_id": "E1",
                            "quote": "relying entirely on an attention mechanism to draw global dependencies",
                        }
                    ],
                }
            ]
        }
        answer = self._service(_StubClient(payload)).ask("论文的核心机制是什么？")
        self.assertTrue(answer.answerable)
        self.assertEqual(len(answer.facts), 1)
        citation = answer.facts[0].citations[0]
        self.assertEqual(citation.page, 2)
        self.assertEqual(citation.title, "Attention Is All You Need")

    def test_only_inference_is_not_answerable(self) -> None:
        payload = {"claims": [{"label": "inference", "text": "这可能是为了并行化"}]}
        answer = self._service(_StubClient(payload)).ask("为什么要这样设计？")
        self.assertFalse(answer.answerable)
        self.assertIn("推断", answer.reason)
        self.assertEqual(len(answer.inferences), 1)

    def test_fabricated_fact_dropped_and_reported(self) -> None:
        payload = {
            "claims": [
                {
                    "label": "fact",
                    "text": "编造的内容",
                    "evidence_ids": ["E1"],
                    "quotes": [{"evidence_id": "E1", "quote": "This sentence never appears in the paper at all"}],
                }
            ]
        }
        answer = self._service(_StubClient(payload)).ask("问题")
        self.assertFalse(answer.answerable)
        self.assertEqual(answer.statements, [])
        self.assertEqual(len(answer.rejected), 1)

    def test_invalid_json_returns_refusal(self) -> None:
        answer = self._service(_StubClient("这不是 JSON")).ask("问题")
        self.assertFalse(answer.answerable)
        self.assertIn("格式异常", answer.reason)

    def test_client_failure_returns_refusal(self) -> None:
        answer = self._service(_StubClient(ConnectionError("模型服务不可用"))).ask("问题")
        self.assertFalse(answer.answerable)
        self.assertIn("模型调用失败", answer.reason)
        self.assertTrue(answer.error)

    def test_paper_scope_is_passed_to_retriever(self) -> None:
        service = self._service(_StubClient({"claims": []}))
        service.ask("问题", paper_ids=["P-1", "P-2"])
        self.assertEqual(service.retriever.calls[0]["paper_ids"], ["P-1", "P-2"])

    def test_cjk_question_triggers_secondary_retrieval(self) -> None:
        """中文问句要补一次英文检索：嵌入模型对中文问句匹配很弱。"""
        retriever = _StubRetriever([make_evidence()])
        service = QAService(retriever=retriever, client=_StubClient({"claims": []}))
        service.ask("用了什么机制？")
        self.assertEqual(len(retriever.calls), 2)
        self.assertEqual(retriever.calls[0]["query"], "用了什么机制？")
        self.assertNotIn("机制", retriever.calls[1]["query"])

    def test_english_question_retrieves_once(self) -> None:
        retriever = _StubRetriever([make_evidence()])
        service = QAService(retriever=retriever, client=_StubClient({"claims": []}))
        service.ask("what mechanism is used?")
        self.assertEqual(len(retriever.calls), 1)

    def test_translation_failure_falls_back_to_single_retrieval(self) -> None:
        retriever = _StubRetriever([make_evidence()])
        service = QAService(retriever=retriever, client=_StubClient({"claims": []}, translation=""))
        answer = service.ask("用了什么机制？")
        self.assertEqual(len(retriever.calls), 1)
        self.assertEqual(answer.paper_ids, [])

    def test_prompt_contains_reused_rag_rules(self) -> None:
        client = _StubClient({"claims": []})
        self._service(client).ask("问题")
        prompt = client.answer_prompts[0]
        self.assertIn("只能根据提供的 Evidence 回答", prompt)
        self.assertIn('label="inference"', prompt)


# --------------------------------------------------------------------------- #
# 深度阅读
# --------------------------------------------------------------------------- #


class TestDeepReading(unittest.TestCase):
    def _reader(self, analysis: Any, parsed: Any, client: Any = None) -> DeepReader:
        store = SimpleNamespace(
            load_analysis=lambda paper_id: analysis,
            load_parsed=lambda paper_id: parsed,
        )
        registry = SimpleNamespace(
            get_paper=lambda paper_id: {"paper_id": paper_id, "title": "Attention Is All You Need"}
        )
        return DeepReader(
            retriever=SimpleNamespace(registry=registry),
            analysis_store=store,
            registry=registry,
            client=client,
        )

    def _analysis(self) -> PaperAnalysis:
        return make_analysis(
            research_problem=field_with_evidence("序列建模依赖循环网络，难以并行"),
            methodology=field_with_evidence(
                "提出完全基于注意力的 Transformer",
                quote="We propose a new simple network architecture, the Transformer, based solely on attention mechanisms",
            ),
            limitations=AnalysisField(summary="", items=[], pages=[], evidence=[], verified=None),
        )

    def test_facts_come_from_analysis_without_model(self) -> None:
        reader = self._reader(self._analysis(), SimpleNamespace(sections=[], needs_ocr=False))
        result = reader.read("P-1", use_llm=False)
        self.assertEqual(result.title, "Attention Is All You Need")
        self.assertGreaterEqual(result.fact_count, 2)
        self.assertEqual(result.inference_count, 0)
        fact = result.all_statements()[0]
        self.assertTrue(fact.citations)
        self.assertRegex(fact.fact_id, r"^F\d+$")

    def test_field_without_evidence_is_downgraded(self) -> None:
        analysis = make_analysis(
            research_problem=AnalysisField(summary="无证据的结论", items=[], pages=[], evidence=[])
        )
        reader = self._reader(analysis, SimpleNamespace(sections=[], needs_ocr=False))
        result = reader.read("P-1", use_llm=False)
        statement = result.all_statements()[0]
        self.assertEqual(statement.label, LABEL_INFERENCE)
        self.assertIn("未提供可核验证据", statement.note)

    def test_section_reading_validates_quotes(self) -> None:
        payload = {
            "claims": [
                {
                    "label": "fact",
                    "text": "编码器由 6 层堆叠构成",
                    "evidence_ids": ["E1"],
                    "quotes": [{"evidence_id": "E1", "quote": "stack of N = 6 identical layers"}],
                },
                {
                    "label": "fact",
                    "text": "编造的句子",
                    "evidence_ids": ["E1"],
                    "quotes": [{"evidence_id": "E1", "quote": "This text does not exist anywhere in this section"}],
                },
                {"label": "inference", "text": "这种堆叠是为了加深表示"},
            ]
        }
        reader = self._reader(
            self._analysis(),
            SimpleNamespace(sections=make_sections(), needs_ocr=False),
            # 顺序：先公式解释，再章节解读（与 read() 的执行顺序一致）
            client=_StubClient({"explanations": []}, payload),
        )
        result = reader.read("P-1", max_sections=1, use_llm=True)
        chapter = [section for section in result.sections if section.kind == "chapter"]
        self.assertEqual(len(chapter), 1)
        statements = chapter[0].statements
        self.assertEqual(len(statements), 2)
        self.assertEqual(sum(1 for item in statements if item.is_fact), 1)
        self.assertEqual(chapter[0].error, "")

    def test_missing_parsed_is_reported_not_crashing(self) -> None:
        reader = self._reader(self._analysis(), None)
        result = reader.read("P-1", use_llm=False)
        joined = " ".join(result.warnings)
        self.assertIn("未找到解析产物", joined)
        self.assertGreaterEqual(result.fact_count, 2)

    def test_unknown_paper(self) -> None:
        registry = SimpleNamespace(get_paper=lambda paper_id: None)
        reader = DeepReader(
            retriever=SimpleNamespace(registry=registry),
            analysis_store=SimpleNamespace(load_analysis=lambda pid: None, load_parsed=lambda pid: None),
            registry=registry,
            client=None,
        )
        result = reader.read("P-nope")
        self.assertEqual(result.title, "")
        self.assertTrue(result.warnings)

    def test_formula_explanation_refs_fact(self) -> None:
        payload = {
            "explanations": [
                {
                    "index": 1,
                    "text": "按注意力权重对 value 加权求和",
                    "symbols": [{"symbol": "dk", "meaning": "键向量维度"}],
                }
            ]
        }
        reader = self._reader(
            self._analysis(),
            SimpleNamespace(sections=make_sections(), needs_ocr=False),
            client=_StubClient(payload, {"claims": []}),
        )
        result = reader.read("P-1", max_sections=1, use_llm=True)
        formula_sections = [section for section in result.sections if "公式" in section.heading]
        self.assertTrue(formula_sections)
        facts = [item for section in formula_sections for item in section.statements if item.is_fact]
        self.assertTrue(facts)
        explanation = [
            item
            for section in formula_sections
            for item in section.statements
            if item.label == LABEL_INFERENCE
        ]
        self.assertTrue(explanation)
        self.assertEqual(explanation[0].refs, [facts[0].fact_id])


class TestPlaceholderGuard(unittest.TestCase):
    """模型会照抄提示词里的占位说明（实测 qwen3:4b）。"""

    def test_placeholder_explanation_is_dropped(self) -> None:
        payload = {
            "explanations": [
                {"index": 1, "text": "这个式子在算什么（中文，一句话）", "symbols": []}
            ]
        }
        registry = SimpleNamespace(
            get_paper=lambda paper_id: {"paper_id": paper_id, "title": "T"}
        )
        reader = DeepReader(
            retriever=SimpleNamespace(registry=registry),
            analysis_store=SimpleNamespace(
                load_analysis=lambda pid: None,
                load_parsed=lambda pid: SimpleNamespace(sections=make_sections(), needs_ocr=False),
            ),
            registry=registry,
            client=_StubClient(payload),
        )
        result = reader.read("P-1", max_sections=1, use_llm=True)
        headings = [section.heading for section in result.sections]
        self.assertFalse(
            any("公式含义" in heading for heading in headings),
            "照抄占位符的解释不应生成解读单元",
        )
        self.assertTrue(any("占位说明" in warning for warning in result.warnings))
        # 公式的"原文定位"是本地事实，仍然保留（它确实出现在该页）
        self.assertTrue(any("核心公式" in heading for heading in headings))


class TestSectionSelection(unittest.TestCase):
    def test_skips_references_and_short_sections(self) -> None:
        chosen = select_sections(make_sections(), 3)
        headings = [section.heading for section in chosen]
        self.assertIn("3 Model Architecture", headings)
        self.assertNotIn("References", headings)

    def test_keeps_document_order(self) -> None:
        chosen = select_sections(make_sections(), 2)
        self.assertEqual([section.heading for section in chosen], ["1 Introduction", "3 Model Architecture"])

    def test_formula_rejects_continuations_and_parameter_assignments(self) -> None:
        """实测踩过：换行续行与 "dff = 2048." 会被当成公式，进而以"事实"身份进报告。"""
        from app.assist.deep_reading import _looks_like_formula

        self.assertFalse(_looks_like_formula("where headi = Attention(QW Q"))
        self.assertFalse(_looks_like_formula("dff = 2048."))
        self.assertFalse(_looks_like_formula("layers, produce outputs of dimension dmodel = 512."))
        self.assertTrue(_looks_like_formula("FFN(x) = max(0, xW1 + b1)W2 + b2"))

    def test_formula_extraction_skips_prose(self) -> None:
        sections = [
            SimpleNamespace(
                page_start=2,
                text=(
                    "Attention(Q, K, V ) = softmax(QK T / √ dk )V\n"
                    "The results show that the model is better than the baseline = previous work.\n"
                ),
            )
        ]
        formulas = extract_formulas(sections)
        self.assertEqual(len(formulas), 1)
        self.assertIn("Attention(", formulas[0][0])
        self.assertEqual(formulas[0][1], 2)


# --------------------------------------------------------------------------- #
# 多论文比较
# --------------------------------------------------------------------------- #


class TestComparison(unittest.TestCase):
    def _comparer(self, analyses: dict[str, Any], client: Any = None) -> Comparer:
        store = SimpleNamespace(load_analysis=lambda paper_id: analyses.get(paper_id))
        registry = SimpleNamespace(
            get_paper=lambda paper_id: (
                {"paper_id": paper_id, "title": f"Title {paper_id}"}
                if paper_id in analyses
                else None
            )
        )
        return Comparer(analysis_store=store, registry=registry, client=client)

    def _pair(self) -> dict[str, Any]:
        return {
            "P-1": make_analysis(
                paper_id="P-1",
                research_problem=field_with_evidence("多模态对齐不足"),
                methodology=field_with_evidence(
                    "用对比学习对齐",
                    quote="we align modalities with a contrastive objective",
                ),
                dataset=field_with_evidence("MSCOCO", quote="trained on MSCOCO dataset"),
            ),
            "P-2": make_analysis(
                paper_id="P-2",
                research_problem=field_with_evidence("融合粒度太粗"),
                methodology=field_with_evidence(
                    "用统一模型做细粒度融合",
                    quote="a unified model performs fine-grained fusion",
                ),
            ),
        }

    def test_collect_builds_matrix_with_absent_cells(self) -> None:
        comparison = self._comparer(self._pair()).collect(["P-1", "P-2"])
        self.assertEqual(comparison.paper_ids, ["P-1", "P-2"])
        self.assertEqual(comparison.cell("dataset", "P-1").state, "present")
        self.assertEqual(comparison.cell("dataset", "P-2").state, "absent")
        self.assertEqual(comparison.present_count("methodology"), 2)
        self.assertEqual(comparison.cell("methodology", "P-1").citations[0].quote[:12], "we align mod")

    def test_missing_analysis_recorded(self) -> None:
        comparer = self._comparer({"P-1": make_analysis(research_problem=field_with_evidence("x"))})
        comparison = comparer.collect(["P-1", "P-9"])
        self.assertIn("P-9", comparison.missing)
        self.assertTrue(comparison.warnings)

    def test_differences_require_valid_refs(self) -> None:
        payload = {
            "items": [
                {
                    "text": "P-1 用对比学习对齐，P-2 用统一模型融合",
                    "refs": ["P-1:methodology", "P-2:methodology"],
                },
                {"text": "引用了不存在的格子", "refs": ["P-1:flying"]},
            ]
        }
        comparer = self._comparer(self._pair(), client=_StubClient(payload))
        comparison = comparer.analyze(comparer.collect(["P-1", "P-2"]))
        self.assertEqual(len(comparison.differences), 1)
        self.assertEqual(comparison.differences[0].label, LABEL_INFERENCE)
        self.assertEqual(comparison.differences[0].citations, [])
        self.assertEqual(len(comparison.rejected), 1)

    def test_no_analysis_skips_llm(self) -> None:
        client = _StubClient()
        comparer = self._comparer({}, client=client)
        comparison = comparer.analyze(comparer.collect(["P-1", "P-2"]))
        self.assertEqual(client.prompts, [])
        self.assertTrue(comparison.warnings)

    def test_table_text_contains_refs(self) -> None:
        comparison = self._comparer(self._pair()).collect(["P-1", "P-2"])
        text = comparison_table_text(comparison)
        self.assertIn("[P-1:methodology]", text)
        self.assertIn("（无）", text)


# --------------------------------------------------------------------------- #
# 科研辅助
# --------------------------------------------------------------------------- #


class _FakeLibrary:
    def __init__(self, rows: list[dict[str, Any]], analyses: dict[str, Any], db_path: Path) -> None:
        self.rows = rows
        self.analysis_store = SimpleNamespace(load_analysis=lambda pid: analyses.get(pid))
        self.registry = SimpleNamespace(db_path=db_path, get_paper=lambda pid: None)

    def tables(self) -> set[str]:
        # 必须含 paper_analysis：related_work 会先查表是否存在，不存在就跳过分析
        return {"papers", "paper_classification", "paper_tags", "paper_analysis"}

    def search(self, query: Any) -> dict[str, Any]:
        return {"total": len(self.rows), "items": self.rows}


class TestResearch(unittest.TestCase):
    def _assistant(self, gap_payload: Any = None, rows=None, analyses=None, db: Path | None = None):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        db_path = db or (root / "lib.sqlite")
        library = _FakeLibrary(
            rows
            if rows is not None
            else [
                {
                    "paper_id": "P-1",
                    "title": "Attention Is All You Need",
                    "year": 2017,
                    "class_path": ["Natural Language Processing", "Language Modeling"],
                    "category": "NLP",
                }
            ],
            analyses or {"P-1": make_analysis(research_problem=field_with_evidence("序列建模依赖循环网络"))},
            db_path,
        )
        client = _StubClient(gap_payload) if gap_payload is not None else None
        return ResearchAssistant(library=library, client=client)

    def test_related_work_groups_and_cites(self) -> None:
        data = self._assistant().related_work()
        self.assertEqual(data["total"], 1)
        self.assertIn("Natural Language Processing / Language Modeling", data["groups"])
        statement = data["statements"][0]
        self.assertEqual(statement.label, LABEL_FACT)
        self.assertTrue(statement.citations)

    def test_gaps_are_suggestions_with_risk(self) -> None:
        from app.assist.comparison import Comparison

        comparison = Comparison(
            paper_ids=["P-1", "P-2"],
            titles={"P-1": "A", "P-2": "B"},
            cells={
                "limitations": {
                    "P-1": Cell("P-1", "limitations", summary="只在英文上验证"),
                    "P-2": Cell("P-2", "limitations", summary="计算开销大"),
                }
            },
        )
        for cell in comparison.cells["limitations"].values():
            cell.state = "present"

        payload = {
            "items": [
                {
                    "text": "跨语言验证可能是空白",
                    "refs": ["P-1:limitations"],
                    "why": "P-1 只在英文上验证",
                    "risk": "可能已有其他论文做过",
                },
                {"text": "引用不存在的格子", "refs": ["P-9:limitations"], "why": "x", "risk": "y"},
            ]
        }
        statements = self._assistant(gap_payload=payload).gaps(comparison)
        self.assertEqual(len(statements), 2)
        self.assertEqual(statements[0].label, LABEL_SUGGESTION)
        self.assertEqual(statements[0].refs, ["P-1:limitations"])
        self.assertIn("风险", statements[0].note)
        self.assertEqual(statements[1].refs, [])
        self.assertIn("已丢弃", statements[1].note)

    def test_direction_map_requires_db(self) -> None:
        """库里没有分类表时返回空结构，而不是抛异常。"""
        assistant = self._assistant(rows=[])
        data = assistant.direction_map()
        self.assertEqual(data["l1"], [])
        self.assertEqual(data["methods"], [])


# --------------------------------------------------------------------------- #
# 渲染
# --------------------------------------------------------------------------- #


class TestRender(unittest.TestCase):
    def test_legend_and_marks(self) -> None:
        from app.assist.qa import Answer

        citation = make_evidence()
        statement = Statement(
            label=LABEL_FACT,
            text="结论",
            citations=[
                __import__("app.assist.schemas", fromlist=["Citation"]).Citation(
                    evidence_id="E1",
                    paper_id="P-1",
                    title="Attention Is All You Need",
                    page=2,
                    quote="relying entirely on an attention mechanism",
                    verified=True,
                    exact=False,
                )
            ],
            fact_id="F1",
        )
        answer = Answer(question="q", answerable=True, statements=[statement])
        text = render_answer(answer)
        self.assertIn("[事实] F1", text)
        self.assertIn("第 2 页", text)
        self.assertIn("归一化匹配", text)
        self.assertIn(LEGEND.strip("> "), text)

    def test_unanswerable_mentions_not_found(self) -> None:
        from app.assist.qa import Answer

        answer = Answer(question="q", answerable=False, reason=INSUFFICIENT)
        self.assertIn(INSUFFICIENT, render_answer(answer))

    def test_reading_and_gaps_render(self) -> None:
        from app.assist.schemas import ReadingResult, SectionReading

        result = ReadingResult(paper_id="P-1", title="T")
        result.sections.append(
            SectionReading(
                heading="研究问题",
                kind="problem",
                statements=[Statement(label=LABEL_INFERENCE, text="未验证的概括")],
            )
        )
        result.stats = {"facts": 0, "inferences": 1, "citations": 0, "sections": 1}
        text = render_reading(result)
        self.assertIn("# 深度阅读：T", text)
        self.assertIn("[推断]", text)

        gaps = render_gaps(
            [Statement(label=LABEL_SUGGESTION, text="值得验证的方向", refs=["P-1:limitations"])]
        )
        self.assertIn("[建议]", gaps)
        self.assertIn("不是文献结论", gaps)

    def test_comparison_render_marks_missing(self) -> None:
        comparison = SimpleNamespace(
            paper_ids=["P-1", "P-2"],
            titles={"P-1": "A", "P-2": "B"},
            missing=["P-2"],
            differences=[],
            rejected=[],
            warnings=[],
            dimensions=[("research_problem", "研究问题")],
            cells={"research_problem": {"P-1": Cell("P-1", "research_problem", summary="问题A")}},
        )
        comparison.cells["research_problem"]["P-1"].state = "present"
        comparison.cell = lambda name, pid: comparison.cells.get(name, {}).get(
            pid, Cell(pid, name)
        )
        text = render_comparison(comparison)
        self.assertIn("（无）", text)
        self.assertIn("缺少结构化分析", text)

    def test_direction_render_is_plain_facts(self) -> None:
        text = render_direction(
            {
                "total_papers": 3,
                "classified": 2,
                "needs_review": 1,
                "l1": [{"value": "Machine Learning", "count": 2, "papers": ["P-1"]}],
                "l2": [],
                "methods": [{"value": "Transformer", "count": 2, "papers": []}],
                "applications": [],
            }
        )
        self.assertIn("Machine Learning：2 篇", text)
        self.assertIn("可随时复算", text)


class TestMergeEvidence(unittest.TestCase):
    """跨查询证据合并必须按相关度重排。

    阶段 8 实测：中文问句先检索（分数约 0.18），英文翻译再检索（分数约 0.52）。
    旧实现按"第一组优先"截断到 k，翻译检索的高分证据全部被丢掉，
    Adam 段落（p7，翻译检索第 1）因此消失，问答被误判为"无依据"。
    """

    def test_high_score_from_second_group_wins(self) -> None:
        low = make_evidence(evidence_id="A", page=1)
        low.score = 0.18
        high = make_evidence(evidence_id="B", page=7, content="We use Adam optimizer for training.")
        high.score = 0.52

        merged = merge_evidence([[low], [high]], k=1)

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].page, 7)
        self.assertEqual(merged[0].evidence_id, "E1")

    def test_duplicates_are_removed_before_truncation(self) -> None:
        first = make_evidence(evidence_id="A", page=2)
        duplicate = make_evidence(evidence_id="B", page=2)
        duplicate.content = first.content
        duplicate.score = 0.9
        merged = merge_evidence([[first], [duplicate]], k=2)
        self.assertEqual(len(merged), 1)


class TestNumberGuard(unittest.TestCase):
    """引文存在 ≠ 引文支持结论：数值必须在引文里找得到。"""

    def setUp(self) -> None:
        self.evidence = [
            make_evidence(
                content=(
                    "Our model achieves 28.4 BLEU on the WMT 2014 English-to-German "
                    "translation task, improving over the existing best results."
                )
            )
        ]

    def test_fabricated_number_is_downgraded_to_inference(self) -> None:
        """编造数值**绝不能成为事实**。

        契约变更（BUG-17 ③）：数值校验是启发式的（章节号、标识符内数字、跨语言表述
        都可能误杀），整条拒答会让合法事实消失在"证据不足"里。因此改为**降级为推断**：
        结论仍可见但 ``is_fact`` 为 False，``answerable`` 只看 facts，
        所以编造数值不会变成可信结论。
        """
        claim = {
            "label": "fact",
            "text": "模型在英德翻译上取得 38.4 BLEU",
            "evidence_ids": ["E1"],
            "quotes": [
                {
                    "evidence_id": "E1",
                    "quote": "Our model achieves 28.4 BLEU on the WMT 2014 English-to-German",
                }
            ],
        }
        statements, rejected = validate_claims([claim], self.evidence)
        self.assertEqual(len(statements), 1, rejected)
        statement = statements[0]
        self.assertEqual(statement.label, "inference")
        self.assertFalse(statement.is_fact, "编造数值不得成为事实")
        self.assertIn("数值", statement.note)
        self.assertIn("38.4", statement.note)
        self.assertEqual(rejected, [])

    def test_embedded_identifier_number_does_not_support_claim(self) -> None:
        """标识符内的数字（ResNet-50）不能支持独立数值结论（"50 层"）。"""
        evidence = [make_evidence(content="We use ResNet-50 as the backbone.")]
        claim = {
            "label": "fact",
            "text": "模型使用 50 层网络",
            "evidence_ids": ["E1"],
            "quotes": [{"evidence_id": "E1", "quote": "We use ResNet-50 as the backbone."}],
        }
        statements, _ = validate_claims(claim and [claim], evidence)
        self.assertEqual(len(statements), 1)
        self.assertFalse(statements[0].is_fact, "ResNet-50 的 50 不能支持「50 层」")

    def test_embedded_number_is_symmetric(self) -> None:
        """两侧对称：claim 自己写 ResNet-50 时不会被误杀。"""
        evidence = [
            make_evidence(content="ResNet-50 achieves 76.2% accuracy on ImageNet.")
        ]
        claim = {
            "label": "fact",
            "text": "ResNet-50 达到 76.2% 准确率",
            "evidence_ids": ["E1"],
            "quotes": [
                {
                    "evidence_id": "E1",
                    "quote": "ResNet-50 achieves 76.2% accuracy on ImageNet.",
                }
            ],
        }
        statements, _ = validate_claims([claim], evidence)
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].is_fact, statements[0].note)

    def test_cross_language_number_still_passes(self) -> None:
        """跨语言数值比对仍放行：中文「8 个注意力头」vs 英文「h = 8」。"""
        evidence = [make_evidence(content="we set h = 8 in all layers")]
        claim = {
            "label": "fact",
            "text": "模型使用 8 个注意力头",
            "evidence_ids": ["E1"],
            "quotes": [{"evidence_id": "E1", "quote": "we set h = 8 in all layers"}],
        }
        statements, _ = validate_claims([claim], evidence)
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].is_fact, statements[0].note)

    def test_supported_number_passes(self) -> None:
        claim = {
            "label": "fact",
            "text": "模型在英德翻译上取得 28.4 BLEU",
            "evidence_ids": ["E1"],
            "quotes": [
                {
                    "evidence_id": "E1",
                    "quote": "Our model achieves 28.4 BLEU on the WMT 2014 English-to-German",
                }
            ],
        }
        statements, rejected = validate_claims([claim], self.evidence)
        self.assertEqual(len(statements), 1, rejected)

    def test_claim_without_numbers_is_not_blocked(self) -> None:
        claim = {
            "label": "fact",
            "text": "模型完全依赖注意力机制",
            "evidence_ids": ["E1"],
            "quotes": [
                {
                    "evidence_id": "E1",
                    "quote": "improving over the existing best results",
                }
            ],
        }
        statements, rejected = validate_claims([claim], self.evidence)
        self.assertEqual(len(statements), 1, rejected)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
