"""OpenAlex API 客户端。

接口：``https://api.openalex.org/works``（REST/JSON）。

需要特别处理的两点
------------------
1. **摘要是倒排索引**：OpenAlex 不返回摘要原文，而是
   ``abstract_inverted_index = {"token": [位置, ...]}``。
   必须按位置还原成句子，否则摘要为空（下游分析与去重都会受影响）。
2. **会议/期刊类型判定**：OpenAlex 的 ``work.type`` 只有 ``article``，
   无法区分期刊与会议。因此结合 ``primary_location.source.type``：
   ``source.type == "conference"`` 才判为 ``conference-paper``，
   否则 ``article`` 判为 ``journal-article``。这一判断直接影响「论文类型」筛选的准确性。

访问策略：匿名可用（共享每日额度），配置 ``OPENALEX_API_KEY`` 或 ``OPENALEX_MAILTO``
可获得更高额度/进入 polite pool。
"""

from __future__ import annotations

from typing import Any

from .config import DiscoveryConfig
from .http_client import HttpClient
from .schemas import (
    PAPER_TYPE_CONFERENCE,
    PAPER_TYPE_JOURNAL,
    PAPER_TYPE_PREPRINT,
    SOURCE_OPENALEX,
    PaperMetadata,
    SearchQuery,
    as_str_list,
    canonical_paper_id,
    canonical_paper_type,
    collapse_whitespace,
    first_int,
    first_str,
    merge_keywords,
    normalize_doi,
)

API_URL = "https://api.openalex.org/works"

#: 单页最大条数（OpenAlex 上限 200；此处取 50 以控制响应体积，因为不裁剪字段）
MAX_PER_PAGE = 50

#: 规范化类型 → OpenAlex `type` 过滤值。
#: 注意：conference-paper 在 OpenAlex 没有独立 type，用 article 兜底，
#: 真正的会议判定由 `_canonical_type` 基于 source.type 完成。
_TYPE_FILTER_MAP: dict[str, str] = {
    PAPER_TYPE_JOURNAL: "article",
    PAPER_TYPE_CONFERENCE: "article",
    PAPER_TYPE_PREPRINT: "preprint",
    "review": "review",
    "book-chapter": "book-chapter",
    "thesis": "dissertation",
    "dataset": "dataset",
}


def reconstruct_abstract(inverted_index: dict[str, list[int]] | None) -> str:
    """把 OpenAlex 的倒排索引还原为摘要文本。

    >>> reconstruct_abstract({"Deep": [0], "learning": [1]})
    'Deep learning'
    """
    if not inverted_index:
        return ""

    positioned: list[tuple[int, str]] = []
    for token, positions in inverted_index.items():
        if not isinstance(positions, (list, tuple)):
            continue
        for position in positions:
            if isinstance(position, int):
                positioned.append((position, token))

    positioned.sort(key=lambda item: item[0])
    return " ".join(token for _, token in positioned)


class OpenAlexClient:
    """OpenAlex 检索客户端。"""

    name = SOURCE_OPENALEX

    def __init__(self, config: DiscoveryConfig | None = None) -> None:
        self.config = config or DiscoveryConfig.from_env()
        headers = {"User-Agent": self.config.user_agent(self.name)}
        if self.config.openalex_api_key:
            # OpenAlex 通过 Authorization 头或 api_key 参数鉴权，此处用头（不落日志）
            headers["Authorization"] = f"Bearer {self.config.openalex_api_key}"

        self.http = HttpClient(
            source=self.name,
            timeout=self.config.timeout_for(self.name),
            max_retries=self.config.http_max_retries,
            backoff_base=self.config.backoff_base,
            backoff_cap=self.config.backoff_cap,
            min_interval=self.config.min_interval_for(self.name),
            max_response_bytes=self.config.max_response_bytes,
            default_headers=headers,
        )

    # ---------------------------- 公共接口 ---------------------------- #

    def search(self, query: SearchQuery, limit: int | None = None) -> list[PaperMetadata]:
        """执行检索。服务端过滤年份与类型，作者/期刊由上层本地过滤。"""
        target = limit if limit is not None else query.limit
        fetch_size = max(target, 10)

        filters = self._build_filter(query)

        papers: list[PaperMetadata] = []
        page = 1

        for _ in range(max(1, query.max_pages_per_source)):
            per_page = min(MAX_PER_PAGE, max(fetch_size - len(papers), 1))

            payload = self.http.get_json(
                API_URL,
                {
                    "search": collapse_whitespace(query.topic),
                    "filter": filters,
                    "per-page": per_page,
                    "page": page,
                    "mailto": self.config.openalex_mailto,
                },
            )

            results = payload.get("results") or []
            if not results:
                break

            for work in results:
                paper = self._to_metadata(work)
                if paper is not None:
                    papers.append(paper)

            meta = payload.get("meta") or {}
            total = first_int(meta.get("count"))
            if len(papers) >= fetch_size:
                break
            if total is not None and page * per_page >= total:
                break

            page += 1

        return papers

    # ---------------------------- 内部实现 ---------------------------- #

    def _build_filter(self, query: SearchQuery) -> str | None:
        """构造 OpenAlex ``filter`` 表达式（逗号分隔，全部为 AND 语义）。"""
        parts: list[str] = []

        if query.year_from is not None:
            parts.append(f"from_publication_date:{query.year_from}-01-01")
        if query.year_to is not None:
            parts.append(f"to_publication_date:{query.year_to}-12-31")
        if query.paper_type:
            mapped = _TYPE_FILTER_MAP.get(query.paper_type)
            if mapped:
                parts.append(f"type:{mapped}")
        if query.open_access_only:
            parts.append("is_oa:true")
        if query.min_citation_count is not None:
            parts.append(f"cited_by_count:>{max(query.min_citation_count - 1, 0)}")

        return ",".join(parts) if parts else None

    @staticmethod
    def _canonical_type(work: dict[str, Any]) -> str:
        """结合 work.type 与来源 venue 类型判定规范化论文类型。

        OpenAlex 的 ``article`` 同时覆盖期刊论文与会议论文，
        只有 ``primary_location.source.type == "conference"`` 才能判为会议论文。
        """
        work_type = (work.get("type") or "").lower()
        primary = work.get("primary_location") or {}
        source = primary.get("source") or {}
        source_type = (source.get("type") or "").lower()

        if work_type == "preprint" or source_type == "repository":
            return PAPER_TYPE_PREPRINT
        if source_type == "conference":
            return PAPER_TYPE_CONFERENCE
        if work_type == "article":
            return PAPER_TYPE_JOURNAL
        return canonical_paper_type(work_type)

    def _to_metadata(self, work: dict[str, Any]) -> PaperMetadata | None:
        """单条 OpenAlex work → `PaperMetadata`。"""
        title = first_str(work.get("title"), work.get("display_name"))
        if not title:
            return None

        ids = work.get("ids") or {}
        doi = normalize_doi(work.get("doi") or ids.get("doi"))

        authors = []
        for authorship in work.get("authorships") or []:
            name = first_str((authorship.get("author") or {}).get("display_name"))
            if name:
                authors.append(name)

        primary = work.get("primary_location") or {}
        source = primary.get("source") or {}
        best_oa = work.get("best_oa_location") or {}
        open_access = work.get("open_access") or {}

        pdf_url = first_str(best_oa.get("pdf_url"), primary.get("pdf_url"))
        paper_url = first_str(
            primary.get("landing_page_url"),
            (f"https://doi.org/{doi}" if doi else None),
            work.get("id"),
        )

        keywords = []
        for item in work.get("keywords") or []:
            if isinstance(item, dict):
                name = first_str(item.get("display_name"), item.get("keyword"))
                if name:
                    keywords.append(name)
        if not keywords:
            topic = work.get("primary_topic") or {}
            keywords = merge_keywords(
                [first_str((topic.get("field") or {}).get("display_name")) or ""],
                [first_str((topic.get("subfield") or {}).get("display_name")) or ""],
            )
            keywords = [k for k in keywords if k]

        year = first_int(work.get("publication_year"))

        return PaperMetadata(
            paper_id=canonical_paper_id(title, year, doi),
            title=title,
            authors=authors,
            abstract=reconstruct_abstract(work.get("abstract_inverted_index")),
            year=year,
            doi=doi,
            arxiv_id=None,  # arXiv ID 由 __post_init__ 从 arXiv DOI 反推
            source=self.name,
            sources=[self.name],
            source_ids={self.name: str(work.get("id") or "")},
            publication=first_str(source.get("display_name")),
            issn=first_str(source.get("issn_l"), *as_str_list(source.get("issn"))),
            paper_url=paper_url,
            pdf_url=pdf_url,
            pdf_url_source=self.name if pdf_url else None,
            # OpenAlex 在 OA location 上给出许可标识（如 cc-by、cc-by-nc），优先取 best_oa_location
            license=first_str(
                best_oa.get("license"), primary.get("license")
            ),
            is_open_access=(
                bool(open_access.get("is_oa")) if open_access.get("is_oa") is not None else None
            ),
            citation_count=first_int(work.get("cited_by_count")),
            publication_type=self._canonical_type(work),
            keywords=as_str_list(keywords),
        )
