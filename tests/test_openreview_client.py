"""OpenReview 客户端单元测试：全部用模拟响应，不访问网络。

重点验证实测发现的三个边界：
1. DBLP 导入记录不冒充会议官方接收信息；
2. 同一论文多条 invitation 记录需去重；
3. 反爬 403 必须抛错，不能静默返回空结果。
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from app.discovery.http_client import ApiError
from app.discovery.openreview_client import (
    OpenReviewClient,
    _content_value,
    _record_origin,
    _year_from_venue,
)
from app.discovery.schemas import SearchQuery


def _note(note_id: str, title: str, *, origin: str = "submission", year: int = 2024) -> dict:
    content = {
        "title": {"value": title},
        "abstract": {"value": "abstract text"},
        "authors": {"value": ["Alice", "Bob"]},
        "venue": {"value": f"ICLR {year}" if origin == "official" else f"CoRR {year}"},
    }
    invitations = {
        "submission": ["ICLR.cc/2024/Conference/Submission"],
        "dblp": ["DBLP.org/-/Record", "DBLP.org/-/Edit"],
        "official": ["ICLR.cc/2024/Conference/-/Accept"],
    }[origin]
    if origin == "official":
        content["decision"] = {"value": "Accept (Oral)"}
    return {
        "id": note_id,
        "forum": note_id,
        "cdate": 1704067200000 + (year - 2024) * 31536000000,
        "content": content,
        "invitations": invitations,
    }


def _client_with(notes: list[dict]) -> OpenReviewClient:
    client = OpenReviewClient()
    client.http.get_json = lambda url, params=None: {"notes": notes, "count": len(notes)}  # type: ignore[method-assign]
    return client


class TestHelpers:
    def test_content_value_v2_and_v1(self) -> None:
        assert _content_value({"content": {"title": {"value": "A"}}}, "title") == "A"
        assert _content_value({"content": {"title": "B"}}, "title") == "B"

    def test_year_from_venue(self) -> None:
        assert _year_from_venue("NeurIPS 2023") == 2023
        assert _year_from_venue("no year") is None

    @pytest.mark.parametrize(
        "origin, expected, official",
        [
            ("dblp", "openreview_dblp_import", False),
            ("official", "openreview_official", True),
            ("submission", "openreview_submission", False),
        ],
    )
    def test_record_origin(self, origin: str, expected: str, official: bool) -> None:
        tag, is_official = _record_origin(_note("x", "T", origin=origin))
        assert (tag, is_official) == (expected, official)


class TestSearch:
    def test_dblp_import_not_treated_as_publication(self) -> None:
        client = _client_with([_note("N1", "DBLP paper", origin="dblp")])
        papers = client.search(SearchQuery(topic="x", limit=5))
        assert len(papers) == 1
        assert papers[0].publication is None
        assert papers[0].source_ids["openreview_origin"] == "openreview_dblp_import"
        assert "CoRR" in (papers[0].venue_hint or "")

    def test_official_accept_becomes_publication(self) -> None:
        client = _client_with([_note("N2", "Official paper", origin="official")])
        papers = client.search(SearchQuery(topic="x", limit=5))
        assert len(papers) == 1
        assert papers[0].publication == "ICLR 2024"
        assert papers[0].source_ids["openreview_origin"] == "openreview_official"

    def test_duplicate_invitations_deduplicated(self) -> None:
        client = _client_with([
            _note("N3", "Same title", origin="dblp"),
            _note("N3", "Same title", origin="submission"),
        ])
        papers = client.search(SearchQuery(topic="x", limit=5))
        assert len(papers) == 1
        assert len({p.paper_id for p in papers}) == 1

    def test_years_parsed_for_upstream_filtering(self) -> None:
        """年份由 search_service 统一过滤；客户端只需正确解析年份。"""
        notes = [
            _note("N4", "Old", origin="submission", year=2020),
            _note("N5", "New", origin="submission", year=2024),
        ]
        client = _client_with(notes)
        papers = client.search(SearchQuery(topic="x", year_from=2023, limit=5))
        assert {p.title: p.year for p in papers} == {"Old": 2020, "New": 2024}

    def test_network_failure_surfaces_as_error(self) -> None:
        """反爬/超时必须抛错由 search_service 记为源失败，不静默返回空。"""
        client = OpenReviewClient()

        def boom(url, params=None):  # noqa: ANN001, ANN003
            raise ApiError("openreview", "rate_limit", "ChallengeRequiredError")

        client.http.get_json = boom  # type: ignore[method-assign]
        with pytest.raises(ApiError):
            client.search(SearchQuery(topic="x", limit=5))
