"""文献库管理 API 的 Router 层测试。

只验证 Router 层的契约（信封 / 状态码 / 参数校验 / 路由顺序），业务行为在
``tests/test_library.py`` 已经覆盖。用依赖覆盖注入桩对象，因此**不会**读写
真实论文库或 Chroma。
"""

from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from app.api.dependencies import get_state, require_api_key
from app.api.errors import ApiError, ErrorCode
from app.api.main import create_app
from app.api.schemas import PaperUpdateRequest


class TestMetadataFieldValidation(unittest.TestCase):
    def test_normalizes_valid_identifiers(self) -> None:
        payload = PaperUpdateRequest.model_validate({
            "doi": "https://doi.org/10.1038/NATURE12373",
            "arxiv_id": "https://arxiv.org/abs/2401.12345v2",
            "issn": "0028-0836",
        })
        self.assertEqual(payload.doi, "10.1038/nature12373")
        self.assertEqual(payload.arxiv_id, "2401.12345")
        self.assertEqual(payload.issn, "0028-0836")

    def test_rejects_malformed_identifiers(self) -> None:
        for field, value in (("doi", "not a doi"), ("arxiv_id", "vague id"), ("issn", "1234-5678")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                PaperUpdateRequest.model_validate({field: value})


class _StubApi:
    """记录调用参数的 PaperFlowApi 替身。"""

    def __init__(self) -> None:
        self.updated: tuple[str, dict] | None = None
        self.deleted: tuple[str, bool] | None = None
        self.papers = {
            "P-000000000001": {
                "paper_id": "P-000000000001",
                "title": "Attention Is All You Need",
                "year": 2017,
                "category": "NLP",
            }
        }

    def list_papers(self, **kwargs):  # noqa: ANN003
        return {"items": list(self.papers.values()), "total": 1, "page": 1, "page_size": 20, **kwargs}

    def paper_facets(self):
        return {
            "categories": [{"value": "NLP", "count": 1}],
            "years": [{"value": 2017, "count": 1}],
            "index_status": {"indexed": 1},
        }

    def paper_detail(self, paper_id: str):
        if paper_id not in self.papers:
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        return {"success": True, "paper": self.papers[paper_id], "vector_chunks": 3}

    def update_paper(self, paper_id: str, fields: dict):
        if paper_id not in self.papers:
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        self.updated = (paper_id, fields)
        return {"success": True, "changed": fields, "paper": {**self.papers[paper_id], **fields}}

    def delete_paper(self, paper_id: str, *, delete_file: bool = False):
        if paper_id not in self.papers:
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        self.deleted = (paper_id, delete_file)
        return {"success": True, "paper_id": paper_id, "vectors_removed": 12}


class TestPapersApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = create_app()
        cls.stub = _StubApi()
        cls.app.dependency_overrides[get_state] = lambda: cls.stub
        cls.app.dependency_overrides[require_api_key] = lambda: None
        cls.client = TestClient(cls.app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.app.dependency_overrides.clear()

    def test_facets_route_not_swallowed_by_paper_id(self) -> None:
        """`/papers/facets` 必须先于 `/papers/{paper_id}` 匹配。"""
        response = self.client.get("/api/v1/papers/facets")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["categories"][0]["value"], "NLP")

    def test_update_paper_only_sends_provided_fields(self) -> None:
        response = self.client.put(
            "/api/v1/papers/P-000000000001", json={"title": "新标题", "year": 2018}
        )
        self.assertEqual(response.status_code, 200, response.text)
        paper_id, fields = self.stub.updated  # type: ignore[misc]
        self.assertEqual(paper_id, "P-000000000001")
        # None 字段不进 payload，避免把未编辑的字段清空
        self.assertEqual(fields, {"title": "新标题", "year": 2018})
        self.assertTrue(response.json()["success"])

    def test_update_can_explicitly_clear_year(self) -> None:
        response = self.client.put("/api/v1/papers/P-000000000001", json={"year": None})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.stub.updated[1], {"year": None})

    def test_update_rejects_unknown_field(self) -> None:
        """拼错字段名要 422，而不是静默忽略。"""
        response = self.client.put(
            "/api/v1/papers/P-000000000001", json={"titel": "typo"}
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(response.json()["success"])

    def test_update_missing_paper_returns_404(self) -> None:
        response = self.client.put("/api/v1/papers/P-ffffffffffff", json={"title": "x"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error_code"], ErrorCode.PAPER_NOT_FOUND)

    def test_delete_defaults_to_keep_file(self) -> None:
        response = self.client.delete("/api/v1/papers/P-000000000001")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.stub.deleted, ("P-000000000001", False))

    def test_delete_with_file_flag(self) -> None:
        response = self.client.delete(
            "/api/v1/papers/P-000000000001", params={"delete_file": "true"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stub.deleted, ("P-000000000001", True))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
