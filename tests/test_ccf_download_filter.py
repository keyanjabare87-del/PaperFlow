"""CCF-A Only 严格下载模式的 Fail-Closed 测试。

覆盖任务书要求：
- 只有已验证 A 类进入下载任务；
- 未知等级 / B / C / 非收录 / 歧义 一律禁止下载；
- 下载前再次校验（提交时判定 + 执行时复核）；
- 下载队列里保留过滤原因；
- 不允许"模型猜测等级后放行"。

这些测试不联网、不下载，只验证过滤与拒绝逻辑。
"""

from __future__ import annotations

import unittest
from typing import Any

from app.api.errors import ApiError, ErrorCode
from app.api.services.api_service import PaperFlowApi


class _FakePaper:
    """最小 PaperMetadata 替身。"""

    def __init__(self, paper_id: str, title: str, publication: str, year: int, sources: list[str] | None = None) -> None:
        self.paper_id = paper_id
        self.title = title
        self.publication = publication
        self.year = year
        self.sources = sources or ["openalex"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "paper_id": self.paper_id,
            "title": self.title,
            "publication": self.publication,
            "year": self.year,
            "sources": self.sources,
        }


class _FakeStore:
    def __init__(self, papers: list[_FakePaper]) -> None:
        self._papers = papers

    def load_papers(self, run_id: str):  # noqa: ANN201
        return list(self._papers)

    def list_runs(self):  # noqa: ANN201
        return [{"run_id": "run-1"}]


class _FakeSearchService:
    def __init__(self, papers: list[_FakePaper]) -> None:
        self.store = _FakeStore(papers)


class _FakeTaskManager:
    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []

    def submit(self, kind: str, params: dict[str, Any], runner: Any = None, **_: Any):
        self.submitted.append({"kind": kind, "params": params})
        return {"task_id": "task-test", "status": "pending", "kind": kind}


def _make_api(papers: list[_FakePaper]) -> PaperFlowApi:
    """构造只含下载链路所需属性的轻量 API 实例（不初始化任何外部依赖）。"""
    api = PaperFlowApi.__new__(PaperFlowApi)
    api.search_service = _FakeSearchService(papers)
    api.task_manager = _FakeTaskManager()
    return api


def _paper(pid: str, venue: str, year: int = 2024, title: str = "T") -> _FakePaper:
    return _FakePaper(pid, title, venue, year)


class TestSearchFilter(unittest.TestCase):
    def test_only_ccf_a_survives_filter(self) -> None:
        papers = [
            {"paper_id": "C-1", "title": "A", "publication": "CVPR", "sources": ["crossref"], "ccf": {"status": "CCF-B", "catalog_version": "stale"}},
            {"paper_id": "C-2", "title": "B", "publication": "European Conference on Computer Vision", "sources": ["openalex"]},
            {"paper_id": "C-3", "title": "C", "publication": "British Machine Vision Conference", "sources": ["semantic_scholar"]},
            {"paper_id": "C-4", "title": "U", "publication": "arXiv preprint", "sources": ["arxiv"]},
            {"paper_id": "C-5", "title": "N", "publication": "Unlisted Conference", "sources": ["crossref"]},
            {"paper_id": "C-6", "title": "X", "publication": "", "sources": ["openalex"]},
        ]
        kept, stats = PaperFlowApi._filter_by_ccf(papers, "A")
        self.assertEqual([item["paper_id"] for item in kept], ["C-1"])
        self.assertEqual(stats["passed"], 1)
        self.assertEqual(stats["excluded_total"], 5)
        # arXiv journal_ref is author supplied and not strict venue evidence.
        # It and the missing publication remain UNKNOWN; an explicitly
        # unlisted venue remains NOT_LISTED.
        self.assertEqual(stats["excluded"]["UNKNOWN"], 2)
        self.assertEqual(stats["excluded"]["NOT_LISTED"], 1)
        self.assertEqual(kept[0]["ccf"]["catalog_version"], "CCF-2026")

    def test_filter_without_verdict_keeps_nothing(self) -> None:
        """没有判定结果的候选必须被排除（不能默认放行）。"""
        kept, stats = PaperFlowApi._filter_by_ccf([{"paper_id": "C-1"}], "A")
        self.assertEqual(kept, [])
        self.assertEqual(stats["excluded"]["UNKNOWN"], 1)


class TestDownloadFailClosed(unittest.TestCase):
    def test_strict_mode_rejects_non_a_candidates(self) -> None:
        papers = [
            _paper("C-1", "European Conference on Computer Vision"),  # B
            _paper("C-2", "British Machine Vision Conference"),  # C
            _paper("C-3", "arXiv preprint"),  # 未知
        ]
        api = _make_api(papers)
        with self.assertRaises(ApiError) as ctx:
            api.submit_download(["C-1", "C-2", "C-3"], "run-1", ccf_only=True)
        self.assertEqual(ctx.exception.code, ErrorCode.CCF_FILTER_REJECTED)
        # 任务不应被创建
        self.assertEqual(api.task_manager.submitted, [])

    def test_strict_mode_keeps_only_verified_a(self) -> None:
        papers = [
            _paper("C-1", "CVPR"),
            _paper("C-2", "European Conference on Computer Vision"),
            _paper("C-3", "arXiv preprint"),
        ]
        api = _make_api(papers)
        result = api.submit_download(["C-1", "C-2", "C-3"], "run-1", ccf_only=True)
        self.assertEqual(result["task_id"], "task-test")
        params = api.task_manager.submitted[0]["params"]
        self.assertEqual(params["paper_ids"], ["C-1"])
        self.assertEqual(params["ccf_only"], True)
        # 过滤原因必须留在任务里
        rejected = {item["paper_id"]: item for item in params["ccf_rejected"]}
        self.assertIn("C-2", rejected)
        self.assertIn("C-3", rejected)
        self.assertEqual(rejected["C-2"]["status"], "CCF-B")
        self.assertEqual(rejected["C-3"]["status"], "NOT_LISTED")
        self.assertTrue(rejected["C-2"]["reason"])

    def test_strict_mode_rejects_fuzzy_text_even_when_catalog_guess_is_a(self) -> None:
        paper = _paper("C-fuzzy", "The CVPR dataset was used in the experiments")
        verdict = PaperFlowApi._evaluate_candidate(paper, strict=True)
        self.assertFalse(verdict["strict_eligible"])
        self.assertEqual(verdict["status"], "CCF-A")
        self.assertIn("精确匹配", verdict["strict_rejection_reason"])

    def test_strict_mode_rejects_arxiv_comment_or_llm_extracted_venue(self) -> None:
        paper = {**_paper("C-llm", "CVPR").to_dict(), "venue_source": "llm_extracted"}
        verdict = PaperFlowApi._evaluate_candidate(paper, strict=True)
        self.assertFalse(verdict["strict_eligible"])
        self.assertIn("LLM 抽取", verdict["strict_rejection_reason"])

    def test_non_strict_mode_keeps_everything(self) -> None:
        papers = [
            _paper("C-1", "British Machine Vision Conference"),
            _paper("C-2", "arXiv preprint"),
        ]
        api = _make_api(papers)
        api.submit_download(["C-1", "C-2"], "run-1", ccf_only=False)
        params = api.task_manager.submitted[0]["params"]
        self.assertEqual(params["paper_ids"], ["C-1", "C-2"])
        self.assertEqual(params["ccf_rejected"], [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
