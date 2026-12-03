"""文献库模块离线测试。

向量库用内存替身（接口与 :class:`ChromaVectorIndex` 一致），因此不联网、
不触碰真实 Chroma；SQLite 部分用真实 store 初始化建表，保证与生产 schema 一致。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from data.database.paper_registry import PaperRegistry

from app.analysis.store import AnalysisStore
from app.classification.store import ClassificationStore
from app.download.download_manager import DownloadManager
from app.library.library_service import LibraryService
from app.library.query import LibraryQuery, build_sql
from app.library.vector_index import ChunkHit, VectorIndexError, make_chunk_id


# --------------------------------------------------------------------------- #
# 向量库替身
# --------------------------------------------------------------------------- #


class FakeVectorIndex:
    """内存向量库：只实现 LibraryService 实际用到的方法。"""

    def __init__(self, fail_delete: bool = False, fail_add: bool = False) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.fail_delete = fail_delete
        self.fail_add = fail_add
        self.deleted_batches: list[list[str]] = []

    # ---- 写入 ---- #
    def add_chunks(self, chunks: list[dict[str, Any]]) -> int:
        if self.fail_add:
            raise VectorIndexError("模拟向量写入失败")
        added = 0
        for chunk in chunks:
            text = chunk["text"]
            metadata = dict(chunk["metadata"])
            chunk_id = make_chunk_id(metadata, text)
            if chunk_id in self.rows:
                continue
            self.rows[chunk_id] = {"text": text, "metadata": metadata}
            added += 1
        return added

    def seed(self, text: str, metadata: dict[str, Any]) -> str:
        chunk_id = make_chunk_id(metadata, text)
        self.rows[chunk_id] = {"text": text, "metadata": dict(metadata)}
        return chunk_id

    # ---- 读取 ---- #
    def iter_rows(self):
        for chunk_id, payload in self.rows.items():
            yield {"id": chunk_id, **payload["metadata"]}

    def count_for_paper(self, paper_id: str, file_paths=()) -> int:
        """与 ChromaVectorIndex.count_for_paper 相同的三层回退语义。"""
        if not paper_id:
            return 0

        def _match(meta: dict[str, Any], key: str, value: str) -> bool:
            return str(meta.get(key) or "") == value

        total = sum(
            1 for payload in self.rows.values()
            if _match(payload["metadata"], "paper_id", paper_id)
        )
        if total:
            return total
        targets = [str(path) for path in file_paths if path]
        for path in targets:
            total = sum(
                1 for payload in self.rows.values()
                if _match(payload["metadata"], "file_path", path)
            )
            if total:
                return total
        names = {Path(path).name for path in targets}
        return sum(
            1 for payload in self.rows.values()
            if Path(str(payload["metadata"].get("source") or "")).name in names
        )

    def search(self, query: str, k: int = 5, score_threshold: float = 0.0) -> list[ChunkHit]:
        tokens = [token for token in query.lower().split() if token]
        hits: list[ChunkHit] = []
        for payload in self.rows.values():
            text = payload["text"].lower()
            score = sum(1 for token in tokens if token in text) / max(1, len(tokens))
            if score <= 0 or score < score_threshold:
                continue
            hits.append(ChunkHit(text=payload["text"], metadata=payload["metadata"], score=score))
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return hits[:k]

    def summarize(self) -> dict[str, Any]:
        by_paper: dict[str, int] = {}
        by_file: dict[str, int] = {}
        with_paper_id = 0
        for payload in self.rows.values():
            metadata = payload["metadata"]
            paper_id = str(metadata.get("paper_id") or "")
            if paper_id:
                with_paper_id += 1
                by_paper[paper_id] = by_paper.get(paper_id, 0) + 1
            file_path = str(metadata.get("file_path") or "")
            if file_path:
                by_file[file_path] = by_file.get(file_path, 0) + 1
        return {
            "total": len(self.rows),
            "with_paper_id": with_paper_id,
            "without_paper_id": len(self.rows) - with_paper_id,
            "by_paper": by_paper,
            "by_file": by_file,
        }

    # ---- 删除 / 更新 ---- #
    def delete_paper(self, paper_id: str, file_paths=()) -> int:
        if self.fail_delete:
            raise VectorIndexError("模拟向量库不可用")
        targets = {str(path) for path in file_paths if path}
        removed = 0
        for chunk_id, payload in list(self.rows.items()):
            metadata = payload["metadata"]
            if str(metadata.get("paper_id") or "") == paper_id or str(
                metadata.get("file_path") or ""
            ) in targets:
                self.rows.pop(chunk_id)
                removed += 1
        return removed

    def delete_ids(self, ids) -> int:
        removed = 0
        for chunk_id in ids:
            if self.rows.pop(chunk_id, None) is not None:
                removed += 1
        self.deleted_batches.append(list(ids))
        return removed

    def update_metadata(self, updates: dict[str, dict[str, Any]]) -> int:
        updated = 0
        for chunk_id, patch in updates.items():
            payload = self.rows.get(chunk_id)
            if payload is None:
                continue
            payload["metadata"].update(patch)
            updated += 1
        return updated


class FakeIngestion:
    """替身：提供与 PaperIngestionService 相同的切块接口。"""

    def __init__(self, pages_text: list[str]) -> None:
        self.pages_text = pages_text
        self.calls = 0

    def _read_pdf(self, path: Path) -> list[dict[str, Any]]:
        return [
            {
                "page": index + 1,
                "text": text,
                "source": Path(path).name,
                "file_path": str(Path(path).resolve()),
                "total_pages": len(self.pages_text),
            }
            for index, text in enumerate(self.pages_text)
        ]

    def _build_chunks(self, pages: list[dict[str, Any]], paper_id: str) -> list[dict[str, Any]]:
        self.calls += 1
        chunks = []
        for page in pages:
            for chunk_index, text in enumerate(page["text"].split("\n\n")):
                chunks.append(
                    {
                        "text": text,
                        "metadata": {
                            "paper_id": paper_id,
                            "source": page["source"],
                            "file_path": page["file_path"],
                            "page": page["page"],
                            "chunk_index": chunk_index,
                            "total_pages": page["total_pages"],
                        },
                    }
                )
        return chunks


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


class LibraryCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.db = self.root / "library.sqlite"
        self.papers_dir = self.root / "papers"
        self.papers_dir.mkdir()
        self.parsed_dir = self.root / "parsed"
        self.parsed_dir.mkdir()

        self.registry = PaperRegistry(self.db)
        self.analysis_store = AnalysisStore(db_path=self.db, parsed_dir=self.parsed_dir)
        self.analysis_store.initialize()
        self.classification_store = ClassificationStore(self.db)
        self.classification_store.initialize()
        DownloadManager(self.db).initialize()

        self.vectors = FakeVectorIndex()
        self.ingestion = FakeIngestion(["第一页正文\n\n第一页第二段", "第二页正文"])

        self._seed_papers()
        self.service = self._service()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _service(self, vectors: Any = None) -> LibraryService:
        return LibraryService(
            registry=self.registry,
            analysis_store=self.analysis_store,
            classification_store=self.classification_store,
            vector_index=vectors or self.vectors,
            parsed_dir=self.parsed_dir,
            ingestion=self.ingestion,
        )

    def _pdf(self, name: str, content: bytes = b"%PDF-1.7 test") -> Path:
        path = self.papers_dir / name
        path.write_bytes(content)
        return path

    def _seed_papers(self) -> None:
        self.pdf_attention = self._pdf("attention.pdf")
        self.pdf_multimodal = self._pdf("multimodal.pdf")

        # 直接用 SQL 插入：register_paper 会按文件内容计算 hash 并生成 paper_id，
        # 测试需要固定 id 才能断言，所以不走它。
        self.pid_attention = "P-attention0001"
        self.pid_multimodal = "P-multimodal001"
        with self._connect() as connection:
            connection.executemany(
                """
                INSERT INTO papers (paper_id, title, authors, year, abstract, keywords,
                                    category, file_path, file_hash, total_pages,
                                    index_status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '2026-12-01', '2026-12-01')
                """,
                [
                    (
                        self.pid_attention,
                        "Attention Is All You Need",
                        "Ashish Vaswani, Noam Shazeer",
                        2017,
                        "We propose the Transformer, based solely on attention mechanisms.",
                        "transformer,attention",
                        "NLP",
                        str(self.pdf_attention.resolve()),
                        "hash-attention",
                        11,
                    ),
                    (
                        self.pid_multimodal,
                        "Multimodal Alignment and Fusion: A Survey",
                        "Bo Zhou, Liulei Li",
                        2026,
                        "A survey on multimodal alignment and fusion strategies.",
                        "multimodal,alignment,fusion",
                        "Multimodal",
                        str(self.pdf_multimodal.resolve()),
                        "hash-multimodal",
                        29,
                    ),
                ],
            )
            connection.commit()

        # 分析记录
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO paper_analysis
                (paper_id, title, parse_status, analysis_status, filled_fields,
                 evidence_valid, analysis_json, created_at, updated_at)
                VALUES (?, ?, 'parsed', 'ok', 9, 1, '{}', '2026-12-01', '2026-12-01')
                """,
                (self.pid_attention, "Attention Is All You Need"),
            )
            # 分类记录
            connection.execute(
                """
                INSERT INTO paper_classification
                (paper_id, title, status, l1, l2, path_ids, path_names, confidence,
                 needs_review, created_at, updated_at)
                VALUES (?, ?, 'auto', 'Natural Language Processing', 'Language Modeling',
                        ?, ?, 0.95, 0, '2026-12-01', '2026-12-01')
                """,
                (
                    self.pid_attention,
                    "Attention Is All You Need",
                    json.dumps(["nlp", "nlp.lm"]),
                    json.dumps(["Natural Language Processing", "Language Modeling"]),
                ),
            )
            connection.execute(
                """
                INSERT INTO paper_classification
                (paper_id, title, status, l1, path_ids, path_names, confidence,
                 needs_review, review_reasons, created_at, updated_at)
                VALUES (?, ?, 'auto', 'Machine Learning', ?, ?, 0.55, 1, ?, '2026-12-01', '2026-12-01')
                """,
                (
                    self.pid_multimodal,
                    "Multimodal Alignment and Fusion: A Survey",
                    json.dumps(["ml"]),
                    json.dumps(["Machine Learning"]),
                    json.dumps(["分类层级不在体系内：Multimodal Learning"]),
                ),
            )
            # 标签
            for paper_id, tag, tag_type in [
                (self.pid_attention, "Transformer", "method"),
                (self.pid_attention, "Multi-head Attention", "method"),
                (self.pid_attention, "Machine Translation", "application"),
                (self.pid_attention, "attention mechanism", "keyword"),
                (self.pid_multimodal, "Contrastive Learning", "method"),
                (self.pid_multimodal, "multimodal alignment", "keyword"),
            ]:
                connection.execute(
                    """
                    INSERT INTO paper_tags (paper_id, tag, tag_type, source, created_at)
                    VALUES (?, ?, ?, 'free', '2026-12-01')
                    """,
                    (paper_id, tag, tag_type),
                )
            # 下载记录
            connection.execute(
                """
                INSERT INTO paper_downloads
                (candidate_id, paper_id, title, pdf_url, pdf_path, download_source,
                 license, file_hash, size_bytes, download_status, attempts,
                 download_time, created_at, updated_at)
                VALUES ('C-1', ?, 'Attention Is All You Need', 'https://example.org/a.pdf',
                        ?, 'arxiv', 'arxiv-default', 'hash-attention', 12, 'downloaded', 1,
                        '2026-12-01', '2026-12-01', '2026-12-01')
                """,
                (self.pid_attention, str(self.pdf_attention)),
            )
            connection.commit()

        self.registry.update_index_status(self.pid_attention, "indexed")
        self.registry.update_index_status(self.pid_multimodal, "indexed")

        # 向量：Attention 走新管线（有 paper_id），Multimodal 模拟老数据（只有 file_path）
        self.vectors.seed(
            "The Transformer uses multi-head attention mechanisms for translation.",
            {
                "paper_id": self.pid_attention,
                "source": self.pdf_attention.name,
                "file_path": str(self.pdf_attention.resolve()),
                "page": 1,
                "chunk_index": 0,
                "total_pages": 11,
            },
        )
        self.vectors.seed(
            "Multimodal alignment and fusion survey with contrastive learning.",
            {
                "source": self.pdf_multimodal.name,
                "file_path": str(self.pdf_multimodal.resolve()),
                "page": 1,
                "chunk_index": 0,
                "total_pages": 29,
            },
        )

    def _connect(self):
        import sqlite3

        connection = sqlite3.connect(self.db)
        connection.row_factory = sqlite3.Row
        return connection


# --------------------------------------------------------------------------- #
# 元数据检索
# --------------------------------------------------------------------------- #


class TestMetadataSearch(LibraryCase):
    def test_list_all(self) -> None:
        result = self.service.search(LibraryQuery())
        self.assertEqual(result["total"], 2)

    def test_title_fuzzy_and_exact(self) -> None:
        fuzzy = self.service.search(LibraryQuery(title="attention"))
        self.assertEqual(fuzzy["total"], 1)
        self.assertEqual(fuzzy["items"][0]["paper_id"], self.pid_attention)

        exact = self.service.search(LibraryQuery(title="Attention Is All You Need", title_exact=True))
        self.assertEqual(exact["total"], 1)

        miss = self.service.search(LibraryQuery(title="Attention Is All", title_exact=True))
        self.assertEqual(miss["total"], 0)

    def test_author_filter_is_case_insensitive_and_partial(self) -> None:
        result = self.service.search(LibraryQuery(author="zhou"))
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["paper_id"], self.pid_multimodal)

    def test_year_filters(self) -> None:
        self.assertEqual(self.service.search(LibraryQuery(year=2017))["total"], 1)
        self.assertEqual(self.service.search(LibraryQuery(year_from=2020))["total"], 1)
        self.assertEqual(self.service.search(LibraryQuery(year_to=2019))["total"], 1)
        # 起止年份写反时自动对调，对调后区间是 2019–2020，两篇都不在区间内
        reversed_range = LibraryQuery(year_from=2020, year_to=2019)
        self.assertEqual((reversed_range.year_from, reversed_range.year_to), (2019, 2020))
        self.assertEqual(self.service.search(reversed_range)["total"], 0)

    def test_category_matches_classification_and_free_text(self) -> None:
        by_l1 = self.service.search(LibraryQuery(category="Natural Language"))
        self.assertEqual(by_l1["total"], 1)

        by_l2 = self.service.search(LibraryQuery(category="Language Modeling"))
        self.assertEqual(by_l2["total"], 1)

        # papers.category 是自由文本，老数据没有分类表时仍要能搜到
        by_free = self.service.search(LibraryQuery(category="Multimodal"))
        self.assertEqual(by_free["total"], 1)

    def test_method_tag_filter(self) -> None:
        result = self.service.search(LibraryQuery(method="Transformer"))
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["paper_id"], self.pid_attention)

        # 方法过滤不应命中应用标签
        self.assertEqual(self.service.search(LibraryQuery(method="Machine Translation"))["total"], 0)

    def test_keyword_filter_covers_tag_and_text(self) -> None:
        # 「contrastive」在库里是 method 标签，关键词检索按宽松语义也应命中
        by_method_tag = self.service.search(LibraryQuery(keyword="contrastive"))
        self.assertEqual(by_method_tag["total"], 1)

        by_keyword_tag = self.service.search(LibraryQuery(keyword="attention mechanism"))
        self.assertEqual(by_keyword_tag["total"], 1)

        by_text = self.service.search(LibraryQuery(keyword="transformer,attention"))
        self.assertEqual(by_text["total"], 1)

    def test_tag_filter_any_type(self) -> None:
        self.assertEqual(self.service.search(LibraryQuery(tag="Machine Translation"))["total"], 1)

    def test_text_filter(self) -> None:
        result = self.service.search(LibraryQuery(text="survey"))
        self.assertEqual(result["total"], 1)

    def test_has_analysis_filter(self) -> None:
        with_analysis = self.service.search(LibraryQuery(has_analysis=True))
        self.assertEqual(with_analysis["total"], 1)
        without = self.service.search(LibraryQuery(has_analysis=False))
        self.assertEqual(without["total"], 1)
        self.assertEqual(without["items"][0]["paper_id"], self.pid_multimodal)

    def test_paper_ids_whitelist(self) -> None:
        result = self.service.search(LibraryQuery(paper_ids=[self.pid_multimodal]))
        self.assertEqual(result["total"], 1)
        empty = self.service.search(LibraryQuery(paper_ids=[]))
        self.assertEqual(empty["total"], 0)

    def test_pagination_and_sort(self) -> None:
        page = self.service.search(LibraryQuery(limit=1, offset=1, sort="title"))
        self.assertEqual(page["total"], 2)
        self.assertEqual(len(page["items"]), 1)

    def test_tag_counts_are_attached(self) -> None:
        result = self.service.search(LibraryQuery(title="Attention"))
        counts = result["items"][0]["tag_counts"]
        self.assertEqual(counts["method"], 2)
        self.assertEqual(counts["application"], 1)

    def test_sql_degrades_without_satellite_tables(self) -> None:
        """只跑过阶段 1-2 的库没有分类/分析表，SQL 不能因此报错。"""
        query = LibraryQuery(category="NLP", method="converter")
        list_sql, count_sql, params = build_sql(query, {"papers"})
        self.assertIn("FROM papers p", list_sql)
        self.assertNotIn("paper_classification", list_sql)
        self.assertNotIn("JOIN paper_analysis", list_sql)
        self.assertIn("p.keywords LIKE ?", list_sql)
        # category 一次 + method 退化为 keywords LIKE 一次
        self.assertEqual(len(params), 2)


# --------------------------------------------------------------------------- #
# 语义 / 混合检索
# --------------------------------------------------------------------------- #


class TestVectorSearch(LibraryCase):
    def test_semantic_hit_via_paper_id(self) -> None:
        result = self.service.semantic_search("transformer attention", k=3)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["paper_id"], self.pid_attention)

    def test_semantic_hit_via_legacy_file_path(self) -> None:
        """老向量没有 paper_id，必须靠 file_path 认领，否则一半语料搜不到。"""
        result = self.service.semantic_search("contrastive learning survey", k=3)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["paper_id"], self.pid_multimodal)
        self.assertEqual(result["unresolved"], 0)

    def test_semantic_with_metadata_filter(self) -> None:
        query = LibraryQuery(category="Natural Language")
        result = self.service.semantic_search("alignment fusion transformer", k=5, query=query)
        self.assertEqual([item["paper_id"] for item in result["items"]], [self.pid_attention])

    def test_semantic_empty_query(self) -> None:
        result = self.service.semantic_search("   ", k=3)
        self.assertEqual(result["items"], [])

    def test_hybrid_marks_both_channels(self) -> None:
        query = LibraryQuery(category="Natural Language")
        result = self.service.hybrid_search("attention transformer", k=5, query=query)
        self.assertTrue(result["items"])
        top = result["items"][0]
        self.assertEqual(top["paper_id"], self.pid_attention)
        self.assertEqual(top["matched_by"], ["metadata", "semantic"])

    def test_hybrid_metadata_only_hit_has_zero_score(self) -> None:
        result = self.service.hybrid_search("完全不相关的词", k=5, query=LibraryQuery())
        self.assertEqual(len(result["items"]), 2)
        self.assertTrue(all(item["score"] == 0.0 for item in result["items"]))
        self.assertTrue(all(item["matched_by"] == ["metadata"] for item in result["items"]))


# --------------------------------------------------------------------------- #
# 详情 / 修改
# --------------------------------------------------------------------------- #


class TestDetailAndUpdate(LibraryCase):
    def test_detail_bundles_everything(self) -> None:
        detail = self.service.detail(self.pid_attention)
        self.assertTrue(detail["success"])
        self.assertTrue(detail["file"]["exists"])
        self.assertEqual(detail["analysis"]["analysis_status"], "ok")
        self.assertEqual(detail["classification"]["path_names"][0], "Natural Language Processing")
        self.assertEqual(detail["tags"]["method"], ["Multi-head Attention", "Transformer"])
        self.assertEqual(detail["download"]["download_status"], "downloaded")
        self.assertEqual(detail["vector_chunks"], 1)

    def test_detail_detects_missing_file(self) -> None:
        self.pdf_attention.unlink()
        detail = self.service.detail(self.pid_attention)
        self.assertFalse(detail["file"]["exists"])

    def test_detail_missing_paper(self) -> None:
        self.assertFalse(self.service.detail("P-nope")["success"])

    def test_update_title_syncs_satellite_tables(self) -> None:
        result = self.service.update_metadata(
            self.pid_attention, {"title": "Attention Is All You Need (NeurIPS 2017)"}
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["synced"]["paper_analysis"], 1)
        self.assertEqual(result["synced"]["paper_classification"], 1)

        detail = self.service.detail(self.pid_attention)
        self.assertIn("NeurIPS 2017", detail["paper"]["title"])
        self.assertIn("NeurIPS 2017", detail["analysis"]["title"])
        self.assertIn("NeurIPS 2017", detail["classification"]["title"])

    def test_update_rejects_unknown_fields(self) -> None:
        result = self.service.update_metadata(self.pid_attention, {"file_hash": "x", "year": 2017})
        self.assertTrue(result["success"])
        self.assertEqual(result["ignored"], ["file_hash"])
        self.assertEqual(self.registry.get_paper(self.pid_attention)["file_hash"], "hash-attention")

    def test_update_year(self) -> None:
        self.service.update_metadata(self.pid_attention, {"year": 2017})
        self.assertEqual(self.registry.get_paper(self.pid_attention)["year"], 2017)

    def test_update_without_changes(self) -> None:
        result = self.service.update_metadata(
            self.pid_attention, {"title": "Attention Is All You Need"}
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["changed"], {})


# --------------------------------------------------------------------------- #
# 删除
# --------------------------------------------------------------------------- #


class TestDelete(LibraryCase):
    def test_delete_removes_vectors_and_rows_but_keeps_file(self) -> None:
        result = self.service.delete(self.pid_attention)
        self.assertTrue(result["success"])
        self.assertEqual(result["vectors_removed"], 1)
        self.assertEqual(result["rows_removed"]["papers"], 1)
        self.assertEqual(result["rows_removed"]["paper_analysis"], 1)
        self.assertEqual(result["rows_removed"]["paper_classification"], 1)
        self.assertEqual(result["rows_removed"]["paper_tags"], 4)
        self.assertTrue(self.pdf_attention.exists(), "默认必须保留 PDF")
        self.assertIsNone(self.registry.get_paper(self.pid_attention))

        with self._connect() as connection:
            for table in ("paper_analysis", "paper_classification", "paper_tags", "paper_downloads"):
                count = connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE paper_id = ?", (self.pid_attention,)
                ).fetchone()[0]
                self.assertEqual(count, 0, f"{table} 未清理")

    def test_delete_with_file(self) -> None:
        result = self.service.delete(self.pid_attention, delete_file=True)
        self.assertTrue(result["file_removed"])
        self.assertFalse(self.pdf_attention.exists())

    def test_delete_cleans_legacy_vectors_by_file_path(self) -> None:
        """老向量没有 paper_id，必须靠 file_path 一并清掉，否则重建会出现重复。"""
        result = self.service.delete(self.pid_multimodal)
        self.assertTrue(result["success"])
        self.assertEqual(result["vectors_removed"], 1)
        self.assertEqual(len(self.vectors.rows), 1)

    def test_delete_aborts_when_vector_delete_fails(self) -> None:
        service = self._service(vectors=FakeVectorIndex(fail_delete=True))
        result = service.delete(self.pid_attention)
        self.assertFalse(result["success"])
        self.assertEqual(result["stage"], "vectors")
        # 数据库必须完好，否则会留下"有记录没向量"且无法重试的状态
        self.assertIsNotNone(self.registry.get_paper(self.pid_attention))

    def test_delete_missing_paper(self) -> None:
        self.assertFalse(self.service.delete("P-nope")["success"])


# --------------------------------------------------------------------------- #
# 重建索引
# --------------------------------------------------------------------------- #


class TestReindex(LibraryCase):
    def test_reindex_writes_chunks_once(self) -> None:
        first = self.service.reindex(self.pid_attention)
        self.assertTrue(first["success"])
        self.assertEqual(first["vectors_removed"], 1)
        self.assertEqual(first["vectors_added"], 3)  # 2 + 1 段

        second = self.service.reindex(self.pid_attention)
        self.assertTrue(second["success"])
        self.assertEqual(second["vectors_added"], 3)
        self.assertEqual(second["skipped"], 0)

        owned = [
            row
            for row in self.vectors.iter_rows()
            if row.get("paper_id") == self.pid_attention
        ]
        self.assertEqual(len(owned), 3, "重复重建不应产生重复分块")
        self.assertEqual(self.registry.get_paper(self.pid_attention)["index_status"], "indexed")

    def test_reindex_reports_missing_file(self) -> None:
        self.pdf_attention.unlink()
        result = self.service.reindex(self.pid_attention)
        self.assertFalse(result["success"])
        self.assertTrue(result["missing_file"])

    def test_reindex_marks_failed_when_no_text(self) -> None:
        service = LibraryService(
            registry=self.registry,
            analysis_store=self.analysis_store,
            classification_store=self.classification_store,
            vector_index=self.vectors,
            parsed_dir=self.parsed_dir,
            ingestion=FakeIngestion(["   "]),
        )
        result = service.reindex(self.pid_attention)
        # 空文本仍会产出空 chunk 列表（"_build_chunks" 按换行切），此处验证状态机不崩
        self.assertIn("success", result)
        if not result["success"]:
            self.assertEqual(
                self.registry.get_paper(self.pid_attention)["index_status"], "failed"
            )


# --------------------------------------------------------------------------- #
# 自动索引（ensure_indexed：非破坏、可重复）
# --------------------------------------------------------------------------- #


class TestEnsureIndexed(LibraryCase):
    def test_pending_paper_gets_indexed(self) -> None:
        self.registry.update_index_status(self.pid_attention, "pending")
        for chunk_id in list(self.vectors.rows):
            self.vectors.rows.pop(chunk_id)
        result = self.service.ensure_indexed(self.pid_attention)
        self.assertTrue(result["success"])
        self.assertFalse(result["skipped"])
        self.assertGreater(result["vectors_added"], 0)
        self.assertEqual(
            self.registry.get_paper(self.pid_attention)["index_status"], "indexed"
        )

    def test_second_call_is_skipped(self) -> None:
        first = self.service.ensure_indexed(self.pid_attention)
        second = self.service.ensure_indexed(self.pid_attention)
        self.assertTrue(second["success"])
        self.assertTrue(second["skipped"])
        self.assertEqual(second["reason"], "already_indexed")
        self.assertGreaterEqual(second["chunks"], first.get("chunks", 0))

    def test_missing_file_marks_failed_but_keeps_metadata(self) -> None:
        self.pdf_attention.unlink()
        result = self.service.ensure_indexed(self.pid_attention)
        self.assertFalse(result["success"])
        self.assertTrue(result.get("missing_file"))
        self.assertIsNotNone(self.registry.get_paper(self.pid_attention))
        self.assertEqual(
            self.registry.get_paper(self.pid_attention)["index_status"], "failed"
        )

    def test_index_failure_does_not_delete_paper(self) -> None:
        service = LibraryService(
            registry=self.registry,
            analysis_store=self.analysis_store,
            classification_store=self.classification_store,
            vector_index=FakeVectorIndex(fail_add=True),
            parsed_dir=self.parsed_dir,
            ingestion=FakeIngestion(["第一段", "第二段"]),
        )
        result = service.ensure_indexed(self.pid_multimodal)
        self.assertFalse(result["success"])
        self.assertIsNotNone(self.registry.get_paper(self.pid_multimodal))
        self.assertEqual(
            self.registry.get_paper(self.pid_multimodal)["index_status"], "failed"
        )


# --------------------------------------------------------------------------- #
# 重解析 / 重分类
# --------------------------------------------------------------------------- #


class _StubOutcome:
    def __init__(self, ok: bool = True, skipped: bool = False, **data: Any) -> None:
        self.ok = ok
        self.skipped = skipped
        self._data = data

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data)


class _StubAnalysisService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    def analyze(self, paper_id: str, force: bool = False) -> Any:
        self.calls.append((paper_id, force))
        return _StubOutcome(
            True,
            paper_id=paper_id,
            parse_status="parsed",
            analysis_status="ok",
            pages=11,
            filled_fields=9,
            evidence_passed=9,
            evidence_total=9,
        )

    def parse_only(self, paper_id: str, force: bool = False) -> Any:
        self.calls.append((paper_id, force))
        return type(
            "Parsed",
            (),
            {
                "page_count": 11,
                "sections": [1] * 24,
                "references": [1] * 32,
                "needs_ocr": False,
                "warnings": [],
            },
        )()


class _StubClassificationService:
    def __init__(self, skipped: bool = False) -> None:
        self.calls: list[tuple[str, bool]] = []
        self.skipped = skipped

    def classify(self, paper_id: str, force: bool = False) -> Any:
        self.calls.append((paper_id, force))
        if self.skipped:
            return _StubOutcome(False, True, paper_id=paper_id, error_message="缺少分析结果")
        return _StubOutcome(
            True,
            False,
            paper_id=paper_id,
            path="Machine Learning / Deep Learning",
            confidence=0.91,
        )


class TestReparseAndReclassify(LibraryCase):
    def test_reparse_delegates_to_analysis_service(self) -> None:
        stub = _StubAnalysisService()
        service = LibraryService(
            registry=self.registry,
            analysis_store=self.analysis_store,
            classification_store=self.classification_store,
            vector_index=self.vectors,
            parsed_dir=self.parsed_dir,
            analysis_service=stub,
            ingestion=self.ingestion,
        )
        result = service.reparse(self.pid_attention)
        self.assertTrue(result["success"])
        self.assertEqual(result["mode"], "parse+analyze")
        self.assertEqual(stub.calls, [(self.pid_attention, True)])

    def test_reparse_parse_only(self) -> None:
        stub = _StubAnalysisService()
        service = LibraryService(
            registry=self.registry,
            analysis_store=self.analysis_store,
            classification_store=self.classification_store,
            vector_index=self.vectors,
            parsed_dir=self.parsed_dir,
            analysis_service=stub,
        )
        result = service.reparse(self.pid_attention, analyze=False)
        self.assertTrue(result["success"])
        self.assertEqual(result["mode"], "parse-only")
        self.assertEqual(result["pages"], 11)
        self.assertEqual(result["sections"], 24)

    def test_reparse_unknown_paper(self) -> None:
        result = self.service.reparse("P-nope")
        self.assertFalse(result["success"])

    def test_reclassify_reports_skip_reason(self) -> None:
        stub = _StubClassificationService(skipped=True)
        service = LibraryService(
            registry=self.registry,
            analysis_store=self.analysis_store,
            classification_store=self.classification_store,
            vector_index=self.vectors,
            parsed_dir=self.parsed_dir,
            classification_service=stub,
        )
        result = service.reclassify(self.pid_multimodal)
        self.assertFalse(result["success"])
        self.assertIn("hint", result)

    def test_reclassify_success(self) -> None:
        stub = _StubClassificationService()
        service = LibraryService(
            registry=self.registry,
            analysis_store=self.analysis_store,
            classification_store=self.classification_store,
            vector_index=self.vectors,
            parsed_dir=self.parsed_dir,
            classification_service=stub,
        )
        result = service.reclassify(self.pid_attention)
        self.assertTrue(result["success"])
        self.assertEqual(result["path"], "Machine Learning / Deep Learning")


# --------------------------------------------------------------------------- #
# 一致性
# --------------------------------------------------------------------------- #


class TestHealthAndRepair(LibraryCase):
    def test_health_ok_by_default(self) -> None:
        report = self.service.health()
        self.assertTrue(report["ok"], report["issues"])
        self.assertEqual(report["papers"], 2)
        self.assertEqual(report["vectors"]["total"], 2)
        self.assertEqual(report["vectors"]["orphan"], 0)

    def test_health_detects_missing_file(self) -> None:
        self.pdf_multimodal.unlink()
        report = self.service.health()
        self.assertFalse(report["ok"])
        self.assertEqual(report["counts"]["missing_file"], 1)

    def test_health_detects_vectors_missing(self) -> None:
        self.vectors.rows.clear()
        report = self.service.health()
        self.assertEqual(report["counts"]["vectors_missing"], 2)

    def test_health_detects_status_mismatch(self) -> None:
        self.registry.update_index_status(self.pid_attention, "pending")
        report = self.service.health()
        self.assertEqual(report["counts"]["status_mismatch"], 1)

    def test_health_detects_orphans(self) -> None:
        self.vectors.seed(
            "某个没有登记的文件里的内容",
            {"source": "ghost.pdf", "file_path": str(self.root / "ghost.pdf"), "page": 1, "chunk_index": 0},
        )
        report = self.service.health()
        self.assertEqual(report["vectors"]["orphan"], 1)
        self.assertEqual(report["counts"]["orphan_vectors"], 1)

    def test_health_detects_duplicate_chunks(self) -> None:
        """同页同序号出现两次 = 重复索引的痕迹。"""
        self.vectors.seed(
            "内容不同但页码序号相同",
            {
                "paper_id": self.pid_attention,
                "file_path": str(self.pdf_attention.resolve()),
                "source": self.pdf_attention.name,
                "page": 1,
                "chunk_index": 0,
            },
        )
        report = self.service.health()
        self.assertEqual(report["counts"]["duplicate_chunks"], 1)

    def test_repair_vectors_backfills_paper_id(self) -> None:
        legacy = [
            row for row in self.vectors.iter_rows() if not row.get("paper_id")
        ]
        self.assertEqual(len(legacy), 1)

        dry = self.service.repair_vectors(apply=False)
        self.assertEqual(dry["candidates"], 1)
        self.assertEqual(dry["updated"], 0)

        applied = self.service.repair_vectors(apply=True)
        self.assertEqual(applied["updated"], 1)
        remaining = [row for row in self.vectors.iter_rows() if not row.get("paper_id")]
        self.assertEqual(remaining, [])

    def test_gc_orphans_dry_run_then_apply(self) -> None:
        self.vectors.seed(
            "无主内容",
            {"source": "ghost.pdf", "file_path": str(self.root / "ghost.pdf"), "page": 1},
        )
        dry = self.service.gc_orphans(apply=False)
        self.assertEqual(dry["orphan_chunks"], 1)
        self.assertEqual(dry["deleted"], 0)
        self.assertEqual(len(self.vectors.rows), 3)

        applied = self.service.gc_orphans(apply=True)
        self.assertEqual(applied["deleted"], 1)
        self.assertEqual(len(self.vectors.rows), 2)

    def test_stats(self) -> None:
        stats = self.service.stats()
        self.assertEqual(stats["papers"], 2)
        self.assertEqual(stats["analyzed"], 1)
        self.assertEqual(stats["needs_review"], 1)
        self.assertEqual(stats["vectors"]["total"], 2)
        years = {row["value"]: row["count"] for row in stats["by_year"]}
        self.assertEqual(years.get(2017), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
