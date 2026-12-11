"""向量库路径与健康探活测试。

覆盖 2026-12-06 的根因：Chroma 1.5.x 的 HNSW 段在非 ASCII 路径下无法加载。
同一份数据放在 ``D:/pf-ascii-test`` 正常，放在 ``D:/学习/...`` 报
``Error loading hnsw index``。因此路径解析必须保证 ASCII，且 /health 要真探活。
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.paths import is_ascii_path, resolve_chroma_dir


class TestChromaPath:
    def test_ascii_detection(self) -> None:
        assert is_ascii_path("D:/PaperFlow/data/chroma")
        assert not is_ascii_path("D:/学习/PapperFlow/data/chroma")

    def test_env_override_wins(self, tmp_path: Path) -> None:
        target = tmp_path / "custom-chroma"
        with patch.dict(os.environ, {"PAPERFLOW_CHROMA_DIR": str(target)}):
            assert resolve_chroma_dir() == target.resolve()

    def test_non_ascii_project_falls_back_to_localappdata(self, tmp_path: Path) -> None:
        """项目路径含中文时，默认目录必须换成 ASCII 位置。"""
        fake_root = tmp_path / "学习" / "PaperFlow"
        fake_root.mkdir(parents=True)
        with (
            patch("app.core.paths.PROJECT_ROOT", fake_root),
            patch.dict(os.environ, {"PAPERFLOW_CHROMA_DIR": "", "LOCALAPPDATA": str(tmp_path / "AppData")}),
        ):
            resolved = resolve_chroma_dir()
        assert is_ascii_path(resolved)
        assert "PaperFlow" in str(resolved)
        assert "学习" not in str(resolved)

    def test_ascii_project_keeps_default(self, tmp_path: Path) -> None:
        fake_root = tmp_path / "PaperFlow"
        fake_root.mkdir(parents=True)
        with (
            patch("app.core.paths.PROJECT_ROOT", fake_root),
            patch.dict(os.environ, {"PAPERFLOW_CHROMA_DIR": ""}),
        ):
            assert resolve_chroma_dir() == fake_root / "data" / "chroma"


class TestScopedSearch:
    """指定论文检索必须在向量库层过滤，而不是取完全库 top-k 再筛。"""

    def test_search_passes_paper_filter_to_store(self) -> None:
        from app.library.vector_index import ChromaVectorIndex

        captured: dict = {}

        class _FakeStore:
            def similarity_search_with_relevance_scores(self, query, k, filter=None):  # noqa: A002
                captured["filter"] = filter
                captured["k"] = k
                return []

        index = ChromaVectorIndex.__new__(ChromaVectorIndex)
        index._store = _FakeStore()  # type: ignore[attr-defined]
        index.search("q", k=5, paper_ids=["P-1", "P-2"])
        assert captured["filter"] == {"paper_id": {"$in": ["P-1", "P-2"]}}

    def test_search_without_scope_has_no_filter(self) -> None:
        from app.library.vector_index import ChromaVectorIndex

        captured: dict = {}

        class _FakeStore:
            def similarity_search_with_relevance_scores(self, query, k, filter=None):  # noqa: A002
                captured["filter"] = filter
                return []

        index = ChromaVectorIndex.__new__(ChromaVectorIndex)
        index._store = _FakeStore()  # type: ignore[attr-defined]
        index.search("q", k=5)
        assert captured["filter"] is None


class TestHealthVectorProbe:
    def test_health_reports_vector_store(self) -> None:
        from fastapi.testclient import TestClient

        from app.api.main import create_app

        with TestClient(create_app()) as client:
            data = client.get("/api/v1/health").json()["data"]
        assert "vector_store" in data
        assert data["vector_store"]["status"] in ("ok", "error")
        if data["vector_store"]["status"] == "ok":
            assert isinstance(data["vector_store"]["count"], int)
