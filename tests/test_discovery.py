"""Discovery 模块单元测试（**全部离线**，不发起任何网络请求）。

运行：
    python -m unittest discover -s tests -v
    python -m unittest tests.test_discovery -v

覆盖范围：
    归一化工具 / 四源字段映射 / 四级去重与元数据不丢失 / 条件筛选 /
    排序可解释性 / 候选持久化（且不触碰文献库）/ HTTP 重试与错误分类。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.discovery.arxiv_client import ArxivClient, build_search_query
from app.discovery.candidate_store import KIND, CandidateStore
from app.discovery.crossref import CrossrefClient, clean_jats_abstract
from app.discovery.deduplicator import Deduplicator, identifiers_conflict, titles_match
from app.discovery.http_client import ApiError, HttpClient
from app.discovery.openalex import OpenAlexClient, reconstruct_abstract
from app.discovery.schemas import (
    PAPER_TYPE_CONFERENCE,
    PAPER_TYPE_JOURNAL,
    PAPER_TYPE_PREPRINT,
    PaperMetadata,
    QueryValidationError,
    SearchQuery,
    SearchResult,
    arxiv_id_from_doi,
    canonical_paper_id,
    canonical_paper_type,
    make_run_id,
    normalize_arxiv_id,
    normalize_doi,
    normalize_title,
    title_similarity,
)
from app.discovery.search_service import SearchService
from app.discovery.semantic_scholar import SemanticScholarClient


# --------------------------------------------------------------------------- #
# 测试夹具
# --------------------------------------------------------------------------- #

ARXIV_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:arxiv="http://arxiv.org/schemas/atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <opensearch:totalResults>1</opensearch:totalResults>
  <entry>
    <id>http://arxiv.org/abs/2401.12345v2</id>
    <title>Multimodal   Alignment for
      Testing</title>
    <summary>We study multimodal alignment in this paper.</summary>
    <published>2024-01-05T10:00:00Z</published>
    <updated>2024-02-01T10:00:00Z</updated>
    <author><name>Jiasheng Huang</name></author>
    <author><name>Wei Zhou</name></author>
    <link rel="alternate" href="http://arxiv.org/abs/2401.12345v2"/>
    <link title="pdf" href="http://arxiv.org/pdf/2401.12345v2"/>
    <arxiv:doi>10.1000/XYZ</arxiv:doi>
    <arxiv:journal_ref>CVPR 2024</arxiv:journal_ref>
    <arxiv:primary_category term="cs.CL"/>
    <category term="cs.CL"/>
    <category term="cs.AI"/>
  </entry>
</feed>
"""

S2_ITEM = {
    "paperId": "abc123def",
    "title": "Unified Multimodal Alignment",
    "abstract": "We propose a unified alignment method.",
    "year": 2025,
    "publicationDate": "2025-03-01",
    "authors": [{"name": "Jiasheng Huang"}, {"name": "Wei Zhou"}],
    "externalIds": {"DOI": "10.1234/ABC", "ArXiv": "2501.00001v1"},
    "url": "https://www.semanticscholar.org/paper/abc123def",
    "openAccessPdf": {"url": "https://example.org/paper.pdf"},
    "citationCount": 12,
    "publicationTypes": ["Conference"],
    "venue": "CVPR",
    "fieldsOfStudy": ["Computer Science"],
    "isOpenAccess": True,
}

CROSSREF_ITEM = {
    "DOI": "10.1234/xyz",
    "title": ["A  Test   Paper on Alignment"],
    "author": [{"given": "Jiasheng", "family": "Huang"}],
    "abstract": "<jats:p>We study <jats:italic>things</jats:italic>.</jats:p>",
    "issued": {"date-parts": [[2023, 5, 1]]},
    "container-title": ["Electronics"],
    "type": "journal-article",
    "is-referenced-by-count": 7,
    "URL": "https://doi.org/10.1234/xyz",
    "license": [{"URL": "https://creativecommons.org/licenses/by/4.0/"}],
    "link": [{"content-type": "application/pdf", "URL": "https://example.org/a.pdf"}],
    "subject": ["Signal Processing"],
}

OPENALEX_WORK = {
    "id": "https://openalex.org/W123456",
    "doi": "https://doi.org/10.5555/abc",
    "title": "Multimodal Alignment at Scale",
    "display_name": "Multimodal Alignment at Scale",
    "publication_year": 2024,
    "authorships": [
        {"author": {"display_name": "Jiasheng Huang"}},
        {"author": {"display_name": "Wei Zhou"}},
    ],
    "abstract_inverted_index": {"We": [0], "scale": [1], "alignment": [2], ".": [3]},
    "primary_location": {
        "landing_page_url": "https://example.org/landing",
        "pdf_url": None,
        "source": {"display_name": "CVPR", "type": "conference"},
    },
    "best_oa_location": {"pdf_url": "https://example.org/oa.pdf"},
    "open_access": {"is_oa": True, "oa_status": "gold"},
    "cited_by_count": 30,
    "type": "article",
    "keywords": [{"display_name": "Multimodal Learning"}],
}


class FakeHttp:
    """给假客户端用的 http 占位对象（SearchService 只读取 requests_made）。"""

    def __init__(self) -> None:
        self.stats = type("Stats", (), {"requests_made": 0})()


class FakeClient:
    """返回预置结果的假数据源，用于端到端流程测试（不联网）。"""

    def __init__(self, name: str, papers: list[PaperMetadata]) -> None:
        self.name = name
        self._papers = papers
        self.http = FakeHttp()

    def search(self, query: SearchQuery, limit: int | None = None) -> list[PaperMetadata]:
        return list(self._papers)


def make_paper(**kwargs) -> PaperMetadata:
    defaults = {
        "title": "Sample Paper",
        "year": 2024,
        "source": "openalex",
    }
    defaults.update(kwargs)
    return PaperMetadata(**defaults)


# --------------------------------------------------------------------------- #
# 1. 归一化与标识符
# --------------------------------------------------------------------------- #


class TestNormalization(unittest.TestCase):
    def test_normalize_doi_variants(self) -> None:
        self.assertEqual(normalize_doi("https://doi.org/10.1000/ABC"), "10.1000/abc")
        self.assertEqual(normalize_doi("doi: 10.1000/ABC."), "10.1000/abc")
        self.assertEqual(normalize_doi("10.1000/abc;"), "10.1000/abc")
        self.assertIsNone(normalize_doi(None))
        self.assertIsNone(normalize_doi("not-a-doi"))

    def test_normalize_arxiv_id_strips_version(self) -> None:
        self.assertEqual(normalize_arxiv_id("2401.12345v2"), "2401.12345")
        self.assertEqual(normalize_arxiv_id("arXiv:2401.12345"), "2401.12345")
        self.assertEqual(
            normalize_arxiv_id("https://arxiv.org/pdf/2401.12345v3.pdf"), "2401.12345"
        )
        self.assertEqual(normalize_arxiv_id("cs/0701001"), "cs/0701001")
        self.assertIsNone(normalize_arxiv_id("10.1000/xyz"))

    def test_arxiv_id_from_doi(self) -> None:
        self.assertEqual(arxiv_id_from_doi("10.48550/arxiv.2401.12345"), "2401.12345")
        self.assertIsNone(arxiv_id_from_doi("10.1000/xyz"))

    def test_normalize_title_ignores_punctuation_and_case(self) -> None:
        left = normalize_title("Attention Is All You Need")
        right = normalize_title("attention is all you need.")
        self.assertEqual(left, right)
        self.assertNotEqual(normalize_title("Attention"), normalize_title("Attentions"))

    def test_title_similarity(self) -> None:
        self.assertEqual(title_similarity("Same Title", "same title"), 1.0)
        high = title_similarity(
            "Multimodal Alignment for Sentiment Analysis",
            "Multimodal Alignment for Sentiment Analysis: A Study",
        )
        self.assertGreater(high, 0.9)
        low = title_similarity("Deep Learning", "Graph Neural Networks")
        self.assertLess(low, 0.6)

    def test_canonical_paper_type(self) -> None:
        self.assertEqual(canonical_paper_type("JournalArticle"), PAPER_TYPE_JOURNAL)
        self.assertEqual(canonical_paper_type("Conference"), PAPER_TYPE_CONFERENCE)
        self.assertEqual(canonical_paper_type("posted-content"), PAPER_TYPE_PREPRINT)
        self.assertEqual(canonical_paper_type("dissertation"), "thesis")
        self.assertEqual(canonical_paper_type(None), "unknown")
        self.assertEqual(canonical_paper_type("weird-new-type"), "other")

    def test_canonical_paper_id_prefers_doi(self) -> None:
        with_doi = canonical_paper_id("Title", 2024, "10.1/abc")
        self.assertTrue(with_doi.startswith("C-"))
        self.assertEqual(len(with_doi), 14)
        self.assertNotEqual(with_doi, canonical_paper_id("Title", 2024, "10.1/xyz"))

    def test_make_run_id(self) -> None:
        run_id = make_run_id("Multimodal Alignment!!", when=None)
        self.assertRegex(run_id, r"^\d{8}-\d{6}-[a-z0-9-]+$")


# --------------------------------------------------------------------------- #
# 2. 数据结构与参数校验
# --------------------------------------------------------------------------- #


class TestSchemas(unittest.TestCase):
    def test_post_init_normalizes_fields(self) -> None:
        paper = PaperMetadata(
            title="  A   Title ",
            doi="https://doi.org/10.1/ABC",
            arxiv_id="2401.00001v3",
            source="arxiv",
            publication_type="conference",
        )
        self.assertEqual(paper.title, "A Title")
        self.assertEqual(paper.doi, "10.1/abc")
        self.assertEqual(paper.arxiv_id, "2401.00001")
        self.assertEqual(paper.publication_type, PAPER_TYPE_CONFERENCE)
        self.assertEqual(paper.sources, ["arxiv"])
        self.assertTrue(paper.paper_id.startswith("C-"))

    def test_arxiv_id_recovered_from_doi(self) -> None:
        paper = PaperMetadata(title="X", doi="10.48550/arXiv.2401.12345")
        self.assertEqual(paper.arxiv_id, "2401.12345")

    def test_richness_counts_filled_fields(self) -> None:
        sparse = PaperMetadata(title="Only Title")
        rich = PaperMetadata(
            title="Full",
            authors=["A"],
            abstract="abs",
            year=2024,
            doi="10.1/x",
            publication="CVPR",
            citation_count=3,
            keywords=["k"],
        )
        self.assertGreater(rich.richness(), sparse.richness())

    def test_round_trip_serialization(self) -> None:
        paper = make_paper(doi="10.1/abc", keywords=["a", "b"])
        restored = PaperMetadata.from_dict(paper.to_dict())
        self.assertEqual(restored.to_dict(), paper.to_dict())
        # 未知字段应被忽略而不是抛错（向前兼容）
        extra = dict(paper.to_dict(), unknown_field="x")
        self.assertEqual(PaperMetadata.from_dict(extra).doi, "10.1/abc")

    def test_query_validation(self) -> None:
        with self.assertRaises(QueryValidationError):
            SearchQuery(topic="")
        with self.assertRaises(QueryValidationError):
            SearchQuery(topic="x", year_from=2025, year_to=2020)
        with self.assertRaises(QueryValidationError):
            SearchQuery(topic="x", limit=0)
        with self.assertRaises(QueryValidationError):
            SearchQuery(topic="x", limit=201)
        with self.assertRaises(QueryValidationError):
            SearchQuery(topic="x", paper_type="not-a-type")
        with self.assertRaises(QueryValidationError):
            SearchQuery(topic="x", sources=["unknown-source"])
        with self.assertRaises(QueryValidationError):
            SearchQuery(topic="x", sort_by="random")

    def test_effective_sources_order_is_stable(self) -> None:
        query = SearchQuery(topic="x", sources=["crossref", "arxiv"])
        self.assertEqual(query.effective_sources, ["arxiv", "crossref"])

    def test_saved_pdf_count_is_zero(self) -> None:
        result = SearchResult(run_id="r", query=SearchQuery(topic="x"), papers=[])
        self.assertEqual(result.saved_pdf_count, 0)


# --------------------------------------------------------------------------- #
# 3. 四个数据源的字段映射（离线夹具）
# --------------------------------------------------------------------------- #


class TestSourceMapping(unittest.TestCase):
    def setUp(self) -> None:
        self.arxiv = ArxivClient()
        self.s2 = SemanticScholarClient()
        self.crossref = CrossrefClient()
        self.openalex = OpenAlexClient()

    def test_arxiv_feed_parsing(self) -> None:
        entries, total = self.arxiv._parse_feed(ARXIV_FEED)
        self.assertEqual(total, 1)
        paper = self.arxiv._to_metadata(entries[0])
        assert paper is not None

        self.assertEqual(paper.arxiv_id, "2401.12345")
        self.assertEqual(paper.year, 2024)
        self.assertEqual(paper.authors, ["Jiasheng Huang", "Wei Zhou"])
        self.assertIn("Multimodal Alignment", paper.title)
        self.assertIn("/pdf/", paper.pdf_url)
        self.assertTrue(paper.is_open_access)
        self.assertEqual(paper.publication_type, PAPER_TYPE_PREPRINT)
        self.assertEqual(paper.publication, "CVPR 2024")
        self.assertIn("cs.CL", paper.keywords)
        self.assertIsNone(paper.citation_count)

    def test_arxiv_query_builder(self) -> None:
        query = SearchQuery(topic="multimodal alignment", authors=["Zhou"])
        self.assertEqual(
            build_search_query(query),
            '(all:"multimodal alignment") AND (au:"Zhou")',
        )
        self.assertEqual(build_search_query(SearchQuery(topic="transformer")), "all:transformer")

    def test_semantic_scholar_mapping(self) -> None:
        paper = self.s2._to_metadata(S2_ITEM)
        assert paper is not None
        self.assertEqual(paper.doi, "10.1234/abc")
        self.assertEqual(paper.arxiv_id, "2501.00001")
        self.assertEqual(paper.publication_type, PAPER_TYPE_CONFERENCE)
        self.assertEqual(paper.publication, "CVPR")
        self.assertEqual(paper.citation_count, 12)
        self.assertTrue(paper.is_open_access)
        self.assertEqual(paper.source, "semantic_scholar")
        self.assertEqual(paper.source_ids["semantic_scholar"], "abc123def")

    def test_crossref_mapping_and_jats_cleaning(self) -> None:
        paper = self.crossref._to_metadata(CROSSREF_ITEM)
        assert paper is not None
        self.assertEqual(paper.abstract, "We study things .")
        self.assertEqual(paper.year, 2023)
        self.assertEqual(paper.publication, "Electronics")
        self.assertEqual(paper.publication_type, PAPER_TYPE_JOURNAL)
        self.assertTrue(paper.is_open_access)
        self.assertEqual(paper.pdf_url, "https://example.org/a.pdf")
        self.assertEqual(paper.authors, ["Jiasheng Huang"])
        self.assertIn("Signal Processing", paper.keywords)

    def test_crossref_without_license_is_unknown_not_false(self) -> None:
        item = dict(CROSSREF_ITEM)
        item.pop("license")
        item.pop("link")
        paper = self.crossref._to_metadata(item)
        assert paper is not None
        self.assertIsNone(paper.is_open_access)
        self.assertIsNone(paper.pdf_url)

    def test_openalex_abstract_reconstruction(self) -> None:
        self.assertEqual(
            reconstruct_abstract({"Deep": [0], "learning": [1], "works": [2]}),
            "Deep learning works",
        )
        self.assertEqual(reconstruct_abstract(None), "")
        # 乱序位置必须按索引还原
        self.assertEqual(
            reconstruct_abstract({"b": [1], "a": [0]}),
            "a b",
        )

    def test_openalex_mapping_and_conference_detection(self) -> None:
        paper = self.openalex._to_metadata(OPENALEX_WORK)
        assert paper is not None
        self.assertEqual(paper.doi, "10.5555/abc")
        self.assertEqual(paper.publication_type, PAPER_TYPE_CONFERENCE)
        self.assertEqual(paper.abstract, "We scale alignment .")
        self.assertEqual(paper.citation_count, 30)
        self.assertEqual(paper.pdf_url, "https://example.org/oa.pdf")
        self.assertEqual(paper.publication, "CVPR")
        self.assertIn("Multimodal Learning", paper.keywords)

    def test_openalex_journal_article_detection(self) -> None:
        work = json.loads(json.dumps(OPENALEX_WORK))
        work["primary_location"]["source"]["type"] = "journal"
        paper = self.openalex._to_metadata(work)
        assert paper is not None
        self.assertEqual(paper.publication_type, PAPER_TYPE_JOURNAL)

    def test_openalex_preprint_detection(self) -> None:
        work = json.loads(json.dumps(OPENALEX_WORK))
        work["type"] = "preprint"
        paper = self.openalex._to_metadata(work)
        assert paper is not None
        self.assertEqual(paper.publication_type, PAPER_TYPE_PREPRINT)

    def test_jats_cleaning_edge_cases(self) -> None:
        self.assertEqual(clean_jats_abstract(None), "")
        self.assertEqual(
            clean_jats_abstract("<jats:p>Abstract: hello &amp; world</jats:p>"),
            "hello & world",
        )


# --------------------------------------------------------------------------- #
# 4. 去重与合并（核心）
# --------------------------------------------------------------------------- #


class TestDeduplication(unittest.TestCase):
    def setUp(self) -> None:
        self.dedup = Deduplicator()

    def test_doi_match_merges_without_losing_metadata(self) -> None:
        rich = make_paper(
            title="Unified Multimodal Alignment",
            doi="10.1/abc",
            year=2025,
            authors=["Jiasheng Huang"],
            abstract="short abstract",
            publication="CVPR",
            citation_count=12,
            keywords=["alignment"],
            source="openalex",
            source_ids={"openalex": "W123"},
        )
        other = make_paper(
            title="Unified Multimodal Alignment",
            doi="10.1/abc",
            year=2025,
            abstract="a much longer abstract with more details",
            pdf_url="https://example.org/p.pdf",
            is_open_access=True,
            keywords=["multimodal"],
            source="semantic_scholar",
            source_ids={"semantic_scholar": "abc123"},
        )

        merged, merges = self.dedup.deduplicate([rich, other])

        self.assertEqual(len(merged), 1)
        self.assertEqual(len(merges), 1)
        paper = merged[0]
        self.assertEqual(merges[0].rule, "doi")
        # 元数据不丢失
        self.assertEqual(paper.abstract, "a much longer abstract with more details")
        self.assertEqual(paper.publication, "CVPR")
        self.assertEqual(paper.citation_count, 12)
        self.assertEqual(paper.pdf_url, "https://example.org/p.pdf")
        self.assertTrue(paper.is_open_access)
        self.assertEqual(sorted(paper.keywords), ["alignment", "multimodal"])
        # 多来源保留
        self.assertIn("openalex", paper.sources)
        self.assertIn("semantic_scholar", paper.sources)
        self.assertEqual(set(paper.source_ids), {"openalex", "semantic_scholar"})

    def test_arxiv_id_match_beats_title(self) -> None:
        first = make_paper(title="Paper A", arxiv_id="2401.00001", source="arxiv", year=2024)
        second = make_paper(
            title="Completely Different Title", arxiv_id="2401.00001v3", source="openalex", year=2024
        )
        merged, merges = self.dedup.deduplicate([first, second])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merges[0].rule, "arxiv_id")

    def test_title_normalization_match(self) -> None:
        first = make_paper(title="Attention Is All You Need", source="openalex")
        second = make_paper(title="attention is all you need.", source="crossref")
        merged, merges = self.dedup.deduplicate([first, second])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merges[0].rule, "title_exact")

    def test_fuzzy_title_with_year(self) -> None:
        first = make_paper(
            title="Multimodal Alignment for Sentiment Analysis", year=2024, source="openalex"
        )
        second = make_paper(
            title="Multimodal Alignment for Sentiment Analysis: A Comprehensive Study",
            year=2024,
            source="crossref",
        )
        merged, merges = self.dedup.deduplicate([first, second])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merges[0].rule, "title_fuzzy")

    def test_same_title_different_year_merges_but_records_conflict(self) -> None:
        """按需求第 3 条，标准化标题相同即判定重复；但年份差异必须留痕。"""
        first = make_paper(title="Survey of Multimodal Alignment", year=2019, source="openalex")
        second = make_paper(title="Survey of Multimodal Alignment", year=2025, source="crossref")
        merged, merges = self.dedup.deduplicate([first, second])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merges[0].rule, "title_exact")
        self.assertEqual(merged[0].year, 2019)
        self.assertEqual(merged[0].field_conflicts["year"]["dropped"], [2025])

    def test_titles_match_rules(self) -> None:
        """标题匹配：相似度与「副标题扩展」，且短标题不得被长标题吞并。"""
        self.assertTrue(
            titles_match(
                "Multimodal Alignment for Sentiment Analysis",
                "Multimodal Alignment for Sentiment Analysis: A Comprehensive Study",
            )
        )
        self.assertFalse(titles_match("Deep learning", "Deep learning for NLP"))
        self.assertTrue(titles_match("Attention Is All You Need", "attention is all you need."))

    def test_identifier_conflict_detection(self) -> None:
        left = make_paper(title="X", doi="10.1/a", arxiv_id="2401.00001")
        right = make_paper(title="Y", doi="10.1/b", arxiv_id="2401.00001")
        self.assertTrue(identifiers_conflict(left, right))
        same = make_paper(title="Z", doi="10.1/a", arxiv_id="2401.00001")
        self.assertFalse(identifiers_conflict(left, same))

    def test_conflicting_doi_blocks_fuzzy_merge(self) -> None:
        first = make_paper(
            title="A Study of Multimodal Alignment", year=2024, doi="10.1/aaa", source="openalex"
        )
        second = make_paper(
            title="A Study of Multimodal Alignment!", year=2024, doi="10.1/bbb", source="crossref"
        )
        merged, _ = self.dedup.deduplicate([first, second])
        self.assertEqual(len(merged), 2)

    def test_unrelated_titles_not_merged(self) -> None:
        first = make_paper(title="Graph Neural Networks for Molecules", year=2024)
        second = make_paper(title="Reinforcement Learning for Robotics", year=2024)
        merged, _ = self.dedup.deduplicate([first, second])
        self.assertEqual(len(merged), 2)

    def test_year_conflict_is_recorded(self) -> None:
        first = make_paper(title="Attention Is All You Need", year=2017, doi="10.1/x", source="openalex")
        second = make_paper(title="Attention Is All You Need", year=2014, doi="10.1/x", source="crossref")
        merged, _ = self.dedup.deduplicate([first, second])
        self.assertEqual(merged[0].year, 2017)
        self.assertIn("year", merged[0].field_conflicts)
        self.assertEqual(merged[0].field_conflicts["year"]["dropped"], [2014])

    def test_preprint_type_upgraded_by_published_version(self) -> None:
        """同一工作既有预印本又有正式出版记录时，类型应体现「已正式发表」。"""
        preprint = make_paper(
            title="Implicit Multimodal Alignment",
            arxiv_id="2405.16700",
            year=2024,
            publication_type=PAPER_TYPE_PREPRINT,
            source="arxiv",
        )
        published = make_paper(
            title="Implicit Multimodal Alignment",
            year=2024,
            publication_type=PAPER_TYPE_CONFERENCE,
            publication="NeurIPS",
            source="crossref",
        )
        merged, _ = self.dedup.deduplicate([preprint, published])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].publication_type, PAPER_TYPE_CONFERENCE)
        self.assertIn("publication_type", merged[0].field_conflicts)
        self.assertEqual(merged[0].publication, "NeurIPS")

    def test_paper_id_stable_regardless_of_order(self) -> None:
        first = make_paper(title="Stable Id Paper", year=2024, doi="10.1/stable", source="openalex")
        second = make_paper(title="Stable Id Paper", year=2024, doi="10.1/stable", source="crossref")
        merged_a, _ = self.dedup.deduplicate([first, second])
        merged_b, _ = Deduplicator().deduplicate(
            [
                make_paper(title="Stable Id Paper", year=2024, doi="10.1/stable", source="crossref"),
                make_paper(title="Stable Id Paper", year=2024, doi="10.1/stable", source="openalex"),
            ]
        )
        self.assertEqual(merged_a[0].paper_id, merged_b[0].paper_id)
        self.assertTrue(merged_a[0].paper_id.startswith("C-"))


# --------------------------------------------------------------------------- #
# 5. 筛选与排序
# --------------------------------------------------------------------------- #


class TestFilterAndRank(unittest.TestCase):
    def setUp(self) -> None:
        self.service = SearchService(clients={})
        self.query = SearchQuery(topic="multimodal alignment", year_from=2020, year_to=2025)

    def test_year_filter(self) -> None:
        paper = make_paper(year=2019)
        self.assertEqual(self.service._drop_reason(paper, self.query), "year_before_2020")
        self.assertIsNone(self.service._drop_reason(make_paper(year=2021), self.query))
        self.assertEqual(
            self.service._drop_reason(make_paper(year=None), self.query), "year_missing"
        )

    def test_author_filter_partial_match(self) -> None:
        query = SearchQuery(topic="x", authors=["Zhou"])
        paper = make_paper(authors=["Wei Zhou", "Jiasheng Huang"], year=2024)
        self.assertIsNone(self.service._drop_reason(paper, query))
        self.assertEqual(
            self.service._drop_reason(make_paper(authors=["Alice Chen"], year=2024), query),
            "author_mismatch",
        )

    def test_venue_filter(self) -> None:
        query = SearchQuery(topic="x", venue="CVPR")
        self.assertIsNone(
            self.service._drop_reason(
                make_paper(publication="CVPR 2024", year=2024), query
            )
        )
        self.assertEqual(
            self.service._drop_reason(
                make_paper(publication="Electronics", year=2024), query
            ),
            "venue_mismatch",
        )

    def test_type_and_oa_and_citation_filters(self) -> None:
        query = SearchQuery(
            topic="x", paper_type=PAPER_TYPE_CONFERENCE, open_access_only=True, min_citation_count=5
        )
        ok = make_paper(year=2024, publication_type=PAPER_TYPE_CONFERENCE, is_open_access=True, citation_count=6)
        self.assertIsNone(self.service._drop_reason(ok, query))

        wrong_type = make_paper(year=2024, publication_type=PAPER_TYPE_JOURNAL, is_open_access=True, citation_count=6)
        self.assertTrue(self.service._drop_reason(wrong_type, query).startswith("type_"))

        unknown_oa = make_paper(year=2024, publication_type=PAPER_TYPE_CONFERENCE, is_open_access=None, citation_count=6)
        self.assertEqual(self.service._drop_reason(unknown_oa, query), "not_open_access")

        low_citation = make_paper(year=2024, publication_type=PAPER_TYPE_CONFERENCE, is_open_access=True, citation_count=2)
        self.assertEqual(self.service._drop_reason(low_citation, query), "citation_below_threshold")

    def test_ranking_prefers_title_hit_and_is_explainable(self) -> None:
        title_hit = make_paper(
            title="Multimodal Alignment with Transformers",
            abstract="nothing relevant here",
            year=2025,
            citation_count=10,
        )
        body_hit = make_paper(
            title="A Generic Model",
            abstract="we discuss multimodal alignment in depth",
            year=2025,
            citation_count=10,
        )
        ranked = self.service._rank([title_hit, body_hit], self.query)
        by_title = next(p for p in ranked if "Multimodal Alignment" in p.title)
        by_body = next(p for p in ranked if "Multimodal Alignment" not in p.title)

        self.assertGreater(by_title.rank_score, by_body.rank_score)
        for paper in ranked:
            self.assertTrue(0.0 <= paper.rank_score <= 1.0)
            self.assertEqual(
                set(paper.rank_signals),
                {"relevance", "citations", "recency", "accessibility"},
            )

    def test_sort_modes(self) -> None:
        papers = [
            make_paper(title="A", year=2020, citation_count=1, rank_score=0.9),
            make_paper(title="B", year=2024, citation_count=100, rank_score=0.5),
        ]
        by_citation = SearchService._sort(papers, "citations")
        self.assertEqual(by_citation[0].title, "B")
        by_year = SearchService._sort(papers, "year")
        self.assertEqual(by_year[0].title, "B")
        by_relevance = SearchService._sort(papers, "relevance")
        self.assertEqual(by_relevance[0].title, "A")


# --------------------------------------------------------------------------- #
# 6. 端到端（假数据源）与候选持久化
# --------------------------------------------------------------------------- #


class TestSearchServiceEndToEnd(unittest.TestCase):
    def test_full_pipeline_with_fake_sources(self) -> None:
        duplicate_a = make_paper(
            title="Unified Multimodal Alignment",
            doi="10.1/dup",
            year=2024,
            abstract="short",
            source="openalex",
            citation_count=5,
        )
        duplicate_b = make_paper(
            title="Unified Multimodal Alignment",
            doi="10.1/dup",
            year=2024,
            abstract="a longer abstract",
            source="crossref",
        )
        filtered_out = make_paper(title="Old Alignment Work", year=2010, source="arxiv")
        kept = make_paper(
            title="Multimodal Alignment Revisited", year=2023, source="arxiv"
        )

        clients = {
            "openalex": FakeClient("openalex", [duplicate_a, filtered_out]),
            "crossref": FakeClient("crossref", [duplicate_b]),
            "arxiv": FakeClient("arxiv", [kept]),
        }

        with tempfile.TemporaryDirectory() as tmp:
            store = CandidateStore(Path(tmp))
            service = SearchService(clients=clients, store=store)
            # 避免测试触碰真实文献库
            with patch.object(
                SearchService, "_annotate_in_library", return_value=None
            ):
                result = service.search(
                    SearchQuery(topic="multimodal alignment", year_from=2020, limit=10)
                )

            self.assertEqual(result.raw_count, 4)
            self.assertEqual(result.deduped_count, 3)
            self.assertEqual(len(result.papers), 2)
            self.assertEqual(result.saved_pdf_count, 0)
            self.assertIn("year_before_2020", [d.reason for d in result.drops])

            files = list(Path(tmp).glob("*.json"))
            self.assertEqual(len(files), 1)

            payload = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertEqual(payload["kind"], KIND)
            self.assertIn("未下载", payload["storage_note"])
            self.assertEqual(len(payload["papers"]), 2)

            # 还原后结构一致
            restored = store.load_papers(result.run_id)
            self.assertEqual(restored[0].paper_id, result.papers[0].paper_id)

    def test_source_failure_is_isolated(self) -> None:
        class BrokenClient:
            name = "broken"

            def __init__(self) -> None:
                self.http = FakeHttp()

            def search(self, query, limit=None):
                raise ApiError("broken", "模拟 429", status=429, retryable=True)

        good = FakeClient("arxiv", [make_paper(title="Good Paper", year=2024)])

        service = SearchService(clients={"broken": BrokenClient(), "arxiv": good})
        with tempfile.TemporaryDirectory() as tmp:
            service.store = CandidateStore(Path(tmp))
            with patch.object(SearchService, "_annotate_in_library", return_value=None):
                result = service.search(
                    SearchQuery(topic="alignment", sources=["arxiv"], limit=5), save=False
                )
        # 未在 effective_sources 中的源不会被调用
        self.assertEqual(len(result.papers), 1)
        self.assertEqual(result.errors, [])

    def test_all_sources_failing_yields_errors(self) -> None:
        class BrokenClient:
            name = "broken"

            def __init__(self) -> None:
                self.http = FakeHttp()

            def search(self, query, limit=None):
                raise ApiError("broken", "模拟失败", status=500, retryable=True)

        service = SearchService(clients={"arxiv": BrokenClient()})
        with patch.object(SearchService, "_annotate_in_library", return_value=None):
            result = service.search(
                SearchQuery(topic="alignment", sources=["arxiv"], limit=5), save=False
            )
        self.assertEqual(result.papers, [])
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0].error_type, "HTTP500")
        self.assertTrue(result.errors[0].retryable)


class TestCandidateStore(unittest.TestCase):
    def test_save_and_list_and_latest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CandidateStore(Path(tmp))
            query = SearchQuery(topic="alignment", limit=5)
            result = SearchResult(
                run_id="20260101-000000-alignment",
                query=query,
                papers=[make_paper(title="P1", year=2024)],
                raw_count=1,
                deduped_count=1,
            )
            path = store.save(result)
            self.assertTrue(path.exists())

            runs = store.list_runs()
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["run_id"], result.run_id)
            self.assertEqual(runs[0]["returned_count"], 1)

            self.assertIsNotNone(store.latest())
            self.assertIsNone(store.load("not-exist"))

            # 同一 run_id 二次保存不覆盖
            store.save(result)
            self.assertEqual(len(list(Path(tmp).glob("*.json"))), 2)

    def test_store_does_not_touch_library_paths(self) -> None:
        """候选目录之外不应产生任何文件（尤其是 data/papers 与 papers 表）。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = CandidateStore(Path(tmp) / "nested" / "candidates")
            result = SearchResult(
                run_id="20260101-000001-x",
                query=SearchQuery(topic="x"),
                papers=[],
            )
            store.save(result)
            created = [p for p in (Path(tmp)).rglob("*") if p.is_file()]
            self.assertEqual(len(created), 1)


# --------------------------------------------------------------------------- #
# 7. HTTP 客户端：重试与错误分类
# --------------------------------------------------------------------------- #


class TestHttpClient(unittest.TestCase):
    def _client(self, responses, **kwargs) -> tuple[HttpClient, list]:
        calls: list[tuple[str, dict]] = []
        client = HttpClient(source="test", min_interval=0, backoff_base=0.01, **kwargs)

        def fake_send(url, params, extra_headers):
            calls.append((url, params))
            return responses.pop(0)

        client._send = fake_send  # type: ignore[assignment]
        return client, calls

    def test_retry_on_429_then_success(self) -> None:
        client, calls = self._client(
            [
                (429, {"Retry-After": "0"}, "slow down"),
                (200, {}, '{"ok": true}'),
            ],
            max_retries=2,
        )
        payload = client.get_json("https://api.example.org/x", {"q": "a"})
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertEqual(client.stats.rate_limit_hits, 1)
        self.assertEqual(client.stats.retries, 1)

    def test_retry_exhausted_raises_retryable(self) -> None:
        client, _ = self._client([(503, {}, "down")] * 3, max_retries=2)
        with self.assertRaises(ApiError) as ctx:
            client.get_json("https://api.example.org/x")
        self.assertEqual(ctx.exception.status, 503)
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(ctx.exception.error_type, "HTTP503")

    def test_4xx_is_not_retried(self) -> None:
        client, calls = self._client([(400, {}, "bad request")], max_retries=3)
        with self.assertRaises(ApiError) as ctx:
            client.get_json("https://api.example.org/x")
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(len(calls), 1)

    def test_invalid_json_raises_non_retryable(self) -> None:
        client, _ = self._client([(200, {}, "<html>not json</html>")], max_retries=0)
        with self.assertRaises(ApiError) as ctx:
            client.get_json("https://api.example.org/x")
        self.assertIn("JSON", ctx.exception.message)
        self.assertFalse(ctx.exception.retryable)

    def test_params_cleaning(self) -> None:
        client, calls = self._client([(200, {}, "{}")], max_retries=0)
        client.get_json(
            "https://api.example.org/x",
            {"a": None, "b": "  ", "c": True, "d": ["x", "y"], "e": 3},
        )
        _, params = calls[0]
        self.assertNotIn("a", params)
        self.assertNotIn("b", params)
        self.assertEqual(params["c"], "true")
        self.assertEqual(params["d"], "x,y")
        self.assertEqual(params["e"], "3")


if __name__ == "__main__":
    unittest.main(verbosity=2)
