"""OpenReview 检索客户端（CS 会议投稿系统）。

实测能力与边界（2026-12-08，本机直接请求）
--------------------------------------------
- ``GET /notes/search`` 可用（HTTP 200，~0.5s）；
- ``GET /notes`` 列表端点触发 ``403 ChallengeRequiredError``（反爬验证）；
- ``/notes/search`` 返回中**混有 DBLP 导入记录**（invitation 含 ``DBLP.org/-/Record``），
  这些记录的 ``venue`` 是 DBLP 的，不是 OpenReview 官方接收状态。

因此本客户端：
1. 只用 ``/notes/search``，不假装能用列表端点；
2. 对每条结果标记来源：``openreview_official`` / ``openreview_dblp_import``；
3. **DBLP 导入记录的 venue 不作为会议官方接收信息使用**（填入 ``venue_hint`` 而非
   ``publication``），避免 CCF 判定把 DBLP 的二手 venue 当官方结论；
4. 只保留 ``decision=Accept`` 或明确写有会议名的官方投稿作为``publication``；
5. 反爬触发时抛出明确 ApiError，由 search_service 记为源失败，不静默返回空。

Notes
-----
- API v2 的 ``content`` 是 ``{"value": ...}`` 包装，也兼容裸值；
- 年份优先从 ``venue`` 中的年份提取，其次从 ``cdate`` 提取；
- OpenReview 不提供被引数/OA 判定，相关字段保持 None。
"""

from __future__ import annotations

import re
from typing import Any

from .config import DiscoveryConfig
from .http_client import HttpClient
from .schemas import (
    PAPER_TYPE_CONFERENCE,
    PAPER_TYPE_PREPRINT,
    SOURCE_OPENREVIEW,
    PaperMetadata,
    SearchQuery,
    as_str_list,
    canonical_paper_id,
    collapse_whitespace,
    first_int,
    first_str,
    merge_keywords,
    normalize_doi,
)

API_URL = "https://api2.openreview.net/notes/search"
MAX_PER_PAGE = 50
_YEAR_RE = re.compile(r"(19|20)\d{2}")
_DBLP_MARKER = "dblp.org"


def _content_value(note: dict[str, Any], key: str) -> Any:
    """OpenReview v2 content 是 ``{"value": ...}``；兼容 v1 裸值。"""
    content = note.get("content") or {}
    raw = content.get(key)
    if isinstance(raw, dict):
        return raw.get("value")
    return raw


def _year_from_venue(venue: str) -> int | None:
    match = _YEAR_RE.search(venue or "")
    return int(match.group(0)) if match else None


def _year_from_cdate(cdate: Any) -> int | None:
    value = first_int(cdate)
    if value is None or value <= 1000:
        return None
    import datetime as _dt

    try:
        return _dt.datetime.fromtimestamp(value / 1000, tz=_dt.timezone.utc).year
    except (OverflowError, OSError, ValueError):
        return None


def _invitations(note: dict[str, Any]) -> list[str]:
    value = note.get("invitations") or note.get("invitation") or []
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value if item]


def _record_origin(note: dict[str, Any]) -> tuple[str, bool]:
    """返回 (来源标记, 是否官方接收信息)。"""
    invitations = " ".join(_invitations(note)).lower()
    if _DBLP_MARKER in invitations:
        return "openreview_dblp_import", False
    decision = str(_content_value(note, "decision") or "").lower()
    venue = str(_content_value(note, "venue") or "")
    if "accept" in decision or ("conference" in venue.lower() and _YEAR_RE.search(venue)):
        return "openreview_official", True
    return "openreview_submission", False


class OpenReviewClient:
    """OpenReview 检索客户端。"""

    name = SOURCE_OPENREVIEW

    def __init__(self, config: DiscoveryConfig | None = None) -> None:
        self.config = config or DiscoveryConfig.from_env()
        self.http = HttpClient(
            source=self.name,
            timeout=self.config.timeout_for(self.name),
            max_retries=self.config.http_max_retries,
            backoff_base=self.config.backoff_base,
            backoff_cap=self.config.backoff_cap,
            min_interval=self.config.min_interval_for(self.name),
            max_response_bytes=self.config.max_response_bytes,
            default_headers={"User-Agent": self.config.user_agent(self.name)},
        )

    def search(self, query: SearchQuery, limit: int | None = None) -> list[PaperMetadata]:
        """执行检索。年份过滤在本地做（API 无可靠年份过滤参数）。"""
        target = limit if limit is not None else query.limit
        fetch_size = self._fetch_size(target, query)

        papers: list[PaperMetadata] = []
        # 同一篇常见多条 invitation 记录（DBLP 导入 + 投稿 + 评审），
        # 必须源内去重：DBLP 导入优先保留（venue 信息更完整），
        # 否则 official/submission  whichever 先到就用哪个。
        seen: dict[str, PaperMetadata] = {}
        offset = 0
        for _ in range(max(1, query.max_pages_per_source)):
            params = {
                "term": collapse_whitespace(query.topic),
                "content": "title",
                "limit": min(MAX_PER_PAGE, fetch_size - offset),
            }
            if params["limit"] <= 0:
                break
            # 仅用实测可用的 /notes/search；offset 参数若不被支持则只取第一页
            if offset:
                params["offset"] = offset

            payload = self.http.get_json(API_URL, params)
            notes = payload.get("notes") or [] if isinstance(payload, dict) else []
            for note in notes:
                if not isinstance(note, dict):
                    continue
                paper = self._to_metadata(note)
                if paper is None:
                    continue
                existing = seen.get(paper.paper_id)
                if existing is None:
                    seen[paper.paper_id] = paper
                    papers.append(paper)
                else:
                    # 已有 DBLP 记录时保留（venue 更完整）；新记录是 official 则升级
                    old_origin = existing.source_ids.get("openreview_origin", "")
                    new_origin = paper.source_ids.get("openreview_origin", "")
                    if new_origin == "openreview_official" and old_origin != "openreview_official":
                        papers[papers.index(existing)] = paper
                        seen[paper.paper_id] = paper

            if len(papers) >= fetch_size or not notes:
                break
            offset += len(notes)

        return papers[:fetch_size]

    @staticmethod
    def _fetch_size(target: int, query: SearchQuery) -> int:
        if query.year_from is None and query.year_to is None:
            return min(max(target, 10), MAX_PER_PAGE)
        return min(max(target * 3, 30), MAX_PER_PAGE)

    def _to_metadata(self, note: dict[str, Any]) -> PaperMetadata | None:
        title = collapse_whitespace(_content_value(note, "title") or "")
        if not title:
            return None

        origin, official = _record_origin(note)
        venue = collapse_whitespace(_content_value(note, "venue") or "")
        venue_id = collapse_whitespace(_content_value(note, "venueid") or "")
        decision = collapse_whitespace(_content_value(note, "decision") or "")
        abstract = collapse_whitespace(_content_value(note, "abstract") or "")
        authors = as_str_list(_content_value(note, "authors"))
        if not authors:
            authors = as_str_list(
                [item.get("name") for item in (_content_value(note, "authorids") or []) if isinstance(item, dict)]
            )

        year = _year_from_venue(venue) or _year_from_cdate(note.get("cdate"))
        # 只把官方接收信息写入 publication；DBLP 导入记录降级为 venue_hint
        publication = venue if official and venue else None
        hint_parts = [item for item in (venue if not official else "", venue_id, decision) if item]
        hint = "；".join(hint_parts) or None

        note_id = str(note.get("id") or "")
        forum = str(note.get("forum") or "")
        paper_id = note_id or forum
        if not paper_id:
            return None

        paper_type = PAPER_TYPE_CONFERENCE if official else PAPER_TYPE_PREPRINT
        doi = normalize_doi(_content_value(note, "doi"))

        # origin 标记不能新增字段（会破坏 to_dict/from_dict 兼容），
        # 写进 source_ids 的保留键，下游可读且不影响 paper_id 生成。
        source_ids = {self.name: note_id} if note_id else {}
        source_ids["openreview_origin"] = origin

        return PaperMetadata(
            paper_id=canonical_paper_id(title, year, doi),
            title=title,
            authors=authors,
            abstract=abstract,
            year=year,
            doi=doi,
            arxiv_id=None,
            paper_url=f"https://openreview.net/forum?id={forum or note_id}",
            source=self.name,
            sources=[self.name],
            source_ids=source_ids,
            publication=publication,
            publication_type=paper_type,
            venue_hint=hint,
            keywords=merge_keywords([], as_str_list(_content_value(note, "keywords"))),
            is_open_access=None,
            citation_count=None,
        )


__all__ = ["OpenReviewClient"]
