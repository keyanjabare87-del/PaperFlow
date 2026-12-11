"""SCI 分区（JCR + 中科院）判定与 API 测试。

全部使用项目内入库目录 ``resources/sci/``，不联网、不调用模型。
测试要点：ISSN 优先、会议论文不误判、多类别不算歧义、年份越界 Fail-Closed、
老库自动补齐期刊元数据列、API 端点返回双体系证据。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.discovery.sci import (
    describe_registry,
    evaluate_paper,
    extract_issn_candidates,
    infer_venue_from_text,
    is_sci_q1,
    normalize_issn,
)
from data.database.paper_registry import PaperRegistry

RESOURCE_DIR = Path(__file__).resolve().parents[1] / "resources" / "sci"


class TestCatalog(unittest.TestCase):
    def test_catalog_is_available_with_provenance(self) -> None:
        info = describe_registry()
        self.assertTrue(info["available"])
        self.assertEqual(info["catalog_version"], "SCI-2025")
        self.assertEqual(info["entry_counts"]["jcr"], 22643)
        self.assertEqual(info["entry_counts"]["cas"], 21772)

        meta_path = RESOURCE_DIR / "sci_catalog_2025.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        for system in ("jcr", "cas"):
            source = RESOURCE_DIR / meta["systems"][system]["source_file"]
            self.assertTrue(source.exists(), source)
            self.assertGreater(source.stat().st_size, 1_000_000)

    def test_issn_normalization(self) -> None:
        self.assertEqual(normalize_issn("0028-0836"), "00280836")
        self.assertEqual(normalize_issn("1476-4687"), "14764687")
        self.assertEqual(normalize_issn(""), "")

    def test_extract_issn_from_fields_and_venue(self) -> None:
        paper = {"issn": "0028-0836", "publication": "NATURE (1476-4687)"}
        self.assertEqual(extract_issn_candidates(paper), ["00280836", "14764687"])


class TestVenueInference(unittest.TestCase):
    def test_infers_real_journal_name(self) -> None:
        text = "Published in IEEE Transactions on Pattern Analysis and Machine Intelligence, 2025"
        self.assertIn("PATTERN ANALYSIS", infer_venue_from_text(text))

    def test_does_not_infer_common_abstract_words(self) -> None:
        """摘要里的 "cognitive science" / "machine translation" 不是刊名。"""
        text = "Cognitive science remains under-explored; machine translation tasks improve."
        self.assertEqual(infer_venue_from_text(text), "")

    def test_year_removal_does_not_create_short_journal(self) -> None:
        """normalize_venue 删年份后 2 词短语不能退化成单个词命中 ANALYSIS。"""
        self.assertEqual(infer_venue_from_text("Analysis, 2025 is discussed."), "")


class TestEvaluation(unittest.TestCase):
    def test_issn_match_gives_jcr_q1_and_cas_1(self) -> None:
        verdict = evaluate_paper(
            {"title": "Test", "year": 2025, "publication": "NATURE", "issn": "0028-0836"}
        )
        self.assertEqual(verdict["jcr"]["status"], "Q1")
        self.assertEqual(verdict["jcr"]["match_mode"], "issn")
        self.assertEqual(verdict["cas"]["quartile"], 1)
        self.assertTrue(verdict["jcr"]["source_file_sha256"])
        self.assertTrue(is_sci_q1(verdict, "jcr"))
        self.assertTrue(is_sci_q1(verdict, "cas"))

    def test_name_exact_match(self) -> None:
        verdict = evaluate_paper(
            {
                "title": "Test",
                "year": 2025,
                "publication": "IEEE Transactions on Pattern Analysis and Machine Intelligence",
            }
        )
        self.assertEqual(verdict["jcr"]["match_mode"], "name_exact")
        self.assertEqual(verdict["jcr"]["quartile"], "Q1")
        self.assertEqual(verdict["cas"]["quartile"], 1)

    def test_multi_category_journal_is_not_ambiguous(self) -> None:
        """2D Materials 在 JCR 有 Q2/Q3/Q2 三个类别：同一期刊不算歧义。"""
        verdict = evaluate_paper({"title": "Test", "year": 2025, "publication": "2D Materials"})
        self.assertEqual(verdict["jcr"]["status"], "Q2")
        self.assertNotEqual(verdict["jcr"]["status"], "AMBIGUOUS")
        categories = verdict["jcr"]["evidence"]["entry"]["jcr_categories"]
        self.assertGreaterEqual(len(categories), 2)
        # 中科院结论可与 JCR 不同（这里是 3 区）
        self.assertEqual(verdict["cas"]["quartile"], 3)

    def test_conference_is_not_listed(self) -> None:
        """会议论文不适用期刊分区，不能误命中同名期刊（INFORMATION SYSTEMS）。"""
        verdict = evaluate_paper(
            {
                "title": "Attention Is All You Need",
                "year": 2017,
                "publication": "Advances in Neural Information Processing Systems",
            }
        )
        self.assertEqual(verdict["jcr"]["status"], "NOT_LISTED")
        self.assertEqual(verdict["cas"]["status"], "NOT_LISTED")
        self.assertIsNone(verdict["jcr"]["quartile"])

    def test_unknown_journal_is_not_listed(self) -> None:
        verdict = evaluate_paper(
            {"title": "X", "year": 2025, "publication": "Journal of Nonexistent Studies 12345"}
        )
        self.assertEqual(verdict["jcr"]["status"], "NOT_LISTED")
        self.assertEqual(verdict["cas"]["status"], "NOT_LISTED")

    def test_one_year_lag_uses_latest_catalog_with_explicit_note(self) -> None:
        verdict = evaluate_paper({"title": "X", "year": 2026, "publication": "NATURE"})
        self.assertEqual(verdict["year_basis"], "latest-available-lag")
        self.assertEqual(verdict["jcr"]["quartile"], "Q1")
        self.assertIn("非发表当年的分区", verdict["year_note"])

    def test_too_future_year_is_unknown(self) -> None:
        verdict = evaluate_paper({"title": "X", "year": 2030, "publication": "NATURE"})
        self.assertEqual(verdict["year_basis"], "no-catalog")
        self.assertEqual(verdict["jcr"]["status"], "UNKNOWN")
        self.assertEqual(verdict["cas"]["status"], "UNKNOWN")

    def test_missing_metadata_is_unknown_not_not_listed(self) -> None:
        verdict = evaluate_paper({"title": "X", "year": 2025})
        self.assertEqual(verdict["jcr"]["status"], "UNKNOWN")
        self.assertEqual(verdict["cas"]["status"], "UNKNOWN")


class TestRegistryColumns(unittest.TestCase):
    def test_old_database_gets_ranking_columns(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "legacy.sqlite"
            # 模拟老库：只有旧列
            conn = sqlite3.connect(db)
            conn.execute(
                """CREATE TABLE papers (
                    paper_id TEXT PRIMARY KEY, title TEXT, authors TEXT, year INTEGER,
                    abstract TEXT, keywords TEXT, category TEXT, file_path TEXT,
                    file_hash TEXT UNIQUE, total_pages INTEGER, index_status TEXT,
                    created_at TEXT, updated_at TEXT)"""
            )
            conn.commit()
            conn.close()

            registry = PaperRegistry(db)
            columns = {
                row[1] for row in sqlite3.connect(db).execute("PRAGMA table_info(papers)")
            }
            self.assertTrue({"publication", "issn", "eissn"} <= columns)

            pdf = Path(tmp) / "a.pdf"
            pdf.write_bytes(b"%PDF-1.7 test")
            result = registry.register_paper(
                title="A",
                file_path=str(pdf),
                publication="NATURE",
                issn="0028-0836",
            )
            self.assertTrue(result["success"])
            self.assertEqual(registry.get_paper(result["paper"]["paper_id"])["publication"], "NATURE")


class TestApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(create_app())
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)

    def test_catalog_endpoint(self) -> None:
        response = self.client.get("/api/v1/sci/catalog")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["catalog_version"], "SCI-2025")
        self.assertEqual(data["entry_counts"]["jcr"], 22643)

    def test_check_endpoint(self) -> None:
        response = self.client.post(
            "/api/v1/sci/check",
            json={
                "items": [
                    {"venue": "NATURE", "issn": "0028-0836", "year": 2025},
                    {"venue": "2D Materials", "year": 2025},
                    {"venue": "NeurIPS", "year": 2017},
                ]
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["results"][0]["jcr"]["quartile"], "Q1")
        self.assertEqual(data["results"][1]["jcr"]["quartile"], "Q2")
        self.assertEqual(data["results"][2]["jcr"]["status"], "NOT_LISTED")

    def test_paper_endpoint_includes_both_systems(self) -> None:
        papers = self.client.get("/api/v1/papers?page_size=1").json()["data"]["items"]
        if not papers:
            self.skipTest("文献库为空")
        paper_id = papers[0]["paper_id"]
        response = self.client.get(f"/api/v1/sci/paper/{paper_id}")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertIn("ccf", data)
        self.assertIn("jcr", data["sci"])
        self.assertIn("cas", data["sci"])

    def test_list_includes_ranking(self) -> None:
        response = self.client.get("/api/v1/papers?page_size=1")
        self.assertEqual(response.status_code, 200)
        items = response.json()["data"]["items"]
        if items:
            self.assertIn("ranking", items[0])
            self.assertIn("ccf", items[0]["ranking"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
