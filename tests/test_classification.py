"""分类与标签模块单元测试（**不联网**）。

运行：
    python -m unittest tests.test_classification -v

覆盖：
    体系加载与解析 / 标签归一化与受控词表对齐 / 分类结果对齐体系 /
    待确认标记 / 标签去重 / 持久化与人工修改留痕 / 批量与查询。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.analysis.schemas import AnalysisField, PaperAnalysis
from app.classification import category_schema
from app.classification.category_schema import (
    Taxonomy,
    TaxonomyError,
    load_taxonomy,
)
from app.classification.classifier import (
    ClassificationError,
    ClassificationInput,
    PaperClassifier,
    RawClassification,
    build_classification_input,
)
from app.classification.classification_service import ClassificationService
from app.classification.store import (
    STATUS_AUTO,
    STATUS_EDITED,
    STATUS_REVIEWED,
    ClassificationStore,
)
from app.classification.tag_generator import (
    SOURCE_CONTROLLED,
    SOURCE_FREE,
    SOURCE_USER,
    TAG_APPLICATION,
    TAG_KEYWORD,
    TAG_METHOD,
    Tag,
    TagGenerator,
    TagSet,
    normalize_tag,
    strip_generic_suffix,
    tag_key,
)
from app.llm.client import OllamaResponse

# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #

TAXONOMY_DATA = {
    "version": "test-1",
    "name": "测试体系",
    "categories": [
        {
            "id": "machine-learning",
            "name": "Machine Learning",
            "aliases": ["ML", "机器学习"],
            "children": [
                {"id": "supervised-learning", "name": "Supervised Learning"},
                {
                    "id": "deep-learning",
                    "name": "Deep Learning",
                    "children": [
                        {"id": "cnn", "name": "CNN"},
                        {"id": "transformer", "name": "Transformer"},
                    ],
                },
            ],
        },
        {
            "id": "information-retrieval",
            "name": "Information Retrieval",
            "aliases": ["IR"],
            "children": [{"id": "rag", "name": "RAG"}],
        },
        {"id": "optimization", "name": "Optimization", "aliases": ["优化"]},
    ],
    "method_tags": ["Transformer", "Attention", "CNN", "RAG"],
    "application_domains": ["Natural Language Processing", "Computer Vision"],
}


def make_taxonomy(tmp: Path) -> Taxonomy:
    path = tmp / "taxonomy.json"
    path.write_text(json.dumps(TAXONOMY_DATA, ensure_ascii=False), encoding="utf-8")
    return load_taxonomy(path)


class FakeClient:
    """假 Ollama 客户端：按顺序返回预置响应。"""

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


def classification_payload(**overrides) -> dict:
    payload = {
        "category_path": ["Machine Learning", "Deep Learning", "Transformer"],
        "additional_categories": [],
        "keywords": ["self-attention", "machine translation"],
        "methods": ["Transformer", "Multi-head Attention"],
        "applications": ["Natural Language Processing"],
        "confidence": 0.9,
        "reasoning": "论文提出基于注意力的架构并用于机器翻译。",
    }
    payload.update(overrides)
    return payload


def make_inputs() -> ClassificationInput:
    return ClassificationInput(
        paper_id="P-1",
        title="Attention Is All You Need",
        abstract="We propose the Transformer.",
        research_problem="序列转换的效率问题",
        methodology="基于自注意力的编码器解码器",
        experimental="WMT 2014 上 28.4 BLEU",
        research_field="自然语言处理",
        keywords=["Transformer"],
    )


class StubRegistry:
    def __init__(self, papers: list[dict]) -> None:
        self._papers = {paper["paper_id"]: paper for paper in papers}

    def get_paper(self, paper_id: str):
        return self._papers.get(paper_id)

    def list_papers(self):
        return list(self._papers.values())


class StubAnalysisStore:
    def __init__(self, analyses=None, parsed=None) -> None:
        self._analyses = analyses or {}
        self._parsed = parsed or {}

    def load_analysis(self, paper_id: str):
        return self._analyses.get(paper_id)

    def load_parsed(self, paper_id: str):
        return self._parsed.get(paper_id)


def make_analysis(paper_id: str = "P-1", title: str = "Attention Is All You Need") -> PaperAnalysis:
    analysis = PaperAnalysis(paper_id=paper_id, title=title)
    analysis.research_problem = AnalysisField(summary="序列转换的效率问题")
    analysis.methodology = AnalysisField(summary="基于自注意力的编码器解码器")
    analysis.model_architecture = AnalysisField(summary="6 层编码器与解码器堆叠")
    analysis.dataset = AnalysisField(items=["WMT 2014 English-German"])
    analysis.evaluation_metrics = AnalysisField(items=["BLEU"])
    analysis.experimental_results = AnalysisField(summary="28.4 BLEU")
    analysis.contributions = AnalysisField(items=["提出 Transformer"])
    analysis.research_field = AnalysisField(summary="自然语言处理")
    return analysis


# --------------------------------------------------------------------------- #
# 1. 分类体系
# --------------------------------------------------------------------------- #


class TestTaxonomy(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.taxonomy = make_taxonomy(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_structure_and_statistics(self) -> None:
        stats = self.taxonomy.statistics()
        self.assertEqual(stats["nodes"], 8)
        self.assertEqual(stats["roots"], 3)
        self.assertEqual(stats["level_3"], 2)  # cnn / transformer
        self.assertEqual(self.taxonomy.version, "test-1")

    def test_resolve_by_id_name_alias_and_case(self) -> None:
        self.assertEqual(self.taxonomy.resolve("machine-learning").id, "machine-learning")
        self.assertEqual(self.taxonomy.resolve("Machine Learning").id, "machine-learning")
        self.assertEqual(self.taxonomy.resolve("机器学习").id, "machine-learning")
        self.assertEqual(self.taxonomy.resolve("ml").id, "machine-learning")  # 别名大小写
        self.assertIsNone(self.taxonomy.resolve("Quantum Computing"))

    def test_resolve_path_valid(self) -> None:
        path, unresolved = self.taxonomy.resolve_path(
            ["Machine Learning", "Deep Learning", "Transformer"]
        )
        self.assertIsNotNone(path)
        self.assertEqual(unresolved, [])
        self.assertEqual(path.l1, "Machine Learning")
        self.assertEqual(path.l2, "Deep Learning")
        self.assertEqual(path.l3, "Transformer")
        self.assertEqual(path.ids, ("machine-learning", "deep-learning", "transformer"))

    def test_resolve_path_fills_ancestors_when_skipped(self) -> None:
        """模型只给叶子节点时，应自动补齐祖先。"""
        path, _ = self.taxonomy.resolve_path(["Transformer"])
        self.assertIsNotNone(path)
        self.assertEqual(path.l1, "Machine Learning")
        self.assertEqual(path.l3, "Transformer")

    def test_resolve_path_wrong_parent_keeps_prefix(self) -> None:
        """Deep Learning 不是 Optimization 的子节点：保留有效前缀，错误片段进 unresolved。"""
        path, unresolved = self.taxonomy.resolve_path(["Optimization", "Deep Learning"])
        self.assertIsNotNone(path)
        self.assertEqual([node.name for node in path.nodes], ["Optimization"])
        self.assertEqual(unresolved, ["Deep Learning"])

    def test_resolve_path_unknown_leaf(self) -> None:
        path, unresolved = self.taxonomy.resolve_path(["Machine Learning", "Reinforcement Learning"])
        self.assertIsNotNone(path)  # 一级有效
        self.assertEqual(len(path.nodes), 1)
        self.assertEqual(unresolved, ["Reinforcement Learning"])

    def test_outline_lists_categories(self) -> None:
        outline = self.taxonomy.to_prompt_outline()
        self.assertIn("Machine Learning", outline)
        self.assertIn("  - Deep Learning", outline)
        self.assertIn("    - Transformer", outline)
        self.assertNotIn("machine-learning", outline)  # 只给名称，不给 id

    def test_duplicate_id_raises(self) -> None:
        bad = {"categories": [{"id": "x", "name": "X"}, {"id": "x", "name": "Y"}]}
        path = Path(self.tmp.name) / "bad.json"
        path.write_text(json.dumps(bad), encoding="utf-8")
        with self.assertRaises(TaxonomyError):
            load_taxonomy(path)

    def test_missing_name_raises(self) -> None:
        bad = {"categories": [{"id": "x"}]}
        path = Path(self.tmp.name) / "bad2.json"
        path.write_text(json.dumps(bad), encoding="utf-8")
        with self.assertRaises(TaxonomyError):
            load_taxonomy(path)

    def test_empty_taxonomy_raises(self) -> None:
        path = Path(self.tmp.name) / "empty.json"
        path.write_text(json.dumps({"categories": []}), encoding="utf-8")
        with self.assertRaises(TaxonomyError):
            load_taxonomy(path)

    def test_project_taxonomy_is_valid(self) -> None:
        """仓库自带体系必须能被解析（防止用户编辑后写坏）。"""
        taxonomy = load_taxonomy()
        self.assertGreater(taxonomy.statistics()["nodes"], 10)
        path, unresolved = taxonomy.resolve_path(["Machine Learning", "Deep Learning", "Transformer"])
        self.assertIsNotNone(path)
        self.assertEqual(unresolved, [])


# --------------------------------------------------------------------------- #
# 2. 标签生成
# --------------------------------------------------------------------------- #


class TestTagGenerator(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.taxonomy = make_taxonomy(Path(self.tmp.name))
        self.generator = TagGenerator(self.taxonomy)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_normalize_and_key(self) -> None:
        self.assertEqual(normalize_tag("  Transformer  "), "Transformer")
        self.assertEqual(normalize_tag("“Attention”"), "Attention")
        self.assertEqual(tag_key("Multi-Head Attention"), "multi head attention")
        self.assertEqual(strip_generic_suffix("transformer architecture"), "transformer")
        self.assertEqual(strip_generic_suffix("transformer encoder"), "transformer encoder")

    def test_controlled_exact_and_suffix(self) -> None:
        tag_set = self.generator.build(methods=["Transformer", "Transformer Architecture", "CNN Model"])
        texts = [tag.text for tag in tag_set.methods]
        self.assertEqual(texts, ["Transformer", "CNN"])  # 归一后去重
        self.assertTrue(all(tag.source == SOURCE_CONTROLLED for tag in tag_set.methods))

    def test_controlled_prefix_match(self) -> None:
        tag_set = self.generator.build(methods=["Transformer Encoder", "Attention Mechanism"])
        self.assertEqual([tag.text for tag in tag_set.methods], ["Transformer", "Attention"])
        self.assertTrue(all(tag.source == SOURCE_CONTROLLED for tag in tag_set.methods))

    def test_does_not_over_normalize_specific_terms(self) -> None:
        """'Multi-head Self-Attention' 不能被压成 'Attention'（会丢失关键信息）。"""
        tag_set = self.generator.build(methods=["Multi-head Self-Attention"])
        self.assertEqual(tag_set.methods[0].text, "Multi-head Self-Attention")
        self.assertEqual(tag_set.methods[0].source, SOURCE_FREE)

    def test_free_tags_kept(self) -> None:
        tag_set = self.generator.build(methods=["Knowledge Distillation"], applications=["Healthcare"])
        self.assertEqual(tag_set.methods[0].source, SOURCE_FREE)
        self.assertEqual(tag_set.applications[0].source, SOURCE_FREE)

    def test_generic_words_filtered(self) -> None:
        tag_set = self.generator.build(keywords=["paper", "method", "attention", "method"])
        self.assertEqual([tag.text for tag in tag_set.keywords], ["attention"])

    def test_limits_applied(self) -> None:
        tag_set = self.generator.build(keywords=[f"keyword{i}" for i in range(30)])
        self.assertLessEqual(len(tag_set.keywords), 12)

    def test_extra_keywords_merged(self) -> None:
        tag_set = self.generator.build(keywords=["a-tag"], extra_keywords=["自然语言处理"])
        self.assertIn("自然语言处理", [tag.text for tag in tag_set.keywords])

    def test_merge_user_tags_add_remove(self) -> None:
        tag_set = TagSet(methods=[Tag("Transformer", TAG_METHOD, SOURCE_CONTROLLED)])
        self.generator.merge_user_tags(tag_set, TAG_METHOD, add=["LoRA"])
        self.assertEqual([tag.text for tag in tag_set.methods], ["Transformer", "LoRA"])
        self.assertEqual(tag_set.methods[1].source, SOURCE_USER)

        self.generator.merge_user_tags(tag_set, TAG_METHOD, remove=["transformer"])
        self.assertEqual([tag.text for tag in tag_set.methods], ["LoRA"])

    def test_replace_tags(self) -> None:
        replaced = self.generator.replace_tags(TAG_KEYWORD, ["X", "x", " Y "])
        self.assertEqual([tag.text for tag in replaced.keywords], ["X", "Y"])
        self.assertTrue(all(tag.source == SOURCE_USER for tag in replaced.keywords))


# --------------------------------------------------------------------------- #
# 3. 分类器
# --------------------------------------------------------------------------- #


class TestClassifier(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.taxonomy = make_taxonomy(Path(self.tmp.name))
        self.inputs = make_inputs()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _classifier(self, responses: list, **kwargs) -> PaperClassifier:
        return PaperClassifier(
            client=FakeClient(responses), taxonomy=self.taxonomy, **kwargs
        )

    def test_success(self) -> None:
        classifier = self._classifier([json.dumps(classification_payload(), ensure_ascii=False)])
        result = classifier.classify(self.inputs)

        self.assertEqual(result.path_names, ["Machine Learning", "Deep Learning", "Transformer"])
        self.assertEqual(result.l1, "Machine Learning")
        self.assertEqual(result.path_ids[0], "machine-learning")
        self.assertFalse(result.needs_review)
        self.assertAlmostEqual(result.confidence, 0.9)
        self.assertEqual(result.taxonomy_version, "test-1")
        self.assertEqual(len(classifier.client.calls), 1)

    def test_prompt_contains_taxonomy_and_paper_info(self) -> None:
        classifier = self._classifier([])
        prompt = classifier.build_prompt(self.inputs)
        self.assertIn("Machine Learning", prompt)
        self.assertIn("Attention Is All You Need", prompt)
        self.assertIn("序列转换的效率问题", prompt)
        self.assertNotIn("<<TAXONOMY>>", prompt)
        self.assertNotIn("<<PAPER_INFO>>", prompt)

    def test_unknown_category_marks_review(self) -> None:
        payload = classification_payload(category_path=["Quantum Computing"])
        result = self._classifier([json.dumps(payload)]).classify(self.inputs)

        self.assertTrue(result.needs_review)
        self.assertEqual(result.path_names, [])
        self.assertEqual(result.raw_path, ["Quantum Computing"])
        self.assertTrue(any("不在体系内" in reason for reason in result.review_reasons))

    def test_low_confidence_marks_review(self) -> None:
        payload = classification_payload(confidence=0.3)
        result = self._classifier([json.dumps(payload)]).classify(self.inputs)
        self.assertTrue(result.needs_review)
        self.assertTrue(any("置信度" in reason for reason in result.review_reasons))

    def test_wrong_hierarchy_marks_review(self) -> None:
        payload = classification_payload(category_path=["Optimization", "Transformer"])
        result = self._classifier([json.dumps(payload)]).classify(self.inputs)
        self.assertTrue(result.needs_review)
        self.assertTrue(any("层级" in reason or "不在体系内" in reason
                            for reason in result.review_reasons))

    def test_empty_path_marks_review(self) -> None:
        payload = classification_payload(category_path=[], confidence=0.0)
        result = self._classifier([json.dumps(payload)]).classify(self.inputs)
        self.assertTrue(result.needs_review)
        self.assertEqual(result.path_names, [])

    def test_string_path_is_coerced(self) -> None:
        payload = classification_payload(category_path="Machine Learning > Deep Learning > CNN")
        result = self._classifier([json.dumps(payload)]).classify(self.inputs)
        self.assertEqual(result.path_names, ["Machine Learning", "Deep Learning", "CNN"])

    def test_additional_categories_multi_label(self) -> None:
        payload = classification_payload(
            additional_categories=[["Information Retrieval", "RAG"]]
        )
        result = self._classifier([json.dumps(payload)]).classify(self.inputs)
        self.assertEqual(result.additional_paths, [["Information Retrieval", "RAG"]])

    def test_keywords_duplicating_category_are_dropped(self) -> None:
        payload = classification_payload(keywords=["Machine Learning", "机器翻译", "Transformer"])
        result = self._classifier([json.dumps(payload)]).classify(self.inputs)
        keyword_texts = [tag.text for tag in result.keywords]
        self.assertNotIn("Machine Learning", keyword_texts)
        # "Transformer" 同时出现在方法里，关键词中的重复项应被去掉
        self.assertNotIn("Transformer", keyword_texts)
        self.assertIn("机器翻译", keyword_texts)

    def test_retry_on_invalid_json(self) -> None:
        classifier = self._classifier(["不是 JSON", json.dumps(classification_payload())])
        result = classifier.classify(self.inputs, max_retries=1)
        self.assertFalse(result.needs_review)
        self.assertEqual(len(classifier.client.calls), 2)
        self.assertIn("不合法", classifier.client.calls[1])

    def test_retry_exhausted_raises(self) -> None:
        classifier = self._classifier(["坏", "还是坏"])
        with self.assertRaises(ClassificationError):
            classifier.classify(self.inputs, max_retries=1)

    def test_truncated_output_marks_review(self) -> None:
        response = OllamaResponse(
            text=json.dumps(classification_payload()), model="qwen3:4b", done_reason="length"
        )
        classifier = self._classifier([response])
        result = classifier.classify(self.inputs)
        self.assertTrue(result.needs_review)

    def test_raw_classification_coercion(self) -> None:
        raw = RawClassification.model_validate(
            {
                "category_path": "Machine Learning > Deep Learning",
                "keywords": "a, b;c",
                "confidence": "85%",
            }
        )
        self.assertEqual(raw.category_path, ["Machine Learning", "Deep Learning"])
        self.assertEqual(raw.keywords, ["a", "b", "c"])
        self.assertAlmostEqual(raw.confidence, 0.85)

    def test_build_inputs_from_analysis(self) -> None:
        analysis = make_analysis()
        inputs = build_classification_input(analysis, abstract="abstract text")
        self.assertEqual(inputs.paper_id, "P-1")
        self.assertEqual(inputs.abstract, "abstract text")
        self.assertIn("自注意力", inputs.methodology)
        self.assertIn("BLEU", inputs.experimental)
        self.assertTrue(any("WMT 2014" in item for item in inputs.datasets))
        self.assertEqual(inputs.research_field, "自然语言处理")


# --------------------------------------------------------------------------- #
# 4. 持久化
# --------------------------------------------------------------------------- #


class TestClassificationStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = ClassificationStore(Path(self.tmp.name) / "c.sqlite")
        self.taxonomy = make_taxonomy(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _classification(self):
        classifier = PaperClassifier(
            client=FakeClient([json.dumps(classification_payload())]),
            taxonomy=self.taxonomy,
        )
        return classifier.classify(make_inputs())

    def test_save_and_get(self) -> None:
        classification = self._classification()
        self.store.save(classification)

        record = self.store.get("P-1")
        self.assertIsNotNone(record)
        self.assertEqual(record["status"], STATUS_AUTO)
        self.assertEqual(record["path_names"], ["Machine Learning", "Deep Learning", "Transformer"])
        self.assertEqual(record["auto_path_names"], record["path_names"])
        self.assertFalse(record["needs_review"])
        self.assertEqual(len(record["tags"]), len(classification.methods)
                         + len(classification.keywords) + len(classification.applications))

    def test_tags_queryable(self) -> None:
        self.store.save(self._classification())
        self.assertIn("Transformer", self.store.tags_of("P-1", TAG_METHOD))
        hits = self.store.list_by_tag("Transformer")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["path_names"], ["Machine Learning", "Deep Learning", "Transformer"])

    def test_manual_edit_keeps_auto_snapshot(self) -> None:
        self.store.save(self._classification())
        ok = self.store.apply_manual(
            "P-1",
            path_ids=["information-retrieval", "rag"],
            path_names=["Information Retrieval", "RAG"],
            tags={TAG_KEYWORD: [Tag("new-tag", TAG_KEYWORD, SOURCE_USER)]},
            note="人工纠正",
        )
        self.assertTrue(ok)

        record = self.store.get("P-1")
        self.assertEqual(record["status"], STATUS_EDITED)
        self.assertFalse(record["needs_review"])
        self.assertEqual(record["path_names"], ["Information Retrieval", "RAG"])
        # 机器原始结果必须保留
        self.assertEqual(record["auto_path_names"], ["Machine Learning", "Deep Learning", "Transformer"])
        self.assertEqual(record["review_note"], "人工纠正")
        self.assertEqual(self.store.tags_of("P-1", TAG_KEYWORD), ["new-tag"])

    def test_mark_reviewed_only(self) -> None:
        classification = self._classification()
        classification.needs_review = True
        self.store.save(classification)

        self.store.apply_manual(
            "P-1", path_ids=[], path_names=[], mark_reviewed_only=True, note="看过了"
        )
        record = self.store.get("P-1")
        self.assertEqual(record["status"], STATUS_REVIEWED)
        self.assertFalse(record["needs_review"])
        # 分类未被清空
        self.assertEqual(record["path_names"], ["Machine Learning", "Deep Learning", "Transformer"])

    def test_stats(self) -> None:
        self.store.save(self._classification())
        stats = self.store.stats()
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["by_l1"]["Machine Learning"], 1)
        self.assertTrue(stats["top_tags"])

    def test_reclassify_resets_status(self) -> None:
        self.store.save(self._classification())
        self.store.apply_manual("P-1", path_ids=["optimization"], path_names=["Optimization"])
        self.assertEqual(self.store.get("P-1")["status"], STATUS_EDITED)

        self.store.save(self._classification())
        self.assertEqual(self.store.get("P-1")["status"], STATUS_AUTO)


# --------------------------------------------------------------------------- #
# 5. 编排
# --------------------------------------------------------------------------- #


class TestClassificationService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self.tmp.name)
        self.taxonomy = make_taxonomy(base)
        self.store = ClassificationStore(base / "c.sqlite")
        self.registry = StubRegistry([{"paper_id": "P-1", "title": "Attention Is All You Need"}])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _service(self, responses: list, analyses=None, parsed=None) -> tuple[ClassificationService, FakeClient]:
        client = FakeClient(responses)
        classifier = PaperClassifier(client=client, taxonomy=self.taxonomy)
        service = ClassificationService(
            taxonomy=self.taxonomy,
            classifier=classifier,
            store=self.store,
            analysis_store=StubAnalysisStore(
                analyses if analyses is not None else {"P-1": make_analysis()},
                parsed or {},
            ),
            registry=self.registry,
        )
        return service, client

    def test_classify_with_analysis(self) -> None:
        service, client = self._service([json.dumps(classification_payload())])
        outcome = service.classify("P-1")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.path_display.startswith("Machine Learning"))
        self.assertFalse(outcome.needs_review)
        self.assertEqual(len(client.calls), 1)
        self.assertIsNotNone(self.store.get("P-1"))

    def test_missing_analysis_is_skipped(self) -> None:
        service, client = self._service([], analyses={})
        outcome = service.classify("P-1")

        self.assertTrue(outcome.skipped)
        self.assertIn("缺少结构化分析", outcome.error_message)
        self.assertEqual(client.calls, [])

    def test_title_only_fallback_marks_review(self) -> None:
        service, _ = self._service([json.dumps(classification_payload())], analyses={})
        outcome = service.classify("P-1", allow_title_only=True)

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.needs_review)
        self.assertTrue(any("仅用标题" in reason for reason in outcome.review_reasons))

    def test_cached_result_does_not_call_model(self) -> None:
        service, client = self._service([json.dumps(classification_payload())])
        service.classify("P-1")
        second = service.classify("P-1")

        self.assertTrue(second.from_cache)
        self.assertEqual(len(client.calls), 1)

    def test_manual_result_not_overwritten_by_auto(self) -> None:
        """人工确认/修改过的记录，再次运行不应被自动结果冲掉。"""
        service, client = self._service([json.dumps(classification_payload())])
        service.classify("P-1")
        service.edit("P-1", l1="Optimization", note="人工")

        outcome = service.classify("P-1")
        self.assertTrue(outcome.from_cache)
        self.assertEqual(self.store.get("P-1")["path_names"], ["Optimization"])
        self.assertEqual(len(client.calls), 1)

    def test_force_reclassify(self) -> None:
        service, client = self._service([
            json.dumps(classification_payload()),
            json.dumps(classification_payload(confidence=0.4)),
        ])
        service.classify("P-1")
        outcome = service.classify("P-1", force=True)

        self.assertEqual(len(client.calls), 2)
        self.assertTrue(outcome.needs_review)  # 第二次置信度低

    def test_edit_changes_path_and_tags(self) -> None:
        service, _ = self._service([json.dumps(classification_payload())])
        service.classify("P-1")

        result = service.edit(
            "P-1",
            l1="Information Retrieval",
            l2="RAG",
            keywords=["retrieval-augmented"],
            add_methods=["BM25"],
            note="人工纠正",
        )
        self.assertTrue(result["success"], result["message"])

        record = self.store.get("P-1")
        self.assertEqual(record["path_names"], ["Information Retrieval", "RAG"])
        self.assertEqual(record["status"], STATUS_EDITED)
        self.assertIn("retrieval-augmented", self.store.tags_of("P-1", TAG_KEYWORD))
        self.assertIn("BM25", self.store.tags_of("P-1", TAG_METHOD))

    def test_edit_invalid_l1_rejected(self) -> None:
        service, _ = self._service([json.dumps(classification_payload())])
        service.classify("P-1")

        result = service.edit("P-1", l1="Quantum Computing")
        self.assertFalse(result["success"])
        self.assertIn("不在体系内", result["message"])
        self.assertEqual(self.store.get("P-1")["path_names"],
                         ["Machine Learning", "Deep Learning", "Transformer"])

    def test_edit_invalid_l2_rejected(self) -> None:
        service, _ = self._service([json.dumps(classification_payload())])
        service.classify("P-1")

        result = service.edit("P-1", l1="Optimization", l2="Deep Learning")
        self.assertFalse(result["success"])
        self.assertIn("不是", result["message"])

    def test_edit_without_changes_rejected(self) -> None:
        service, _ = self._service([json.dumps(classification_payload())])
        service.classify("P-1")
        result = service.edit("P-1")
        self.assertFalse(result["success"])
        self.assertIn("没有指定", result["message"])

    def test_mark_reviewed(self) -> None:
        service, _ = self._service([json.dumps(classification_payload(confidence=0.2))])
        service.classify("P-1")
        self.assertTrue(self.store.get("P-1")["needs_review"])

        service.edit("P-1", mark_reviewed=True, note="已核对")
        record = self.store.get("P-1")
        self.assertFalse(record["needs_review"])
        self.assertEqual(record["status"], STATUS_REVIEWED)

    def test_review_queue_sorted_by_confidence(self) -> None:
        registry = StubRegistry([
            {"paper_id": "P-1", "title": "A"},
            {"paper_id": "P-2", "title": "B"},
        ])
        client = FakeClient([
            json.dumps(classification_payload(confidence=0.5)),
            json.dumps(classification_payload(confidence=0.1)),
        ])
        service = ClassificationService(
            taxonomy=self.taxonomy,
            classifier=PaperClassifier(client=client, taxonomy=self.taxonomy),
            store=self.store,
            analysis_store=StubAnalysisStore({"P-1": make_analysis("P-1"), "P-2": make_analysis("P-2")}),
            registry=registry,
        )
        service.classify_pending()

        queue = service.review_queue()
        self.assertEqual([record["paper_id"] for record in queue], ["P-2", "P-1"])

    def test_classify_pending_skips_done(self) -> None:
        service, client = self._service([json.dumps(classification_payload())])
        first = service.classify_pending()
        second = service.classify_pending()

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(len(client.calls), 1)

    def test_status_summary(self) -> None:
        service, _ = self._service([json.dumps(classification_payload())])
        service.classify("P-1")
        summary = service.status()
        self.assertEqual(summary["classified"], 1)
        self.assertEqual(summary["taxonomy"]["version"], "test-1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
