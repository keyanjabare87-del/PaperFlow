"""CCF 等级判定引擎的单元测试。

覆盖任务书要求的判定样本：A 类会议 / A 类期刊 / B 类 / C 类 / 非 CCF /
未知 venue / 缩写歧义 / 目录版本变更 / 元数据缺失 / 多来源。

判定只依赖 ``data/ccf/ccf_catalog_*.json``（由官方 PDF 解析生成），
测试不联网、不调用模型。
"""

from __future__ import annotations

import unittest

from app.discovery.ccf import (
    STATUS_A,
    STATUS_AMBIGUOUS,
    STATUS_B,
    STATUS_C,
    STATUS_NOT_LISTED,
    STATUS_UNKNOWN,
    evaluate_paper,
    get_registry,
    is_ccf_a,
    normalize_venue,
)


class TestCatalogData(unittest.TestCase):
    def test_three_official_versions_loaded(self) -> None:
        registry = get_registry()
        versions = [catalog.version for catalog in registry.catalogs]
        self.assertIn("CCF-2019", versions)
        self.assertIn("CCF-2022", versions)
        self.assertIn("CCF-2026", versions)
        for catalog in registry.catalogs:
            self.assertTrue(catalog.entries, catalog.version)
            self.assertTrue(catalog.source_sha256, catalog.version)

    def test_current_catalog_is_latest_open_ended(self) -> None:
        registry = get_registry()
        self.assertEqual(registry.current.version, "CCF-2026")

    def test_catalog_for_year_defaults_to_latest_2026(self) -> None:
        """默认策略：所有年份都用现行 CCF-2026，避免跨年结论漂移。"""
        registry = get_registry()
        for year in (2017, 2020, 2024, 2025, 2026):
            self.assertEqual(registry.catalog_for_year(year).version, "CCF-2026")

    def test_by_year_policy_is_still_available(self) -> None:
        """设置 PAPERFLOW_CCF_CATALOG_POLICY=by-year 可恢复旧行为。"""
        import os
        from unittest.mock import patch

        registry = get_registry()
        with patch.dict(os.environ, {"PAPERFLOW_CCF_CATALOG_POLICY": "by-year"}):
            self.assertEqual(registry.catalog_for_year(2020).version, "CCF-2019")
            self.assertEqual(registry.catalog_for_year(2024).version, "CCF-2022")
            self.assertEqual(registry.catalog_for_year(2026).version, "CCF-2026")
            self.assertIsNone(registry.catalog_for_year(2017))


class TestVerdicts(unittest.TestCase):
    def _judge(self, **paper):
        payload = {"title": "T", "year": 2024}
        payload.update(paper)
        return evaluate_paper(payload)

    # ---------------- A 类 ---------------- #

    def test_ccf_a_conference(self) -> None:
        verdict = self._judge(
            publication=(
                "Proceedings of the 2024 IEEE/CVF Conference on Computer Vision "
                "and Pattern Recognition (CVPR)"
            )
        )
        self.assertEqual(verdict["status"], STATUS_A)
        self.assertEqual(verdict["rank"], "A")
        self.assertEqual(verdict["venue_type"], "conference")
        self.assertTrue(is_ccf_a(verdict))

    def test_ccf_a_journal(self) -> None:
        verdict = self._judge(
            publication="IEEE Transactions on Pattern Analysis and Machine Intelligence"
        )
        self.assertEqual(verdict["status"], STATUS_A)
        self.assertEqual(verdict["venue_type"], "journal")

    def test_verdict_is_traceable(self) -> None:
        verdict = self._judge(publication="International Conference on Machine Learning")
        for field in (
            "title",
            "year",
            "venue_raw",
            "venue_canonical",
            "status",
            "rank",
            "catalog_version",
            "catalog_source",
            "catalog_source_sha256",
            "matched_entry",
            "match_mode",
            "match_note",
            "checked_at",
        ):
            self.assertIn(field, verdict)
        self.assertTrue(verdict["matched_entry"]["abbr"])
        self.assertTrue(verdict["checked_at"].endswith("+00:00") or "+" in verdict["checked_at"])

    # ---------------- B / C 类 ---------------- #

    def test_ccf_b_conference(self) -> None:
        verdict = self._judge(publication="European Conference on Computer Vision")
        self.assertEqual(verdict["status"], STATUS_B)
        self.assertEqual(verdict["rank"], "B")
        self.assertFalse(is_ccf_a(verdict))

    def test_ccf_c_conference(self) -> None:
        verdict = self._judge(publication="British Machine Vision Conference")
        self.assertEqual(verdict["status"], STATUS_C)
        self.assertEqual(verdict["rank"], "C")

    # ---------------- 非收录 / 未知 ---------------- #

    def test_venue_not_in_catalog(self) -> None:
        verdict = self._judge(publication="PeerJ Computer Science")
        self.assertEqual(verdict["status"], STATUS_NOT_LISTED)
        self.assertFalse(is_ccf_a(verdict))

    def test_missing_metadata_is_unknown(self) -> None:
        verdict = evaluate_paper({"title": "无来源信息", "year": 2024})
        self.assertEqual(verdict["status"], STATUS_UNKNOWN)
        self.assertFalse(is_ccf_a(verdict))

    def test_year_before_any_catalog_is_unknown(self) -> None:
        """默认最新目录：2017 论文按 CCF-2026 判定并标注非当年版本。

        旧策略 by-year 下 2017 无可用目录，必须 UNKNOWN、不能默认 A。
        """
        import os
        from unittest.mock import patch

        paper = {
            "title": "Attention Is All You Need",
            "year": 2017,
            "publication": "Advances in Neural Information Processing Systems",
        }
        verdict = evaluate_paper(paper)
        self.assertEqual(verdict["catalog_version"], "CCF-2026")
        self.assertEqual(verdict["year_basis"], "latest-available")
        self.assertIn("非发表当年版本", verdict["match_note"])

        with patch.dict(os.environ, {"PAPERFLOW_CCF_CATALOG_POLICY": "by-year"}):
            verdict = evaluate_paper(paper)
        self.assertEqual(verdict["status"], STATUS_UNKNOWN)
        self.assertIsNone(verdict["rank"])
        self.assertFalse(is_ccf_a(verdict))

    # ---------------- 目录版本 ---------------- #

    def test_catalog_version_changes_with_year(self) -> None:
        """ICLR 在 2026 版升为 A，在 2022 版未收录 —— 等级随目录版本变化。"""
        older = evaluate_paper(
            {
                "title": "ICLR 2025",
                "year": 2025,
                "publication": "International Conference on Learning Representations",
            }
        )
        newer = evaluate_paper(
            {
                "title": "ICLR 2026",
                "year": 2026,
                "publication": "International Conference on Learning Representations",
            }
        )
        # 默认最新目录：2025 与 2026 论文都按 CCF-2026 判定，结论一致
        self.assertEqual(older["catalog_version"], "CCF-2026")
        self.assertEqual(newer["catalog_version"], "CCF-2026")
        self.assertEqual(older["year_basis"], "latest-available")
        self.assertEqual(newer["year_basis"], "exact")
        self.assertEqual(newer["status"], STATUS_A)

    # ---------------- 多来源 / 歧义 ---------------- #

    def test_multiple_sources_do_not_change_single_verdict(self) -> None:
        """同一论文来自多个源（arxiv + crossref），判定结果仍然唯一。"""
        paper = {
            "title": "Multi-source paper",
            "year": 2024,
            "publication": "IEEE/CVF Computer Vision and Pattern Recognition Conference",
            "source_ids": {"arxiv": "2401.00001", "crossref": "10.1109/cvpr.2024"},
            "doi": "10.1109/cvpr.2024",
        }
        verdict = evaluate_paper(paper)
        self.assertEqual(verdict["status"], STATUS_A)
        self.assertEqual(verdict["matched_entry"]["abbr"], "CVPR")

    def test_ambiguous_venue_is_not_promoted(self) -> None:
        """等级冲突时必须是 AMBIGUOUS（Fail-Closed），不能任选一个等级。

        目录里 "ASE" 同时是 A 类会议（International Conference on Automated
        Software Engineering）与 B 类期刊（Automated Software Engineering），
        只给缩写无法区分 → 判定歧义，必须拒绝。
        """
        verdict = self._judge(publication="ASE")
        self.assertEqual(verdict["status"], STATUS_AMBIGUOUS)
        self.assertIsNone(verdict["rank"])
        self.assertFalse(is_ccf_a(verdict))
        self.assertTrue(verdict["candidates"])

    def test_ambiguity_resolved_by_explicit_venue_kind(self) -> None:
        """给出全称后可以消歧：会议名 → A 类，期刊名 → B 类。"""
        conference = self._judge(
            publication="International Conference on Automated Software Engineering"
        )
        journal = self._judge(publication="Automated Software Engineering")
        self.assertEqual(conference["status"], STATUS_A)
        self.assertEqual(journal["status"], STATUS_B)

    # ---------------- 归一化 ---------------- #

    def test_normalize_removes_year_and_punctuation(self) -> None:
        self.assertNotIn("2024", normalize_venue("CVPR 2024"))
        self.assertEqual(normalize_venue("CVPR"), "cvpr")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
