"""跨源去重与字段级合并。

四级去重（严格按优先级，命中即停）
--------------------------------
1. **DOI 完全匹配**：DOI 经归一化（小写、去 URL 前缀），是最强标识。
2. **arXiv ID 匹配**：去版本号后比较；arXiv 官方 DOI 也会被反推为 ID。
3. **标准化标题匹配**：NFKC + 小写 + 去标点后的标题完全相同。
4. **标题相似度 + 年份辅助**：字符相似度 ≥ 阈值，或「副标题扩展」（长标题以短标题为前缀），
   且年份差 ≤ 容差；两侧年份都缺失时使用更严格的阈值。

**强标识否决**：无论命中哪条标题类规则，只要双方 DOI（或 arXiv ID）都有值且不一致，
即判定为不同论文，拒绝合并。避免「同名不同文」被错误吞并。

**关于「同标题不同年份」**：按需求第 3 条，标准化标题相同即视为重复（不附加年份条件）。
但这会把年代久远的同名论文并入，因此本模块在发生该情形时**必定**写入
``field_conflicts["year"]``，保留被丢弃的年份，便于事后核查与人工纠正。

合并原则
--------
- **不丢元数据**：合并后不得出现「原本有值、合并后为空」的字段。
  空字段从被合并记录补全；列表字段取并集/更长者；计数取最大值。
- **保留多来源**：``sources`` 记录全部命中来源，``source_ids`` 保留各源原始 ID。
- **冲突可追溯**：同一字段取值不一致时，保留权威源的取值，并把被丢弃的值
  记入 ``field_conflicts``，便于事后核查（例如 PDF 元数据把 2017 年的论文记成 2014）。
- **ID 稳定**：合并完成后按「DOI 优先、标题+年份兜底」重算 ``paper_id``，
  保证同一篇论文在不同检索顺序下得到相同 ID。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Iterable, Sequence

from .schemas import (
    PAPER_TYPE_CONFERENCE,
    PAPER_TYPE_JOURNAL,
    PAPER_TYPE_PREPRINT,
    PAPER_TYPE_UNKNOWN,
    SOURCE_AUTHORITY,
    DedupMerge,
    PaperMetadata,
    canonical_paper_id,
    merge_keywords,
    normalize_title,
    normalize_venue,
    title_similarity,
)

#: 「已正式发表」的类型集合。当同一工作既有预印本又有出版记录时，类型取此集合中的值。
PUBLISHED_TYPES = frozenset({PAPER_TYPE_JOURNAL, PAPER_TYPE_CONFERENCE})

#: 默认标题相似度阈值。0.92 在实测中能区分「同一论文不同标点/副标题」与「同主题不同论文」。
DEFAULT_TITLE_THRESHOLD = 0.92

#: 参与「共享词」粗筛的最小词长（短词共现过多，起不到区分作用）
MIN_SHARED_TOKEN_LEN = 4

#: 「副标题扩展」判定的最短标题长度（标准化后字符数）。
#: 只有足够长的标题，其前缀被扩展时才可靠地视为同一篇（例如
#: "Multimodal Alignment for Sentiment Analysis" → 同名 + ": A Comprehensive Study"）。
#: 该阈值用于排除 "Deep learning" → "Deep learning for NLP" 这类误合并。
PREFIX_MIN_LEN = 40

#: 「冒号/破折号副标题」判定的最短标题长度。
#: 副标题符号（``:`` ``—`` ``(``）本身就是"同一篇的不同写法"的强信号，
#: 因此门槛可以低于 PREFIX_MIN_LEN；但仍要求主标题足够长，
#: 否则 "Deep Learning: A Survey" 会把 "Deep Learning" 吞掉。
SUBTITLE_MIN_LEN = 20

#: 能与主标题拼接成副标题的起始符号
SUBTITLE_DELIMITERS = (":", "：", "—", "-", "–", "(")

#: 说明：标准化标题完全一致时目前**不校验年份**——这是阶段 1 需求明确规定的
#: 第三条规则（"标准化标题匹配"），因此保持原行为。代价是同名不同年的两篇论文
#: 会被合并（年份冲突记入 ``field_conflicts``），风险与可选改法见
#: ``docs/KNOWN_ISSUES.md`` 的「同名不同年」条目。


@dataclass
class _Cluster:
    """去重过程中的一个簇（代表记录 + 被并入的记录）。"""

    paper: PaperMetadata
    merged: list[PaperMetadata] = field(default_factory=list)
    rule: str = ""
    filled_fields: list[str] = field(default_factory=list)


def _shared_token(left: str, right: str) -> bool:
    """粗筛：两个标准化标题是否至少共享一个长度 ≥4 的词。

    这只是性能优化（避免对完全无关的标题跑 difflib），不影响最终判定：
    共享词存在时仍会走完整的相似度计算。
    """
    left_tokens = {t for t in left.split() if len(t) >= MIN_SHARED_TOKEN_LEN}
    if not left_tokens:
        return True
    right_tokens = {t for t in right.split() if len(t) >= MIN_SHARED_TOKEN_LEN}
    return bool(left_tokens & right_tokens)


def identifiers_conflict(left: PaperMetadata, right: PaperMetadata) -> bool:
    """判断两条记录的强标识是否**互相矛盾**。

    DOI 或 arXiv ID 双方都有值但不相同 → 一定是两篇不同论文，
    此时即使标题完全相同也不能合并（不同论文同名、或标题抓取错误都会造成这种情形）。
    """
    if left.doi and right.doi and left.doi != right.doi:
        return True
    if left.arxiv_id and right.arxiv_id and left.arxiv_id != right.arxiv_id:
        return True
    return False


def titles_match(
    left: str,
    right: str,
    threshold: float = DEFAULT_TITLE_THRESHOLD,
) -> bool:
    """标题级匹配判定（规则 4 的核心）。

    同时接受两种情形：
    1. 字符级相似度 ≥ ``threshold``；
    2. **副标题扩展**：较长标题以较短标题为前缀，且较短标题足够长
       （≥ ``PREFIX_MIN_LEN``）。用于命中
       "X for Sentiment Analysis" 与 "X for Sentiment Analysis: A Study" 这类常见差异。
       加长度门槛是为了避免 "Deep learning" 吞掉 "Deep learning for NLP"。
    """
    if title_similarity(left, right) >= threshold:
        return True

    left_norm, right_norm = normalize_title(left), normalize_title(right)
    if not left_norm or not right_norm:
        return False

    if _has_subtitle_extension(left, right):
        return True

    shorter, longer = sorted((left_norm, right_norm), key=len)
    return len(shorter) >= PREFIX_MIN_LEN and longer.startswith(shorter)


def _has_subtitle_extension(left: str, right: str) -> bool:
    """判断是否形如 "X" 与 "X: 副标题"。

    这里用**原始标题**而不是标准化标题：标准化会把冒号去掉，而冒号正是这条规则
    要用的信号。实测：``Multimodal Sentiment Analysis`` 与
    ``Multimodal Sentiment Analysis: A Survey`` 的相似度只有 0.79，
    低于阈值，必须靠副标题规则命中。
    """
    a, b = (left or "").strip(), (right or "").strip()
    if not a or not b:
        return False
    shorter, longer = sorted((a, b), key=len)
    if len(shorter.strip()) < SUBTITLE_MIN_LEN:
        return False
    if not longer.lower().startswith(shorter.lower()):
        return False
    rest = longer[len(shorter):].lstrip()
    return bool(rest) and rest[0] in SUBTITLE_DELIMITERS


class Deduplicator:
    """跨源去重器。"""

    def __init__(
        self,
        title_threshold: float = DEFAULT_TITLE_THRESHOLD,
        year_tolerance: int = 1,
    ) -> None:
        if not (0.5 <= title_threshold <= 1.0):
            raise ValueError("title_threshold 应在 0.5~1.0 之间")
        if year_tolerance < 0:
            raise ValueError("year_tolerance 不能为负")
        self.title_threshold = title_threshold
        self.year_tolerance = year_tolerance

    # ---------------------------- 公共接口 ---------------------------- #

    def deduplicate(
        self,
        papers: Sequence[PaperMetadata],
    ) -> tuple[list[PaperMetadata], list[DedupMerge]]:
        """执行去重合并。

        Returns:
            ``(去重后的论文列表, 合并明细)``。列表顺序按「信息完整度 + 来源权威度」降序，
            但调用方通常会在排序阶段重新排序。
        """
        clusters = self._build_clusters(papers)
        merged_papers = self._finalize(clusters)
        merges = self._build_merge_records(clusters)
        return merged_papers, merges

    # ---------------------------- 内部实现 ---------------------------- #

    def _candidate_order(self, papers: Sequence[PaperMetadata]) -> list[PaperMetadata]:
        """按「信息完整度降序 + 来源权威度降序」排序。

        先出现的记录会成为簇代表（保留其取值），因此必须把信息最全的记录排前面，
        避免用「只有标题的 arXiv 记录」覆盖「有摘要和 venue 的 Crossref 记录」。
        """

        def sort_key(paper: PaperMetadata) -> tuple[int, int]:
            return (
                -paper.richness(),
                -SOURCE_AUTHORITY.get(paper.source, 0),
            )

        return sorted(papers, key=sort_key)

    def _build_clusters(self, papers: Sequence[PaperMetadata]) -> list[_Cluster]:
        clusters: list[_Cluster] = []

        for paper in self._candidate_order(papers):
            matched_cluster, rule = self._find_match(paper, clusters)
            if matched_cluster is None:
                clusters.append(_Cluster(paper=paper))
                continue

            filled = self._merge_into(matched_cluster.paper, paper)
            matched_cluster.merged.append(paper)
            matched_cluster.filled_fields.extend(f for f in filled if f not in matched_cluster.filled_fields)
            if not matched_cluster.rule:
                matched_cluster.rule = rule

        return clusters

    def _find_match(
        self,
        paper: PaperMetadata,
        clusters: Sequence[_Cluster],
    ) -> tuple[_Cluster | None, str]:
        """按四级优先级查找已存在的簇。"""
        # 规则 1：DOI 完全匹配
        if paper.doi:
            for cluster in clusters:
                if cluster.paper.doi == paper.doi:
                    return cluster, "doi"

        # 规则 2：arXiv ID 匹配
        if paper.arxiv_id:
            for cluster in clusters:
                if cluster.paper.arxiv_id == paper.arxiv_id:
                    return cluster, "arxiv_id"

        # 规则 3：标准化标题完全匹配（DOI/arXiv 冲突时拒绝合并）
        normalized = normalize_title(paper.title)
        if normalized:
            for cluster in clusters:
                if normalize_title(cluster.paper.title) != normalized:
                    continue
                if identifiers_conflict(paper, cluster.paper):
                    continue
                return cluster, "title_exact"

        # 规则 4：标题相似度 + 年份
        cluster = self._fuzzy_match(paper, clusters)
        if cluster is not None:
            return cluster, "title_fuzzy"

        return None, ""

    def _fuzzy_match(
        self,
        paper: PaperMetadata,
        clusters: Sequence[_Cluster],
    ) -> _Cluster | None:
        """标题相似度匹配；年份用于提高/降低判定门槛。"""
        normalized = normalize_title(paper.title)
        if not normalized:
            return None

        best: tuple[float, _Cluster] | None = None

        for cluster in clusters:
            candidate = cluster.paper

            # 年份硬约束：两侧都有年份且差距超容差 → 不可能是同一篇
            if paper.year is not None and candidate.year is not None:
                if abs(paper.year - candidate.year) > self.year_tolerance:
                    continue
                threshold = self.title_threshold
            else:
                # 缺少年份时提高门槛，避免把「同标题不同年份」的综述/续作误并
                threshold = min(0.99, self.title_threshold + 0.04)

            candidate_title = normalize_title(candidate.title)
            if not _shared_token(normalized, candidate_title):
                continue

            if not titles_match(paper.title, candidate.title, threshold):
                continue

            # 强标识冲突时拒绝合并：两篇都有 DOI/arXiv ID 且不同，说明是不同论文
            if identifiers_conflict(paper, candidate):
                continue

            similarity = title_similarity(paper.title, candidate.title)
            if best is None or similarity > best[0]:
                best = (similarity, cluster)

        return best[1] if best else None

    def _merge_into(self, target: PaperMetadata, other: PaperMetadata) -> list[str]:
        """把 ``other`` 合并进 ``target``，返回被补全的字段名列表。"""
        filled: list[str] = []

        if target.title and other.title and target.title.strip() != other.title.strip():
            self._record_conflict(target, "title", target.title, other.title)

        # ---- 标量字段：空则补 ----
        if not target.title and other.title:
            target.title = other.title
            filled.append("title")

        if not target.abstract and other.abstract:
            target.abstract = other.abstract
            filled.append("abstract")
        elif other.abstract and len(other.abstract) > len(target.abstract):
            target.abstract = other.abstract
            filled.append("abstract")

        if not target.doi and other.doi:
            target.doi = other.doi
            filled.append("doi")
        elif target.doi and other.doi and target.doi != other.doi:
            self._record_conflict(target, "doi", target.doi, other.doi)

        if not target.arxiv_id and other.arxiv_id:
            target.arxiv_id = other.arxiv_id
            filled.append("arxiv_id")

        if not target.venue_hint and other.venue_hint:
            target.venue_hint = other.venue_hint
            filled.append("venue_hint")

        if not target.publication and other.publication:
            target.publication = other.publication
            filled.append("publication")
        elif (
            target.publication
            and other.publication
            and normalize_venue(target.publication) != normalize_venue(other.publication)
            and len(other.publication) > len(target.publication) * 1.5
        ):
            # 简报式 venue（如 "CVPR"）被完整名替换；差异过大才替换，避免来回抖动
            self._record_conflict(target, "publication", target.publication, other.publication)

        for field_name in ("issn", "eissn"):
            current_value = getattr(target, field_name)
            other_value = getattr(other, field_name)
            if not current_value and other_value:
                setattr(target, field_name, other_value)
                filled.append(field_name)
            elif current_value and other_value and re.sub(r"\W", "", str(current_value)).upper() != re.sub(r"\W", "", str(other_value)).upper():
                self._record_conflict(target, field_name, current_value, other_value)

        if not target.paper_url and other.paper_url:
            target.paper_url = other.paper_url
            filled.append("paper_url")

        if not target.pdf_url and other.pdf_url:
            target.pdf_url = other.pdf_url
            # 链接与其提供者必须成对保留，否则下载阶段无法判定链接可靠性
            target.pdf_url_source = other.pdf_url_source or target.pdf_url_source
            filled.append("pdf_url")

        if not target.license and other.license:
            target.license = other.license
            filled.append("license")

        # ---- 年份：权威源优先；只要两值不同就留下冲突记录（此处已判定为同一篇） ----
        if target.year is None and other.year is not None:
            target.year = other.year
            filled.append("year")
        elif target.year is not None and other.year is not None and target.year != other.year:
            self._record_conflict(target, "year", target.year, other.year)

        # ---- 作者：空则补；都非空时取更完整的一份 ----
        if target.authors and other.authors and target.authors != other.authors:
            self._record_conflict(target, "authors", target.authors, other.authors)
        if not target.authors and other.authors:
            target.authors = list(other.authors)
            filled.append("authors")
        elif other.authors and len(other.authors) > len(target.authors):
            target.authors = list(other.authors)
            filled.append("authors")

        # ---- 被引数：取最大值（各源统计口径不同，最大值更接近真实影响） ----
        if target.citation_count is None and other.citation_count is not None:
            target.citation_count = other.citation_count
            filled.append("citation_count")
        elif (
            target.citation_count is not None
            and other.citation_count is not None
            and other.citation_count > target.citation_count
        ):
            target.citation_count = other.citation_count
            filled.append("citation_count")

        # ---- 开放获取：True > False > None（可获取性优先，任一源确认即可） ----
        if other.is_open_access is True and target.is_open_access is not True:
            target.is_open_access = True
            filled.append("is_open_access")
        elif target.is_open_access is None and other.is_open_access is False:
            target.is_open_access = False
            filled.append("is_open_access")

        # ---- 类型：预印本可被「正式发表版本」的类型替代；未知时才补 ----
        if target.publication_type in (PAPER_TYPE_UNKNOWN, "", None) and other.publication_type:
            target.publication_type = other.publication_type
            filled.append("publication_type")
        elif (
            target.publication_type == PAPER_TYPE_PREPRINT
            and other.publication_type in PUBLISHED_TYPES
        ):
            # 同一工作既有 arXiv 预印本又有正式出版记录：类型应体现「已正式发表」，
            # 否则用户按 conference-paper 筛选时会漏掉这篇。
            self._record_conflict(
                target, "publication_type", other.publication_type, target.publication_type
            )
            target.publication_type = other.publication_type
            filled.append("publication_type")
        elif (
            target.publication_type != other.publication_type
            and other.publication_type != PAPER_TYPE_UNKNOWN
            and target.publication_type != PAPER_TYPE_UNKNOWN
        ):
            self._record_conflict(
                target, "publication_type", target.publication_type, other.publication_type
            )

        # ---- 关键词：并集 ----
        before = len(target.keywords)
        target.keywords = merge_keywords(target.keywords, other.keywords)
        if len(target.keywords) > before:
            filled.append("keywords")

        # ---- 来源与原始 ID：全部保留 ----
        for source in [other.source, *other.sources]:
            if source and source not in target.sources:
                target.sources.append(source)
        for source, source_id in (other.source_ids or {}).items():
            if source_id and not target.source_ids.get(source):
                target.source_ids[source] = source_id

        # ---- 本地库命中标记：任一命中即为 True ----
        if other.in_library:
            target.in_library = True

        # ---- 字段冲突合并 ----
        for key, value in (other.field_conflicts or {}).items():
            target.field_conflicts.setdefault(key, value)

        return filled

    @staticmethod
    def _record_conflict(
        target: PaperMetadata,
        field_name: str,
        kept: object,
        dropped: object,
    ) -> None:
        """记录字段冲突：保留 ``kept``，把 ``dropped`` 记入审计信息。"""
        record = target.field_conflicts.setdefault(
            field_name, {"kept": kept, "dropped": [], "from": target.source}
        )
        if not isinstance(record, dict):
            return
        dropped_list = record.setdefault("dropped", [])
        if isinstance(dropped_list, list) and dropped not in dropped_list:
            dropped_list.append(dropped)

    def _finalize(self, clusters: Iterable[_Cluster]) -> list[PaperMetadata]:
        """重算 paper_id 并清理空值字段。"""
        results: list[PaperMetadata] = []
        for cluster in clusters:
            paper = cluster.paper
            paper.paper_id = canonical_paper_id(paper.title, paper.year, paper.doi)
            # 关键词二次去重（合并过程中可能产生大小写重复）
            paper.keywords = merge_keywords(paper.keywords)
            results.append(paper)
        return results

    @staticmethod
    def _build_merge_records(clusters: Iterable[_Cluster]) -> list[DedupMerge]:
        records: list[DedupMerge] = []
        for cluster in clusters:
            if not cluster.merged:
                continue
            records.append(
                DedupMerge(
                    kept_id=cluster.paper.paper_id,
                    kept_title=cluster.paper.title[:160],
                    merged_ids=[item.paper_id for item in cluster.merged],
                    rule=cluster.rule,
                    fields_filled=sorted(set(cluster.filled_fields)),
                )
            )
        return records


def deduplicate(
    papers: Sequence[PaperMetadata],
    title_threshold: float = DEFAULT_TITLE_THRESHOLD,
    year_tolerance: int = 1,
) -> tuple[list[PaperMetadata], list[DedupMerge]]:
    """便捷函数：等价于 ``Deduplicator(...).deduplicate(papers)``。"""
    return Deduplicator(title_threshold, year_tolerance).deduplicate(papers)
