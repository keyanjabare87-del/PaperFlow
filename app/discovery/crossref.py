"""Crossref API 客户端（作为补充数据源）。

接口：``https://api.crossref.org/works``。

定位
----
Crossref 由出版商直接登记，**期刊/会议名（``container-title``）、DOI、卷期页码最权威**，
但常见缺陷是：摘要为 JATS XML、部分出版商不提供摘要、开放获取标记不统一。
因此它是「补充源」：用于补全 venue 与 DOI、补足 DOI 级去重，而不是主力召回源。

两个必须处理的差异
------------------
1. **摘要带 JATS 标签**：形如 ``<jats:p>...</jats:p>``，必须去标签并解 HTML 实体，
   否则摘要会带尖括号进入下游分析与向量化。
2. **没有统一的 OA 布尔字段**：只能依据 ``license`` 判断。本模块策略是
   「明确是 CC 许可 → True；其余 → None（未知）」，**绝不猜测 False**，
   避免把合法 OA 论文误判为不可获取。
"""

from __future__ import annotations

import html
import re
from typing import Any

from .config import DiscoveryConfig
from .http_client import HttpClient
from .schemas import (
    PAPER_TYPE_BOOK_CHAPTER,
    PAPER_TYPE_CONFERENCE,
    PAPER_TYPE_DATASET,
    PAPER_TYPE_JOURNAL,
    PAPER_TYPE_PREPRINT,
    PAPER_TYPE_THESIS,
    SOURCE_CROSSREF,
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

API_URL = "https://api.crossref.org/works"

#: 单页上限（Crossref 允许 1000；取 50 控制响应体积）
MAX_PER_PAGE = 50

#: 只取需要的字段，显著降低响应体积（已实测该字段组合被接受）
SELECT_FIELDS = ",".join(
    [
        "DOI",
        "title",
        "author",
        "abstract",
        "issued",
        "published-print",
        "published-online",
        "container-title",
        "ISSN",
        "type",
        "is-referenced-by-count",
        "URL",
        "link",
        "license",
        "subject",
    ]
)

#: 规范化类型 → Crossref `type` 过滤值
_TYPE_FILTER_MAP: dict[str, str] = {
    PAPER_TYPE_JOURNAL: "journal-article",
    PAPER_TYPE_CONFERENCE: "proceedings-article",
    PAPER_TYPE_PREPRINT: "posted-content",
    PAPER_TYPE_BOOK_CHAPTER: "book-chapter",
    PAPER_TYPE_THESIS: "dissertation",
    PAPER_TYPE_DATASET: "dataset",
}

_TAG_RE = re.compile(r"<[^>]+>")


def clean_jats_abstract(raw: str | None) -> str:
    """把 Crossref 的 JATS XML 摘要转成纯文本。

    处理：去标签 → 解 HTML 实体 → 折叠空白 → 去掉开头的 "Abstract" 字样。
    """
    if not raw:
        return ""

    text = _TAG_RE.sub(" ", str(raw))
    text = html.unescape(text)
    # 标签替换后可能出现 "jats:p" 之类的残留（自闭合标签的边缘情况）
    text = re.sub(r"\bjats:[a-z]+\b", " ", text)
    text = collapse_whitespace(text)
    text = re.sub(r"^(?:abstract|摘要)[\s:.\-—]*", "", text, flags=re.IGNORECASE)
    return text.strip()


def _issued_year(item: dict[str, Any]) -> int | None:
    """按优先级取年份：issued → published-print → published-online。"""
    for key in ("issued", "published-print", "published-online", "published"):
        block = item.get(key)
        if not isinstance(block, dict):
            continue
        parts = block.get("date-parts") or []
        if parts and isinstance(parts[0], list) and parts[0]:
            year = first_int(parts[0][0])
            if year:
                return year
    return None


def _is_creative_commons(license_url: str | None) -> bool:
    if not license_url:
        return False
    lowered = license_url.lower()
    return "creativecommons.org" in lowered or "creativecommons" in lowered


class CrossrefClient:
    """Crossref 检索客户端。"""

    name = SOURCE_CROSSREF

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

    # ---------------------------- 公共接口 ---------------------------- #

    def search(self, query: SearchQuery, limit: int | None = None) -> list[PaperMetadata]:
        """执行检索。年份/类型服务端过滤，作者与期刊由上层本地过滤。"""
        target = limit if limit is not None else query.limit
        fetch_size = max(target, 10)

        filters = self._build_filter(query)

        papers: list[PaperMetadata] = []
        offset = 0

        for _ in range(max(1, query.max_pages_per_source)):
            rows = min(MAX_PER_PAGE, max(fetch_size - len(papers), 1))

            payload = self.http.get_json(
                API_URL,
                {
                    "query.bibliographic": collapse_whitespace(query.topic),
                    "rows": rows,
                    "offset": offset,
                    "filter": filters,
                    "select": SELECT_FIELDS,
                    "mailto": self.config.crossref_mailto,
                },
            )

            message = payload.get("message") or {}
            items = message.get("items") or []
            if not items:
                break

            for item in items:
                paper = self._to_metadata(item)
                if paper is not None:
                    papers.append(paper)

            offset += len(items)

            total = first_int(message.get("total-results"))
            if len(papers) >= fetch_size:
                break
            if total is not None and offset >= total:
                break

        return papers

    # ---------------------------- 内部实现 ---------------------------- #

    def _build_filter(self, query: SearchQuery) -> str | None:
        parts: list[str] = []

        if query.year_from is not None:
            parts.append(f"from-pub-date:{query.year_from}-01-01")
        if query.year_to is not None:
            parts.append(f"until-pub-date:{query.year_to}-12-31")
        if query.paper_type:
            mapped = _TYPE_FILTER_MAP.get(query.paper_type)
            if mapped:
                parts.append(f"type:{mapped}")

        return ",".join(parts) if parts else None

    def _to_metadata(self, item: dict[str, Any]) -> PaperMetadata | None:
        title = collapse_whitespace(
            first_str(item.get("title"), item.get("original-title"))
        )
        if not title:
            return None

        doi = normalize_doi(item.get("DOI"))

        authors = []
        for author in item.get("author") or []:
            if not isinstance(author, dict):
                continue
            given = first_str(author.get("given")) or ""
            family = first_str(author.get("family")) or ""
            name = collapse_whitespace(f"{given} {family}") or first_str(author.get("name"))
            if name:
                authors.append(name)

        licenses = item.get("license") or []
        license_urls = [
            entry.get("URL") for entry in licenses if isinstance(entry, dict) and entry.get("URL")
        ]
        has_cc = any(_is_creative_commons(url) for url in license_urls)

        # 只有 CC 许可才判为开放获取；其余保持 None（未知），不做 False 猜测
        is_open_access: bool | None = True if has_cc else None

        pdf_url = None
        if has_cc:
            for entry in item.get("link") or []:
                if not isinstance(entry, dict):
                    continue
                if (entry.get("content-type") or "").lower() == "application/pdf":
                    pdf_url = first_str(entry.get("URL"))
                    if pdf_url:
                        break

        year = _issued_year(item)

        keywords = merge_keywords(as_str_list(item.get("subject")))

        return PaperMetadata(
            paper_id=canonical_paper_id(title, year, doi),
            title=title,
            authors=authors,
            abstract=clean_jats_abstract(item.get("abstract")),
            year=year,
            doi=doi,
            arxiv_id=None,
            source=self.name,
            sources=[self.name],
            source_ids={self.name: doi or str(item.get("URL") or "")},
            publication=first_str(item.get("container-title")),
            issn=(as_str_list(item.get("ISSN")) or [None])[0],
            eissn=(as_str_list(item.get("ISSN")) or [None, None])[1] if len(as_str_list(item.get("ISSN")) or []) > 1 else None,
            paper_url=first_str(item.get("URL")),
            pdf_url=pdf_url,
            pdf_url_source=self.name if pdf_url else None,
            # 记录许可页 URL（仅在存在 CC 许可时才有 pdf_url，两者保持一致）
            license=first_str(*license_urls) if license_urls else None,
            is_open_access=is_open_access,
            citation_count=first_int(item.get("is-referenced-by-count")),
            publication_type=canonical_paper_type(item.get("type")),
            keywords=keywords,
        )
