"""统一数据结构与归一化工具。

本模块是 PaperFlow 全项目**论文元数据的唯一契约**。
四个数据源（Semantic Scholar / OpenAlex / arXiv / Crossref）都必须转换为
:class:`PaperMetadata`，下游（下载、解析、分析、入库）只依赖本结构，不依赖任何源特有格式。

字段填写约定
------------
1. **允许为空**：`None` 表示「该源未提供 / 无法确认」，与「空字符串」语义不同。
   能用 `None` 就不要用 `""`，以便下游区分「未知」与「确实为空」。
2. **不得编造**：任何源都没有提供的信息一律置 `None`，禁止推断补全（如按标题猜年份）。
3. **多源合并**：同一条记录可由多个源合并而成，`sources` 记录全部命中来源，
   `source_ids` 记录各源的原始 ID，合并过程不得丢弃任何非空字段。

字段含义表见 :class:`PaperMetadata` 各字段的行内注释。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, ClassVar, Iterable, Sequence

# --------------------------------------------------------------------------- #
# 常量：来源名与论文类型
# --------------------------------------------------------------------------- #

SOURCE_SEMANTIC_SCHOLAR = "semantic_scholar"
SOURCE_OPENALEX = "openalex"
SOURCE_ARXIV = "arxiv"
SOURCE_CROSSREF = "crossref"
#: CS 会议官方数据（ICLR/NeurIPS/ICML 等）；替代已启用反爬的 dblp
SOURCE_OPENREVIEW = "openreview"

ALL_SOURCES: tuple[str, ...] = (
    SOURCE_SEMANTIC_SCHOLAR,
    SOURCE_OPENALEX,
    SOURCE_ARXIV,
    SOURCE_CROSSREF,
    SOURCE_OPENREVIEW,
)

#: 来源权威度（用于合并时决定「主来源」，数值越大越权威）。
#: 依据：OpenAlex / Semantic Scholar 有结构化 venue、引用数与 OA 判定；
#: arXiv 仅预印本元数据；Crossref 由出版商提供但常缺摘要与 OA 标记。
SOURCE_AUTHORITY: dict[str, int] = {
    SOURCE_OPENALEX: 4,
    SOURCE_SEMANTIC_SCHOLAR: 3,
    # OpenReview 是会议官方投稿系统，venue 与接收状态比聚合源可靠
    SOURCE_OPENREVIEW: 3,
    SOURCE_CROSSREF: 2,
    SOURCE_ARXIV: 1,
}

# 规范化论文类型（受控词表）。各源原始类型 → 这里的一个值。
PAPER_TYPE_JOURNAL = "journal-article"
PAPER_TYPE_CONFERENCE = "conference-paper"
PAPER_TYPE_PREPRINT = "preprint"
PAPER_TYPE_REVIEW = "review"
PAPER_TYPE_BOOK_CHAPTER = "book-chapter"
PAPER_TYPE_THESIS = "thesis"
PAPER_TYPE_DATASET = "dataset"
PAPER_TYPE_OTHER = "other"
PAPER_TYPE_UNKNOWN = "unknown"

ALL_PAPER_TYPES: tuple[str, ...] = (
    PAPER_TYPE_JOURNAL,
    PAPER_TYPE_CONFERENCE,
    PAPER_TYPE_PREPRINT,
    PAPER_TYPE_REVIEW,
    PAPER_TYPE_BOOK_CHAPTER,
    PAPER_TYPE_THESIS,
    PAPER_TYPE_DATASET,
    PAPER_TYPE_OTHER,
    PAPER_TYPE_UNKNOWN,
)

# 各源原始类型字符串（小写）→ 规范化类型。未命中者归入 other/unknown。
_TYPE_ALIASES: dict[str, str] = {
    # Semantic Scholar publicationTypes
    "journalarticle": PAPER_TYPE_JOURNAL,
    "conference": PAPER_TYPE_CONFERENCE,
    "review": PAPER_TYPE_REVIEW,
    "booksection": PAPER_TYPE_BOOK_CHAPTER,
    "book": PAPER_TYPE_OTHER,
    "preprint": PAPER_TYPE_PREPRINT,
    "dataset": PAPER_TYPE_DATASET,
    "metaanalysis": PAPER_TYPE_REVIEW,
    "editorial": PAPER_TYPE_OTHER,
    "magazinearticle": PAPER_TYPE_JOURNAL,
    "casereport": PAPER_TYPE_JOURNAL,
    "clinicaltrial": PAPER_TYPE_JOURNAL,
    # OpenAlex work.type
    "article": PAPER_TYPE_JOURNAL,
    "book-chapter": PAPER_TYPE_BOOK_CHAPTER,
    "dissertation": PAPER_TYPE_THESIS,
    "letter": PAPER_TYPE_JOURNAL,
    "erratum": PAPER_TYPE_OTHER,
    "report": PAPER_TYPE_OTHER,
    "peer-review": PAPER_TYPE_OTHER,
    "paratext": PAPER_TYPE_OTHER,
    "reference-entry": PAPER_TYPE_OTHER,
    "libguides": PAPER_TYPE_OTHER,
    "standard": PAPER_TYPE_OTHER,
    "supplementary-materials": PAPER_TYPE_OTHER,
    # Crossref type
    "journal-article": PAPER_TYPE_JOURNAL,
    "proceedings-article": PAPER_TYPE_CONFERENCE,
    "posted-content": PAPER_TYPE_PREPRINT,
    "book-section": PAPER_TYPE_BOOK_CHAPTER,
    "book-part": PAPER_TYPE_BOOK_CHAPTER,
    "monograph": PAPER_TYPE_OTHER,
    "edited-book": PAPER_TYPE_OTHER,
    "reference-book": PAPER_TYPE_OTHER,
    # arXiv（固定值，无原始类型）
    "arxiv": PAPER_TYPE_PREPRINT,
}


def canonical_paper_type(raw: str | None) -> str:
    """把任意源的原始类型字符串归一化为受控词表值。

    >>> canonical_paper_type("JournalArticle")
    'journal-article'
    >>> canonical_paper_type(None)
    'unknown'
    """
    if not raw:
        return PAPER_TYPE_UNKNOWN

    key = str(raw).strip().lower()
    if key in _TYPE_ALIASES:
        return _TYPE_ALIASES[key]

    # 兜底：关键词包含判断（应对各源新增类型）
    if "preprint" in key or "posted-content" in key:
        return PAPER_TYPE_PREPRINT
    if "conference" in key or "proceeding" in key:
        return PAPER_TYPE_CONFERENCE
    if "review" in key:
        return PAPER_TYPE_REVIEW
    if "chapter" in key:
        return PAPER_TYPE_BOOK_CHAPTER
    if "thesis" in key or "dissertation" in key:
        return PAPER_TYPE_THESIS
    if "journal" in key or "article" in key:
        return PAPER_TYPE_JOURNAL
    return PAPER_TYPE_OTHER


# --------------------------------------------------------------------------- #
# 归一化工具
# --------------------------------------------------------------------------- #

_WS_RE = re.compile(r"\s+")
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_ARXIV_VERSION_RE = re.compile(r"v\d+$", re.IGNORECASE)
_ARXIV_ID_RE = re.compile(
    r"^(?:arxiv:\s*)?(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[a-z]{2})?/\d{7})$",
    re.IGNORECASE,
)
_ARXIV_DOI_RE = re.compile(r"^10\.48550/arxiv\.(.+)$", re.IGNORECASE)


def collapse_whitespace(text: str | None) -> str:
    """折叠连续空白并去除首尾空格；`None` 返回空串。"""
    if not text:
        return ""
    return _WS_RE.sub(" ", str(text)).strip()


def normalize_doi(raw: str | None) -> str | None:
    """DOI 归一化：去 URL/`doi:` 前缀、转小写、去尾部标点。

    DOI 是大小写不敏感的（RFC 不存在强制，但 Crossref 与各大源均按小写比较），
    因此统一小写以确保跨源精确匹配。
    """
    if not raw:
        return None
    value = collapse_whitespace(raw)
    value = _DOI_PREFIX_RE.sub("", value)
    value = value.rstrip(" .,;)")
    value = value.lower()
    if not value or "/" not in value:
        return None
    return value


def normalize_arxiv_id(raw: str | None) -> str | None:
    """arXiv ID 归一化：去 `arXiv:` 前缀、去版本号（`v2`）、去 `.pdf`、转小写。

    版本号必须去掉，否则同一论文的 v1/v3 会被当成两条记录。
    """
    if not raw:
        return None

    value = collapse_whitespace(raw)
    value = re.sub(r"^https?://arxiv\.org/(?:abs|pdf)/", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\.pdf$", "", value, flags=re.IGNORECASE)
    value = re.sub(r"^arxiv:\s*", "", value, flags=re.IGNORECASE)
    value = _ARXIV_VERSION_RE.sub("", value.strip())
    value = value.strip().lower()

    if not value:
        return None
    # 形如 2401.12345 或 cs/0701001；不符合则视为无效
    if not re.match(r"^(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[a-z]{2})?/\d{7})$", value):
        return None
    return value


def arxiv_id_from_doi(doi: str | None) -> str | None:
    """从 arXiv 官方 DOI（`10.48550/arXiv.XXXX.XXXXX`）反推 arXiv ID。"""
    if not doi:
        return None
    matched = _ARXIV_DOI_RE.match(doi.strip().lower())
    return normalize_arxiv_id(matched.group(1)) if matched else None


_TITLE_STRIP_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)


def normalize_title(raw: str | None) -> str:
    """标题标准化，用于精确标题去重与相似度比较。

    处理：NFKC 归一（全角转半角、连字符变体统一）→ 转小写 →
    去所有非字母/数字/汉字字符 → 折叠空白。

    注意：**不做**停用词删除与词干化，避免把不同论文误判为同一篇。
    """
    if not raw:
        return ""
    value = unicodedata.normalize("NFKC", str(raw)).lower()
    value = value.replace("&", " and ")
    value = _TITLE_STRIP_RE.sub(" ", value)
    return collapse_whitespace(value)


def title_similarity(a: str | None, b: str | None) -> float:
    """标题相似度（0~1），基于标准化标题的字符级序列相似度。

    使用 :class:`difflib.SequenceMatcher`，对词序变化不敏感（如「A and B」vs「B and A」
    的 ratio 仍较高），适合「同一标题在不同源上标点/大小写/副标题差异」的场景。
    """
    import difflib

    left, right = normalize_title(a), normalize_title(b)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    return difflib.SequenceMatcher(None, left, right).ratio()


def normalize_person_name(raw: str | None) -> str:
    """作者名归一化：去多余空白、去尾部逗号、转小写（仅用于比较，不用于展示）。"""
    if not raw:
        return ""
    value = collapse_whitespace(str(raw)).strip(",;")
    return value.lower()


def normalize_venue(raw: str | None) -> str:
    """期刊/会议名归一化，用于跨源模糊比对（去标点、转小写）。"""
    if not raw:
        return ""
    value = unicodedata.normalize("NFKC", str(raw)).lower()
    value = _TITLE_STRIP_RE.sub(" ", value)
    return collapse_whitespace(value)


def canonical_paper_id(title: str, year: int | None, doi: str | None = None) -> str:
    """为候选论文生成稳定的内部 ID（前缀 `C-`）。

    与本地文献库的 `P-{hash}` 明确区分：`C-` 表示「候选」，未被下载、未被入库。
    优先用 DOI 保证跨次检索稳定；无 DOI 时退化为「标准化标题 + 年份」。
    """
    if doi:
        basis = f"doi:{doi}"
    else:
        basis = f"title:{normalize_title(title)}|year:{year or ''}"
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()
    return f"C-{digest[:12]}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def first_str(*values: Any) -> str | None:
    """返回第一个「非空字符串」值（去空白后判断），否则 None。

    用于处理各源「字段缺失 / 空串 / 空列表」混杂的情况，统一收敛为 `None`。
    """
    for value in values:
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            for item in value:
                text = collapse_whitespace(item if isinstance(item, str) else str(item))
                if text:
                    return text
            continue
        text = collapse_whitespace(value if isinstance(value, str) else str(value))
        if text:
            return text
    return None


def first_int(*values: Any) -> int | None:
    """返回第一个可解析为整数的值；布尔值不参与（避免 True→1 的误判）。"""
    for value in values:
        if value is None or isinstance(value, bool):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def as_str_list(value: Any) -> list[str]:
    """把「字符串 / 字符串列表 / dict 列表」统一成去空的字符串列表。"""
    if not value:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        return []
    result: list[str] = []
    for item in value:
        if isinstance(item, str):
            text = collapse_whitespace(item)
        elif isinstance(item, dict):
            text = first_str(item.get("name"), item.get("display_name"), item.get("term"))
        else:
            text = collapse_whitespace(str(item))
        if text:
            result.append(text)
    return result



# --------------------------------------------------------------------------- #
# 核心数据结构
# --------------------------------------------------------------------------- #


@dataclass
class PaperMetadata:
    """统一后的论文元数据（候选阶段）。

    所有字段允许为空（`None` / 空列表），含义见行内注释。
    该结构**不代表论文已下载或已入库**，仅为搜索结果。
    """

    #: 内部候选 ID，格式 `C-{hash12}`。由 DOI 或「标准化标题+年份」派生，跨次检索稳定。
    #: 与本地文献库的 `P-{hash12}` 不同：`C-` 仅用于候选比对与保存。
    paper_id: str = ""

    #: 论文标题（原始大小写，仅做空白折叠）。合并时保留最长且非空的版本。
    title: str = ""

    #: 作者列表，按原文顺序，格式 "Given Family"（各源统一为字符串列表）。
    authors: list[str] = field(default_factory=list)

    #: 摘要纯文本（已去除 JATS/HTML 标签与实体）。合并时保留最长版本。
    abstract: str = ""

    #: 出版年份（整数）。冲突时以权威源为准，并记入 `field_conflicts`。
    year: int | None = None

    #: DOI（归一化：小写、去 https://doi.org/ 前缀）。为 None 表示源未提供。
    doi: str | None = None

    #: arXiv ID（归一化：去版本号、小写）。为 None 表示非 arXiv 论文或源未提供。
    arxiv_id: str | None = None

    #: 主来源（提供最多有效字段的来源名），取值见 `ALL_SOURCES`。
    source: str = ""

    #: 全部命中来源（去重、有序）。多源合并时**保留所有**来源，不因去重丢失。
    sources: list[str] = field(default_factory=list)

    #: 各来源的原始 ID，如 `{"openalex": "W123", "semantic_scholar": "abc123"}`。
    #: 用于回溯原始记录，不用于业务主键。
    source_ids: dict[str, str] = field(default_factory=dict)

    #: 期刊或会议名称（原文，未归一化）。为 None 表示源未提供或为预印本。
    publication: str | None = None

    #: 期刊印刷版与电子版 ISSN（源值原样保留，编辑接口会校验校验位）。
    issn: str | None = None
    eissn: str | None = None

    #: 论文落地页 URL（摘要页/出版商页），用于人工查看。
    paper_url: str | None = None

    #: 合法开放获取 PDF 直链。仅当源明确给出 OA 链接时填写；
    #: **搜索阶段只记录不下载**，下载前仍需做 OA 与许可校验（见 app/download/）。
    pdf_url: str | None = None

    #: `pdf_url` 的提供者（semantic_scholar / openalex / arxiv / crossref）。
    #: 用于下载时判定该链接的可靠性，并写入下载记录的 `download_source`。
    pdf_url_source: str | None = None

    #: 许可标识。可能为 CC 标识（`cc-by`、`cc-by-nc`）或许可页 URL。
    #: None 表示来源未提供——**不能据此断定无授权**，下载阶段需另行判断。
    license: str | None = None

    #: 是否开放获取。三态：True 是 / False 否 / None 未知（源未给出判定）。
    is_open_access: bool | None = None

    #: 被引次数。各源统计口径不同（OpenAlex/Crossref/S2 各自计数），
    #: 合并时取最大值并保留来源说明，**不可跨论文严格比较**。
    citation_count: int | None = None

    #: 规范化论文类型，取值见 `ALL_PAPER_TYPES`（journal-article / conference-paper 等）。
    publication_type: str = PAPER_TYPE_UNKNOWN

    #: 出版来源线索（**不是**正式发表信息）。例如 arXiv 的 comment 字段
    #: "Accepted to CVPR 2025"。CCF 判定会把它当作候选 venue 之一，
    #: 但它优先级低于 ``publication``（正式发表信息）。
    venue_hint: str | None = None

    #: 关键词/主题词列表。各源口径不同：OpenAlex 为 keywords，
    #: S2 为 fieldsOfStudy（学科领域），arXiv 为分类号（cs.CL）。
    keywords: list[str] = field(default_factory=list)

    #: 是否已存在于本地文献库（按标准化标题只读比对）。
    #: True 表示本地已有同标题论文——**不代表同一文件，也不代表已下载**。
    in_library: bool = False

    #: 检索时的排序得分（0~1），仅用于结果排序，不参与入库。
    #: 计算方式见 `search_service` 的 `_rank`，明细见 `rank_signals`。
    rank_score: float = 0.0

    #: 排序得分明细（可解释性），如 `{"relevance":0.8,"citations":0.4,...}`。
    rank_signals: dict[str, float] = field(default_factory=dict)

    #: 字段冲突记录：同一字段在不同源上取值不一致时记录，
    #: 形如 `{"year": {"kept": 2017, "dropped": [2014], "from": "openalex"}}`。
    field_conflicts: dict[str, Any] = field(default_factory=dict)

    #: 记录首次聚合时间（UTC，ISO8601）。
    fetched_at: str = field(default_factory=_utc_now)

    # ---------------------------- 便利方法 ---------------------------- #

    def __post_init__(self) -> None:
        # 统一入口做一次轻量归一，避免各客户端重复实现。
        self.title = collapse_whitespace(self.title)
        self.abstract = collapse_whitespace(self.abstract)
        self.doi = normalize_doi(self.doi)
        self.arxiv_id = normalize_arxiv_id(self.arxiv_id)

        if self.arxiv_id is None:
            self.arxiv_id = arxiv_id_from_doi(self.doi)

        if self.publication:
            self.publication = collapse_whitespace(self.publication)
        if self.publication_type not in ALL_PAPER_TYPES:
            self.publication_type = canonical_paper_type(self.publication_type)

        if not self.paper_id:
            self.paper_id = canonical_paper_id(self.title, self.year, self.doi)

        if self.source and self.source not in self.sources:
            self.sources.insert(0, self.source)

    #: 参与「信息完整度」计算的字段（合并时用于挑选主记录）。
    #: 必须标 ClassVar：否则 dataclass 会把它当成一个字段，``asdict()`` 会把
    #: 这份常量塞进 API 响应里（实测 /search 返回了多余的 RICHNESS_FIELDS）。
    RICHNESS_FIELDS: ClassVar[Sequence[str]] = (
        "title",
        "authors",
        "abstract",
        "year",
        "doi",
        "arxiv_id",
        "publication",
        "issn",
        "eissn",
        "paper_url",
        "pdf_url",
        "license",
        "citation_count",
        "keywords",
    )

    def richness(self) -> int:
        """有效字段数量，用于合并时挑选「信息最全」的记录作为主记录。"""
        score = 0
        for name in self.RICHNESS_FIELDS:
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, (list, dict, str)) and len(value) == 0:
                continue
            score += 1
        if self.is_open_access is not None:
            score += 1
        return score

    def has_identifier(self) -> bool:
        """是否具备可用于去重的强标识（DOI 或 arXiv ID）。"""
        return bool(self.doi or self.arxiv_id)

    def to_dict(self) -> dict[str, Any]:
        """序列化为可 JSON 化的 dict（字段顺序稳定，便于 diff 与人工审阅）。"""
        data = asdict(self)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PaperMetadata":
        """从 `to_dict()` 的结果还原。忽略未知字段，保证旧存档向前兼容。"""
        allowed = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in allowed})


# --------------------------------------------------------------------------- #
# 检索请求与结果
# --------------------------------------------------------------------------- #


class QueryValidationError(ValueError):
    """检索参数非法。"""


@dataclass
class SearchQuery:
    """一次检索请求。

    条件语义（各字段之间为 **AND**，作者之间为 **OR**）：
        topic AND year_range AND (author_1 OR author_2 ...) AND venue AND type
    """

    #: 研究主题或关键词（必填）。作为各源的全文/标题检索输入。
    topic: str

    #: 起始年份（含）。None 表示不限制。
    year_from: int | None = None

    #: 结束年份（含）。None 表示不限制。
    year_to: int | None = None

    #: 作者过滤（本地匹配，任一命中即可）。支持部分姓名，如 "Zhou"。
    authors: list[str] = field(default_factory=list)

    #: 期刊/会议过滤（本地子串匹配，大小写不敏感），如 "CVPR"、"NeurIPS"。
    venue: str | None = None

    #: 规范化论文类型过滤，取值见 `ALL_PAPER_TYPES`。None 表示不过滤。
    paper_type: str | None = None

    #: 最终返回条数上限（去重、筛选、排序之后截断）。
    limit: int = 20

    #: 参与检索的数据源；None 表示全部可用源。
    sources: list[str] | None = None

    #: 仅保留开放获取（`is_open_access is True`）的记录。
    open_access_only: bool = False

    #: 最小被引次数（含）。None 表示不过滤。
    min_citation_count: int | None = None

    #: 排序方式：relevance（综合得分）/ citations（被引降序）/ year（年份降序）。
    sort_by: str = "relevance"

    #: 每个来源的最大翻页数（安全阀，防止异常分页导致无限请求）。
    max_pages_per_source: int = 3

    SORT_MODES: Sequence[str] = ("relevance", "citations", "year")

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """校验并给出可执行的错误提示（不静默修正用户输入）。"""
        if not self.topic or not self.topic.strip():
            raise QueryValidationError("topic（研究主题）不能为空")

        if self.year_from is not None and self.year_to is not None:
            if self.year_from > self.year_to:
                raise QueryValidationError(
                    f"年份区间非法：year_from={self.year_from} > year_to={self.year_to}"
                )

        current_year = datetime.now(timezone.utc).year
        for name, value in (("year_from", self.year_from), ("year_to", self.year_to)):
            if value is not None and not (1900 <= value <= current_year + 1):
                raise QueryValidationError(
                    f"{name}={value} 超出合理范围 [1900, {current_year + 1}]"
                )

        if not (1 <= self.limit <= 200):
            raise QueryValidationError(f"limit 必须在 1~200 之间，当前为 {self.limit}")

        if self.paper_type is not None and self.paper_type not in ALL_PAPER_TYPES:
            raise QueryValidationError(
                f"未知 paper_type={self.paper_type!r}，可选值：{', '.join(ALL_PAPER_TYPES)}"
            )

        if self.sort_by not in self.SORT_MODES:
            raise QueryValidationError(
                f"未知 sort_by={self.sort_by!r}，可选值：{', '.join(self.SORT_MODES)}"
            )

        if self.sources is not None:
            unknown = [s for s in self.sources if s not in ALL_SOURCES]
            if unknown:
                raise QueryValidationError(
                    f"未知数据源 {unknown}，可选值：{', '.join(ALL_SOURCES)}"
                )
            if not self.sources:
                raise QueryValidationError("sources 不能为空列表（None 表示使用全部源）")

        if self.min_citation_count is not None and self.min_citation_count < 0:
            raise QueryValidationError("min_citation_count 不能为负数")

    @property
    def effective_sources(self) -> list[str]:
        """实际参与检索的来源列表（保持 `ALL_SOURCES` 的稳定顺序）。"""
        if self.sources is None:
            return list(ALL_SOURCES)
        return [s for s in ALL_SOURCES if s in self.sources]

    def describe(self) -> dict[str, Any]:
        """用于写入候选文件头的可读摘要。"""
        return {
            "topic": self.topic,
            "year_from": self.year_from,
            "year_to": self.year_to,
            "authors": list(self.authors),
            "venue": self.venue,
            "paper_type": self.paper_type,
            "limit": self.limit,
            "sources": self.effective_sources,
            "open_access_only": self.open_access_only,
            "min_citation_count": self.min_citation_count,
            "sort_by": self.sort_by,
        }


@dataclass
class SourceError:
    """单个数据源的失败信息（不影响其他源的结果）。"""

    #: 来源名
    source: str
    #: 错误类型（异常类名或 HTTP 状态）
    error_type: str
    #: 可读错误说明
    message: str
    #: 是否为可重试错误（429/5xx/超时）
    retryable: bool = False
    #: 已用耗时（秒）
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SourceStat:
    """单个数据源的执行统计。"""

    source: str
    #: 该源返回的原始条目数
    fetched: int = 0
    #: 成功转换为 PaperMetadata 的条目数
    normalized: int = 0
    #: 发出的 HTTP 请求数
    requests_made: int = 0
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FilterDrop:
    """被筛除的记录及原因（保证「为什么少了一条」可追溯）。"""

    paper_id: str
    title: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DedupMerge:
    """一次去重合并的记录（证明元数据未被丢弃）。"""

    kept_id: str
    kept_title: str
    merged_ids: list[str]
    rule: str
    #: 合并后新增/补全的字段名
    fields_filled: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SearchResult:
    """一次检索的完整结果（候选论文，未下载、未入库）。"""

    #: 结果唯一 ID，形如 `20261201-211500-multimodal-alignment`
    run_id: str
    query: SearchQuery
    #: 最终候选论文（已去重、筛选、排序、截断）
    papers: list[PaperMetadata]
    #: 各源统计
    source_stats: list[SourceStat] = field(default_factory=list)
    #: 各源错误（部分失败时非空）
    errors: list[SourceError] = field(default_factory=list)
    #: 去重前的原始条数
    raw_count: int = 0
    #: 去重后条数
    deduped_count: int = 0
    #: 去重合并明细
    merges: list[DedupMerge] = field(default_factory=list)
    #: 筛选丢弃明细
    drops: list[FilterDrop] = field(default_factory=list)
    #: 非致命提示（如「本地库比对不可用」「某源无 Key 已降速」），不影响结果可用性
    notes: list[str] = field(default_factory=list)
    #: 创建时间（UTC）
    created_at: str = field(default_factory=_utc_now)

    @property
    def saved_pdf_count(self) -> int:
        """恒为 0：本阶段不下载任何 PDF（用于自检，防止误当已下载）。"""
        return 0

    def summary(self) -> dict[str, Any]:
        """供 CLI 与候选文件头使用的统计摘要。"""
        return {
            "run_id": self.run_id,
            "created_at": self.created_at,
            "query": self.query.describe(),
            "raw_count": self.raw_count,
            "deduped_count": self.deduped_count,
            "returned_count": len(self.papers),
            "dropped_count": len(self.drops),
            "merge_count": len(self.merges),
            "source_stats": [s.to_dict() for s in self.source_stats],
            "errors": [e.to_dict() for e in self.errors],
            "notes": list(self.notes),
            "saved_pdf_count": self.saved_pdf_count,
        }


def make_run_id(topic: str, when: datetime | None = None) -> str:
    """生成可读、可排序的 run_id：`YYYYmmdd-HHMMSS-<topic slug>`。"""
    moment = when or datetime.now()
    slug = re.sub(r"[^a-z0-9]+", "-", normalize_title(topic)).strip("-")
    slug = (slug or "query")[:40].strip("-")
    return f"{moment.strftime('%Y%m%d-%H%M%S')}-{slug}"


def merge_keywords(*groups: Iterable[str]) -> list[str]:
    """合并多组关键词：去空、去重（大小写不敏感）、保持首次出现顺序。"""
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for item in group or []:
            text = collapse_whitespace(item)
            if not text:
                continue
            key = text.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(text)
    return merged
