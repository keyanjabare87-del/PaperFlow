"""Semantic Scholar Graph API 客户端。

接口：``https://api.semanticscholar.org/graph/v1/paper/search``。

关键约束（实测与文档一致）
--------------------------
- **无 API Key 时极易 429**：匿名请求共用一个全局池，本机实测匿名请求直接返回 429。
  因此本客户端在无 Key 时自动放慢请求间隔（见 ``config.min_interval_for``），
  并在失败时给出明确、可操作的错误提示，而不是静默返回空结果。
- **参数保守化**：仅使用文档明确支持的参数（``query`` / ``fields`` / ``limit`` / ``offset`` /
  ``year`` / ``publicationTypes`` / ``minCitationCount``）。
  - ``year`` 仅在起止年份**同时给出**时下发，否则完全本地过滤，避免开放式区间写法被拒。
  - ``openAccessPdf`` 这类「空值开关」不下发，改为本地按 ``isOpenAccess`` 过滤，
    避免 ``_clean_params`` 丢弃空值导致语义变化。
- ``fieldsOfStudy`` 是学科领域（Computer Science 等），**不是论文关键词**，
  在 ``keywords`` 中的口径与 OpenAlex 不同，已在字段注释中说明。
"""

from __future__ import annotations

from typing import Any

from .config import DiscoveryConfig
from .http_client import HttpClient
from .schemas import (
    PAPER_TYPE_BOOK_CHAPTER,
    PAPER_TYPE_CONFERENCE,
    PAPER_TYPE_DATASET,
    PAPER_TYPE_JOURNAL,
    PAPER_TYPE_PREPRINT,
    SOURCE_SEMANTIC_SCHOLAR,
    PaperMetadata,
    SearchQuery,
    as_str_list,
    canonical_paper_id,
    canonical_paper_type,
    collapse_whitespace,
    first_int,
    first_str,
    normalize_doi,
)

API_URL = "https://api.semanticscholar.org/graph/v1/paper/search"

#: 单页上限（S2 允许 100）
MAX_PER_PAGE = 100

#: S2 检索接口的 offset 上限（超过会被拒绝）
MAX_OFFSET = 1000

#: 请求字段：一次性取全，避免多次请求补字段
FIELDS = ",".join(
    [
        "paperId",
        "title",
        "abstract",
        "year",
        "publicationDate",
        "authors",
        "externalIds",
        "url",
        "openAccessPdf",
        "citationCount",
        "publicationTypes",
        "venue",
        "publicationVenue",
        "journal",
        "fieldsOfStudy",
        "isOpenAccess",
    ]
)

#: 规范化类型 → S2 `publicationTypes` 值（多值用逗号分隔，OR 语义）
_TYPE_FILTER_MAP: dict[str, str] = {
    PAPER_TYPE_JOURNAL: "JournalArticle,MagazineArticle",
    PAPER_TYPE_CONFERENCE: "Conference",
    PAPER_TYPE_PREPRINT: "Preprint",
    "review": "Review,MetaAnalysis",
    PAPER_TYPE_BOOK_CHAPTER: "BookSection",
    PAPER_TYPE_DATASET: "Dataset",
}


class SemanticScholarClient:
    """Semantic Scholar 检索客户端。"""

    name = SOURCE_SEMANTIC_SCHOLAR

    def __init__(self, config: DiscoveryConfig | None = None) -> None:
        self.config = config or DiscoveryConfig.from_env()

        headers = {"User-Agent": self.config.user_agent(self.name)}
        if self.config.s2_api_key:
            headers["x-api-key"] = self.config.s2_api_key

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

    @property
    def anonymous(self) -> bool:
        """是否处于无 Key 的匿名模式（上层据此提示用户）。"""
        return not self.config.s2_api_key

    # ---------------------------- 公共接口 ---------------------------- #

    def search(self, query: SearchQuery, limit: int | None = None) -> list[PaperMetadata]:
        """执行检索。年份/类型尽量服务端过滤，作者与期刊由上层本地过滤。"""
        if self.anonymous and not self.config.allow_s2_anonymous:
            raise PermissionError(
                "未配置 S2_API_KEY 且已禁止匿名访问 Semantic Scholar"
            )

        target = limit if limit is not None else query.limit
        fetch_size = max(target, 10)

        papers: list[PaperMetadata] = []
        offset = 0

        for _ in range(max(1, query.max_pages_per_source)):
            page_size = min(MAX_PER_PAGE, max(fetch_size - len(papers), 1))

            payload = self.http.get_json(
                API_URL,
                {
                    "query": collapse_whitespace(query.topic),
                    "fields": FIELDS,
                    "limit": page_size,
                    "offset": offset,
                    "year": self._year_param(query),
                    "publicationTypes": _TYPE_FILTER_MAP.get(query.paper_type or ""),
                    "minCitationCount": query.min_citation_count,
                },
            )

            data = payload.get("data") or []
            if not data:
                break

            for item in data:
                paper = self._to_metadata(item)
                if paper is not None:
                    papers.append(paper)

            offset += len(data)

            total = first_int(payload.get("total"))
            if len(papers) >= fetch_size:
                break
            if total is not None and offset >= total:
                break
            if offset >= MAX_OFFSET:
                break

        return papers

    # ---------------------------- 内部实现 ---------------------------- #

    @staticmethod
    def _year_param(query: SearchQuery) -> str | None:
        """仅在起止年份同时存在时下发 ``year=YYYY-YYYY``（避免开放式区间被拒）。"""
        if query.year_from is not None and query.year_to is not None:
            return f"{query.year_from}-{query.year_to}"
        return None

    def _to_metadata(self, item: dict[str, Any]) -> PaperMetadata | None:
        """单条 S2 paper → `PaperMetadata`。"""
        title = collapse_whitespace(item.get("title"))
        if not title:
            return None

        external = item.get("externalIds") or {}
        doi = normalize_doi(external.get("DOI"))

        authors = []
        for raw_author in item.get("authors") or []:
            if isinstance(raw_author, dict):
                name = first_str(raw_author.get("name"))
                if name:
                    authors.append(name)

        publication = first_str(
            item.get("venue"),
            (item.get("publicationVenue") or {}).get("name"),
            (item.get("journal") or {}).get("name"),
        )

        open_access_pdf = item.get("openAccessPdf") or {}
        pdf_url = first_str(open_access_pdf.get("url"))

        is_open_access: bool | None
        if item.get("isOpenAccess") is not None:
            is_open_access = bool(item.get("isOpenAccess"))
        elif pdf_url:
            is_open_access = True
        else:
            is_open_access = None

        types = item.get("publicationTypes") or []
        if types:
            publication_type = canonical_paper_type(types[0])
        else:
            publication_type = (
                PAPER_TYPE_PREPRINT if external.get("ArXiv") else "unknown"
            )

        year = first_int(item.get("year"))
        if year is None:
            date_text = first_str(item.get("publicationDate")) or ""
            year = first_int(date_text[:4]) if len(date_text) >= 4 else None

        return PaperMetadata(
            paper_id=canonical_paper_id(title, year, doi),
            title=title,
            authors=authors,
            abstract=collapse_whitespace(item.get("abstract")),
            year=year,
            doi=doi,
            arxiv_id=external.get("ArXiv"),
            source=self.name,
            sources=[self.name],
            source_ids={
                self.name: str(item.get("paperId") or ""),
            },
            publication=publication,
            issn=first_str((item.get("journal") or {}).get("issn"), *as_str_list((item.get("journal") or {}).get("issnList"))),
            paper_url=first_str(item.get("url")),
            pdf_url=pdf_url,
            pdf_url_source=self.name if pdf_url else None,
            license=None,  # S2 不返回许可信息
            is_open_access=is_open_access,
            citation_count=first_int(item.get("citationCount")),
            publication_type=publication_type,
            # 注意：S2 的 fieldsOfStudy 是学科领域（Computer Science 等），非论文关键词
            keywords=as_str_list(item.get("fieldsOfStudy")),
        )
