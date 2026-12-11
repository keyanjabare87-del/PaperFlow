"""arXiv API 客户端。

接口：``https://export.arxiv.org/api/query``（Atom XML，无需 API Key）。

使用条款要点（已落实）：
- 请求间隔 ≥ 3 秒（见 ``config.DEFAULT_MIN_INTERVALS``）。
- 必须提供可识别的 User-Agent（含联系方式，若已配置）。

能力与限制
----------
- 支持：主题/短语、作者、分类检索；``start``/``max_results`` 分页；按相关度或提交时间排序。
- **不支持服务端年份过滤**：arXiv 的 ``search_query`` 以字段检索为主，
  年份需按 ``published`` 本地过滤。为避免「年份过滤后剩余过少」，
  设置了年份区间时会放大抓取量（见 ``_fetch_size``）。
- arXiv 论文一律视为开放获取（``is_open_access=True``），``citation_count`` 恒为 None
  （arXiv 不提供被引数）。
- ``publication`` 字段仅在存在 ``arxiv:journal_ref`` 时填写（表示「正式发表于」）。
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

from .config import DiscoveryConfig
from .http_client import ApiError, HttpClient
from .schemas import (
    PAPER_TYPE_PREPRINT,
    SOURCE_ARXIV,
    PaperMetadata,
    SearchQuery,
    as_str_list,
    canonical_paper_id,
    collapse_whitespace,
    first_int,
    first_str,
    merge_keywords,
    normalize_arxiv_id,
)

ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"
OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"

API_URL = "https://export.arxiv.org/api/query"

#: arXiv 单次请求的 max_results 上限（官方允许更大，但礼貌起见设上限）
MAX_RESULTS_PER_PAGE = 100


def build_search_query(query: SearchQuery) -> str:
    """把 `SearchQuery` 编译为 arXiv 的 ``search_query`` 表达式。

    语法说明：
        - 多词主题用引号包裹成短语（``all:"multi modal alignment"``），
          否则 ``all:multi modal`` 会被解析为「all:multi」与「modal」两部分。
        - 作者字段仅在用户显式指定时加入，多个作者之间为 OR。
    """
    topic = collapse_whitespace(query.topic)
    if not topic:
        raise ValueError("topic 为空，无法构造 arXiv 查询")

    if len(topic.split()) > 1:
        topic_clause = f'all:"{topic}"'
    else:
        topic_clause = f"all:{topic}"

    if query.authors:
        author_clause = " OR ".join(
            f'au:"{collapse_whitespace(name)}"' for name in query.authors if name.strip()
        )
        if author_clause:
            return f"({topic_clause}) AND ({author_clause})"

    return topic_clause


class ArxivClient:
    """arXiv 检索客户端。"""

    name = SOURCE_ARXIV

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
        """执行检索并返回归一化后的候选论文。

        返回条数可能**多于** ``limit``：年份过滤只能本地进行，
        因此会按 ``_fetch_size`` 放大抓取量，把「年份筛选」留给上层统一处理
        （由 ``search_service`` 在去重后统一过滤并截断到 ``limit``）。
        """
        target = limit if limit is not None else query.limit
        fetch_size = self._fetch_size(target, query)

        search_query = build_search_query(query)
        sort_by = "relevance" if query.sort_by == "relevance" else "submittedDate"

        papers: list[PaperMetadata] = []
        start = 0

        for _page in range(max(1, query.max_pages_per_source)):
            params = {
                "search_query": search_query,
                "start": start,
                "max_results": min(MAX_RESULTS_PER_PAGE, fetch_size - start),
                "sortBy": sort_by,
                "sortOrder": "descending",
            }
            if params["max_results"] <= 0:
                break

            text = self.http.get_text(API_URL, params)
            entries, total = self._parse_feed(text)

            for entry in entries:
                paper = self._to_metadata(entry)
                if paper is not None:
                    papers.append(paper)

            # 到达抓取目标或已无更多结果
            if len(papers) >= fetch_size or not entries:
                break
            if total is not None and start + len(entries) >= total:
                break

            start += len(entries)

        return papers[:fetch_size]

    # ---------------------------- 内部实现 ---------------------------- #

    @staticmethod
    def _fetch_size(target: int, query: SearchQuery) -> int:
        """计算实际抓取量。

        有年份过滤时放大抓取量，因为年份是本地过滤：
        需要多抓一些才能在过滤后仍有足够结果。上限 100，避免过度请求
        （arXiv 有 3 秒/请求的间隔要求，抓取越多越慢）。
        """
        if query.year_from is None and query.year_to is None:
            return min(max(target, 10), MAX_RESULTS_PER_PAGE)
        return min(max(target * 3, 30), MAX_RESULTS_PER_PAGE)

    def _parse_feed(self, text: str) -> tuple[list[dict[str, Any]], int | None]:
        """解析 Atom 返回体，返回 ``(entries, total_results)``。"""
        if not text or "<feed" not in text:
            snippet = (text or "")[:200].replace("\n", " ")
            raise ApiError(
                self.name,
                f"arXiv 返回体不是 Atom feed；前 200 字符：{snippet!r}",
                retryable=False,
                url=API_URL,
            )

        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise ApiError(
                self.name, f"arXiv Atom 解析失败：{exc}", retryable=False, url=API_URL
            ) from exc

        total_text = root.findtext(f"{OPENSEARCH}totalResults")
        total = first_int(total_text)

        entries = []
        for entry in root.findall(f"{ATOM}entry"):
            entries.append(
                {
                    "id": entry.findtext(f"{ATOM}id"),
                    "title": entry.findtext(f"{ATOM}title"),
                    "summary": entry.findtext(f"{ATOM}summary"),
                    "published": entry.findtext(f"{ATOM}published"),
                    "updated": entry.findtext(f"{ATOM}updated"),
                    "authors": [
                        name.text
                        for name in entry.findall(f"{ATOM}author/{ATOM}name")
                        if name.text
                    ],
                    "links": [
                        {
                            "rel": link.get("rel"),
                            "title": link.get("title"),
                            "href": link.get("href"),
                        }
                        for link in entry.findall(f"{ATOM}link")
                    ],
                    "doi": entry.findtext(f"{ARXIV_NS}doi"),
                    "journal_ref": entry.findtext(f"{ARXIV_NS}journal_ref"),
                    "comment": entry.findtext(f"{ARXIV_NS}comment"),
                    "primary_category": (
                        entry.find(f"{ARXIV_NS}primary_category").get("term")
                        if entry.find(f"{ARXIV_NS}primary_category") is not None
                        else None
                    ),
                    "categories": [
                        category.get("term")
                        for category in entry.findall(f"{ATOM}category")
                        if category.get("term")
                    ],
                }
            )
        return entries, total

    def _to_metadata(self, entry: dict[str, Any]) -> PaperMetadata | None:
        """单条 Atom entry → `PaperMetadata`。缺关键字段则丢弃。"""
        raw_id = entry.get("id")
        arxiv_id = normalize_arxiv_id(raw_id)
        title = collapse_whitespace(entry.get("title"))
        if not title:
            return None

        links = entry.get("links") or []
        pdf_url = next(
            (
                link["href"]
                for link in links
                if link.get("title") == "pdf" or (link.get("href") or "").endswith(".pdf")
            ),
            None,
        )
        paper_url = next(
            (link["href"] for link in links if link.get("rel") == "alternate"),
            raw_id,
        )

        published = first_str(entry.get("published"), entry.get("updated")) or ""
        year = first_int(published[:4]) if len(published) >= 4 else None

        keywords = merge_keywords(
            [entry["primary_category"]] if entry.get("primary_category") else [],
            as_str_list(entry.get("categories")),
        )

        return PaperMetadata(
            paper_id=canonical_paper_id(title, year, None),
            title=title,
            authors=as_str_list(entry.get("authors")),
            abstract=collapse_whitespace(entry.get("summary")),
            year=year,
            doi=entry.get("doi"),
            arxiv_id=arxiv_id,
            source=self.name,
            sources=[self.name],
            source_ids={self.name: arxiv_id or ""},
            # journal_ref 表示「正式发表于」，作为期刊信息保留；类型仍记为预印本
            publication=collapse_whitespace(entry.get("journal_ref")) or None,
            # comment 常写明"已录用至某会议"，是 CCF 判定的有效线索
            venue_hint=collapse_whitespace(entry.get("comment")) or None,
            paper_url=paper_url,
            pdf_url=pdf_url,
            pdf_url_source=self.name,
            # arXiv API 不返回逐篇许可；此处标记为 arXiv 站点默认许可（非 CC），
            # 仅表示「可合法从 arXiv 官方地址获取」，不代表可任意再分发。
            license="arxiv-default",
            # arXiv 全站开放获取
            is_open_access=True,
            citation_count=None,
            publication_type=PAPER_TYPE_PREPRINT,
            keywords=keywords,
        )
