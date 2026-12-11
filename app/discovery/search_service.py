"""多源检索编排：并发召回 → 去重 → 筛选 → 排序 → 保存候选。

流程与职责
----------
1. **并发召回**：每个源独立线程、独立 HTTP 客户端（各自限流），单源失败不影响整体。
2. **去重**：委托 :class:`~app.discovery.deduplicator.Deduplicator`（四级规则 + 字段级合并）。
3. **筛选**：年份、作者、期刊/会议、类型、OA、被引下限；**逐条记录丢弃原因**。
4. **排序**：可解释的加权得分（相关度 / 被引 / 时效 / 可获取性），不使用模型打分。
5. **本地库比对**：只读比对现有 `papers` 表（按标准化标题），标记 ``in_library``。
6. **保存候选**：仅写 ``data/candidates/``，**不下载 PDF、不写 `papers` 表、不写向量库**。

排序为何不用 LLM/向量：
    检索阶段要**快、可复现、可解释**。加权得分每一项都有明确含义，
    用户能看懂「为什么这条排在前面」；引入向量相似度会让排序不可复现且更慢。
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Callable, Iterable, Sequence

from .candidate_store import CandidateStore
from .config import DiscoveryConfig
from .deduplicator import Deduplicator
from .http_client import ApiError
from .schemas import (
    ALL_SOURCES,
    SOURCE_ARXIV,
    SOURCE_CROSSREF,
    SOURCE_OPENALEX,
    SOURCE_OPENREVIEW,
    SOURCE_SEMANTIC_SCHOLAR,
    FilterDrop,
    PaperMetadata,
    SearchQuery,
    SearchResult,
    SourceError,
    SourceStat,
    make_run_id,
    normalize_person_name,
    normalize_title,
    normalize_venue,
)

#: 排序权重（合计 1.0）。调整时请同步更新文档与测试。
RANK_WEIGHTS = {
    "relevance": 0.45,
    "citations": 0.25,
    "recency": 0.20,
    "accessibility": 0.10,
}

#: 召回量相对最终条数的放大系数（为去重与本地筛选留余量）
FETCH_FACTOR = 2.0

#: 单源召回上限（防止一次检索打爆配额）
MAX_FETCH_PER_SOURCE = 100

#: 判断「相关」时忽略的极短词
MIN_TOKEN_LEN = 3

#: 时效性衰减窗口（年）：超过该年限的论文时效得分归零
RECENCY_WINDOW_YEARS = 15

ProgressCallback = Callable[[str], None]


class SearchService:
    """论文检索服务（对外唯一入口）。"""

    def __init__(
        self,
        config: DiscoveryConfig | None = None,
        clients: dict[str, object] | None = None,
        store: CandidateStore | None = None,
        deduplicator: Deduplicator | None = None,
    ) -> None:
        self.config = config or DiscoveryConfig.from_env()
        self.store = store or CandidateStore(self.config.candidates_dir)
        self.deduplicator = deduplicator or Deduplicator()
        self.notes: list[str] = []
        self._clients = clients if clients is not None else self._build_clients()
        # Phase 5（O-C3）：学术搜索缓存。键 = 全部检索条件；TTL 由环境变量控制（默认 1h）。
        self._response_cache: dict[str, tuple[float, SearchResult]] = {}
        self._cache_lock = threading.Lock()

    # ---------------------------- 客户端装配 ---------------------------- #

    def _build_clients(self) -> dict[str, object]:
        """按需导入并实例化各源客户端。

        延迟导入的原因：某个源的依赖或配置有问题时，不应导致整个模块无法 import。
        """
        clients: dict[str, object] = {}

        from .arxiv_client import ArxivClient
        from .crossref import CrossrefClient
        from .openalex import OpenAlexClient
        from .openreview_client import OpenReviewClient
        from .semantic_scholar import SemanticScholarClient

        factories = {
            SOURCE_SEMANTIC_SCHOLAR: SemanticScholarClient,
            SOURCE_OPENALEX: OpenAlexClient,
            SOURCE_ARXIV: ArxivClient,
            SOURCE_CROSSREF: CrossrefClient,
            SOURCE_OPENREVIEW: OpenReviewClient,
        }

        for name, factory in factories.items():
            if (
                name == SOURCE_SEMANTIC_SCHOLAR
                and not self.config.s2_api_key
                and not self.config.allow_s2_anonymous
            ):
                # 匿名池从本机实测立刻 429（无 Retry-After，退避无效）：
                # 不再每次检索都白等 3 次退避，直接跳过并给出可操作提示。
                self.notes.append(
                    "Semantic Scholar 未配置 S2_API_KEY：匿名访问实测 HTTP 429，已跳过。"
                    "配置 S2_API_KEY（或显式设置 PAPERFLOW_ALLOW_S2_ANONYMOUS=1）后可启用。"
                )
                continue
            try:
                clients[name] = factory(self.config)
            except Exception as exc:  # pragma: no cover - 装配失败极少见
                self.notes.append(f"数据源 {name} 初始化失败，已跳过：{exc}")

        return clients

    # ---------------------------- 主流程 ---------------------------- #

    def search(
        self,
        query: SearchQuery,
        save: bool = True,
        progress: ProgressCallback | None = None,
        deadline: float | None = None,
    ) -> SearchResult:
        """执行一次完整检索。

        Args:
            query: 检索条件（构造时已做参数校验）。
            save: 是否把候选写入 ``data/candidates/``（默认 True）。
            progress: 进度回调（收到一行可读文本），用于 CLI 实时输出。
            deadline: ``time.monotonic()`` 截止时刻。超过后**不再保存候选**。
                用于 API 的同步超时场景：``_run_with_timeout`` 超时后 worker 线程
                无法强制终止，会继续跑完；此时若仍写 ``data/candidates/*.json``，
                用户重试就会产生重复候选文件（而非 POT-01）。
        """
        started = time.monotonic()
        cache_key = self._cache_key(query)
        cached = self._cache_get(cache_key)
        if cached is not None:
            self._emit(progress, "[缓存] 命中检索缓存（未发起外部请求）")
            return cached

        notes: list[str] = list(self.notes)
        run_id = make_run_id(query.topic)

        self._emit(progress, f"[1/6] 检索主题：{query.topic}｜来源：{', '.join(query.effective_sources)}")

        raw_papers, stats, errors = self._fetch_all(query, progress)

        self._emit(
            progress,
            f"[2/6] 召回 {len(raw_papers)} 条原始记录"
            + (f"，{len(errors)} 个源失败" if errors else ""),
        )

        deduped, merges = self.deduplicator.deduplicate(raw_papers)
        self._emit(
            progress,
            f"[3/6] 去重后 {len(deduped)} 条（合并 {len(merges)} 组）",
        )

        kept, drops = self._apply_filters(deduped, query)
        self._emit(progress, f"[4/6] 条件筛选后 {len(kept)} 条（筛除 {len(drops)} 条）")

        library_note = self._annotate_in_library(kept)
        if library_note:
            notes.append(library_note)

        ranked = self._rank(kept, query)
        ranked = self._sort(ranked, query.sort_by)[: query.limit]
        self._emit(progress, f"[5/6] 排序完成，返回前 {len(ranked)} 条")

        result = SearchResult(
            run_id=run_id,
            query=query,
            papers=ranked,
            source_stats=stats,
            errors=errors,
            raw_count=len(raw_papers),
            deduped_count=len(deduped),
            merges=merges,
            drops=drops,
            notes=notes,
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

        expired = deadline is not None and time.monotonic() > deadline
        if expired:
            notes.append("检索已超过调用方截止时间，跳过保存候选（避免重复候选文件）")

        if save and not expired:
            path = self.store.save(result)
            self._emit(progress, f"[6/6] 候选已保存：{path}")
        elif expired:
            self._emit(progress, "[6/6] 已超过截止时间，跳过保存")
        else:
            self._emit(progress, "[6/6] 已跳过保存（--no-save）")

        elapsed = time.monotonic() - started
        self._emit(progress, f"完成，用时 {elapsed:.1f}s")
        if not expired:
            self._cache_put(cache_key, result)
        return result

    # ---------------------------- 步骤实现 ---------------------------- #

    def _fetch_all(
        self,
        query: SearchQuery,
        progress: ProgressCallback | None = None,
    ) -> tuple[list[PaperMetadata], list[SourceStat], list[SourceError]]:
        """并发调用各源，返回 (原始记录, 统计, 错误)。"""
        sources = [s for s in query.effective_sources if s in self._clients]
        missing = [s for s in query.effective_sources if s not in self._clients]
        if missing:
            self.notes.append(f"以下数据源不可用，已跳过：{', '.join(missing)}")

        per_source_limit = min(
            MAX_FETCH_PER_SOURCE,
            int(max(query.limit * FETCH_FACTOR, 15)),
        )
        # 作者/期刊为本地过滤，容易滤掉大量结果，需放大召回量
        if query.authors or query.venue:
            per_source_limit = min(MAX_FETCH_PER_SOURCE, int(per_source_limit * 2))

        papers: list[PaperMetadata] = []
        stats: list[SourceStat] = []
        errors: list[SourceError] = []

        def run_one(source: str) -> tuple[str, list[PaperMetadata], SourceStat, SourceError | None]:
            client = self._clients[source]
            began = time.monotonic()
            http = getattr(client, "http", None)
            requests_before = http.stats.requests_made if http is not None else 0
            try:
                fetched = client.search(query, limit=per_source_limit)  # type: ignore[attr-defined]
                elapsed = time.monotonic() - began
                requests_made = (
                    http.stats.requests_made - requests_before if http is not None else 0
                )
                stat = SourceStat(
                    source=source,
                    fetched=len(fetched),
                    normalized=len(fetched),
                    requests_made=requests_made,
                    elapsed_seconds=round(elapsed, 2),
                )
                return source, fetched, stat, None
            except ApiError as exc:
                elapsed = time.monotonic() - began
                error = SourceError(
                    source=source,
                    error_type=exc.error_type,
                    message=exc.message,
                    retryable=exc.retryable,
                    elapsed_seconds=round(elapsed, 2),
                )
                requests_made = (
                    http.stats.requests_made - requests_before if http is not None else 0
                )
                return (
                    source,
                    [],
                    SourceStat(
                        source=source,
                        requests_made=requests_made,
                        elapsed_seconds=round(elapsed, 2),
                    ),
                    error,
                )
            except Exception as exc:  # 单源异常不应拖垮整体
                elapsed = time.monotonic() - began
                error = SourceError(
                    source=source,
                    error_type=type(exc).__name__,
                    message=str(exc)[:300],
                    retryable=False,
                    elapsed_seconds=round(elapsed, 2),
                )
                requests_made = (
                    http.stats.requests_made - requests_before if http is not None else 0
                )
                return (
                    source,
                    [],
                    SourceStat(
                        source=source,
                        requests_made=requests_made,
                        elapsed_seconds=round(elapsed, 2),
                    ),
                    error,
                )

        if not sources:
            return [], stats, errors

        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            futures = {pool.submit(run_one, source): source for source in sources}
            collected = {}
            for future in futures:
                collected[futures[future]] = future.result()

        # 按 ALL_SOURCES 顺序汇总，保证输出稳定（并发完成顺序不确定）
        for source in ALL_SOURCES:
            if source not in collected:
                continue
            _, fetched, stat, error = collected[source]
            papers.extend(fetched)
            stats.append(stat)
            if error is not None:
                errors.append(error)
                self._emit(progress, f"  · {source}: 失败（{error.error_type}）{error.message[:120]}")
            else:
                self._emit(progress, f"  · {source}: {stat.fetched} 条 / {stat.elapsed_seconds}s")

        return papers, stats, errors

    def _apply_filters(
        self,
        papers: Sequence[PaperMetadata],
        query: SearchQuery,
    ) -> tuple[list[PaperMetadata], list[FilterDrop]]:
        """按条件筛选，逐条记录丢弃原因。"""
        kept: list[PaperMetadata] = []
        drops: list[FilterDrop] = []

        for paper in papers:
            reason = self._drop_reason(paper, query)
            if reason:
                drops.append(
                    FilterDrop(paper_id=paper.paper_id, title=paper.title[:120], reason=reason)
                )
            else:
                kept.append(paper)
        return kept, drops

    def _drop_reason(self, paper: PaperMetadata, query: SearchQuery) -> str | None:
        """返回丢弃原因；None 表示保留。"""
        # 年份
        if query.year_from is not None or query.year_to is not None:
            if paper.year is None:
                return "year_missing"
            if query.year_from is not None and paper.year < query.year_from:
                return f"year_before_{query.year_from}"
            if query.year_to is not None and paper.year > query.year_to:
                return f"year_after_{query.year_to}"

        # 作者（任一命中即可）
        if query.authors:
            if not self._match_authors(paper, query.authors):
                return "author_mismatch"

        # 期刊/会议
        if query.venue:
            if not self._match_venue(paper, query.venue):
                return "venue_mismatch"

        # 类型
        if query.paper_type:
            if paper.publication_type != query.paper_type:
                return f"type_{paper.publication_type}"

        # 开放获取
        if query.open_access_only and paper.is_open_access is not True:
            return "not_open_access"

        # 被引下限（未知视为 0）
        if query.min_citation_count is not None:
            if (paper.citation_count or 0) < query.min_citation_count:
                return "citation_below_threshold"

        return None

    @staticmethod
    def _match_authors(paper: PaperMetadata, wanted: Iterable[str]) -> bool:
        """作者匹配：标准化后双向子串匹配（支持 "Zhou" 命中 "Zhou, Jiasheng"）。"""
        candidates = [normalize_person_name(name) for name in wanted if name.strip()]
        if not candidates:
            return True
        authors = [normalize_person_name(name) for name in paper.authors]
        for candidate in candidates:
            for author in authors:
                if candidate in author or author in candidate:
                    return True
        return False

    @staticmethod
    def _match_venue(paper: PaperMetadata, wanted: str) -> bool:
        """期刊/会议匹配：标准化后双向子串匹配（支持 "CVPR" 命中全称）。"""
        target = normalize_venue(wanted)
        if not target:
            return True
        if not paper.publication:
            return False
        actual = normalize_venue(paper.publication)
        return target in actual or actual in target

    def _annotate_in_library(self, papers: Sequence[PaperMetadata]) -> str | None:
        """只读比对本地 `papers` 表，标记 ``in_library``。

        只按标准化标题比对：本地表没有 DOI/arXiv 字段，无法做标识级比对。
        比对失败不影响检索结果，仅记一条提示。
        """
        try:
            from data.database.paper_registry import PaperRegistry

            local_titles = {
                normalize_title(paper.get("title") or "")
                for paper in PaperRegistry().list_papers()
            }
        except Exception as exc:  # 库不存在/被占用/表结构不一致
            return f"本地文献库比对不可用（{type(exc).__name__}），in_library 全部置 False"

        local_titles.discard("")
        for paper in papers:
            paper.in_library = normalize_title(paper.title) in local_titles
        return None

    # ---------------------------- 排序 ---------------------------- #

    def _rank(
        self,
        papers: Sequence[PaperMetadata],
        query: SearchQuery,
    ) -> list[PaperMetadata]:
        """计算可解释的排序得分并写回 ``rank_score`` / ``rank_signals``。"""
        tokens = self._query_tokens(query.topic)
        max_citations = max((p.citation_count or 0 for p in papers), default=0)
        current_year = datetime.now(timezone.utc).year

        for paper in papers:
            relevance = self._relevance(paper, tokens)
            citations = self._citation_score(paper, max_citations)
            recency = self._recency_score(paper, current_year)
            accessibility = self._accessibility_score(paper)

            signals = {
                "relevance": round(relevance, 4),
                "citations": round(citations, 4),
                "recency": round(recency, 4),
                "accessibility": round(accessibility, 4),
            }
            score = sum(RANK_WEIGHTS[name] * value for name, value in signals.items())

            paper.rank_signals = signals
            paper.rank_score = round(score, 4)

        return list(papers)

    @staticmethod
    def _query_tokens(topic: str) -> list[str]:
        """主题分词：小写、去标点、去极短词、去重（保持顺序）。"""
        raw = re.split(r"[^\w\u4e00-\u9fff]+", topic.lower())
        tokens: list[str] = []
        for token in raw:
            token = token.strip()
            if len(token) < MIN_TOKEN_LEN:
                continue
            if token not in tokens:
                tokens.append(token)
        return tokens

    def _relevance(self, paper: PaperMetadata, tokens: Sequence[str]) -> float:
        """相关度：标题命中权重 0.7，正文（摘要+关键词）命中权重 0.3。"""
        if not tokens:
            return 0.0

        title = (paper.title or "").lower()
        body = " ".join([paper.abstract or "", " ".join(paper.keywords)]).lower()

        title_hits = sum(1 for token in tokens if token in title)
        body_hits = sum(1 for token in tokens if token in body)

        return min(
            1.0,
            0.7 * (title_hits / len(tokens)) + 0.3 * (body_hits / len(tokens)),
        )

    @staticmethod
    def _citation_score(paper: PaperMetadata, max_citations: int) -> float:
        """被引得分：对数压缩后按当前结果集最大值归一化（避免被单篇高被引拉平）。"""
        if not max_citations or paper.citation_count is None:
            return 0.0
        denominator = math.log1p(max_citations)
        if denominator <= 0:
            return 0.0
        return min(1.0, math.log1p(max(paper.citation_count, 0)) / denominator)

    @staticmethod
    def _recency_score(paper: PaperMetadata, current_year: int) -> float:
        """时效得分：线性衰减，超过窗口归零；年份未知给中性 0.3。"""
        if paper.year is None:
            return 0.3
        age = max(0, current_year - paper.year)
        if age >= RECENCY_WINDOW_YEARS:
            return 0.0
        return 1.0 - age / RECENCY_WINDOW_YEARS

    @staticmethod
    def _accessibility_score(paper: PaperMetadata) -> float:
        """可获取性得分：确认 OA 且有 PDF 链接得 1.0，仅有 PDF 链接 0.5。"""
        if paper.is_open_access is True and paper.pdf_url:
            return 1.0
        if paper.pdf_url:
            return 0.5
        if paper.is_open_access is True:
            return 0.5
        return 0.0

    @staticmethod
    def _sort(papers: Sequence[PaperMetadata], sort_by: str) -> list[PaperMetadata]:
        """按指定方式排序；未知值统一按相关度处理。"""
        if sort_by == "citations":
            return sorted(
                papers,
                key=lambda p: (-(p.citation_count or 0), -p.rank_score, -(p.year or 0)),
            )
        if sort_by == "year":
            return sorted(
                papers,
                key=lambda p: (-(p.year or 0), -p.rank_score, -(p.citation_count or 0)),
            )
        return sorted(
            papers,
            key=lambda p: (-p.rank_score, -(p.citation_count or 0), -(p.year or 0)),
        )

    # ---------------------------- 辅助 ---------------------------- #

    def _cache_key(self, query: SearchQuery) -> str:
        import hashlib

        payload = json.dumps(query.describe(), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]

    def _cache_ttl(self) -> float:
        import os

        raw = os.environ.get("PAPERFLOW_SEARCH_CACHE_TTL", "").strip()
        try:
            return max(0.0, float(raw)) if raw else 3600.0
        except ValueError:
            return 3600.0

    def _cache_get(self, key: str) -> SearchResult | None:
        now = time.monotonic()
        with self._cache_lock:
            hit = self._response_cache.get(key)
            if hit is None:
                return None
            expires, result = hit
            if now >= expires:
                self._response_cache.pop(key, None)
                return None
            return result

    def _cache_put(self, key: str, result: SearchResult) -> None:
        ttl = self._cache_ttl()
        if ttl <= 0:
            return
        with self._cache_lock:
            self._response_cache[key] = (time.monotonic() + ttl, result)
            if len(self._response_cache) > 64:
                oldest = min(self._response_cache.items(), key=lambda kv: kv[1][0])
                self._response_cache.pop(oldest[0], None)

    @staticmethod
    def _emit(progress: ProgressCallback | None, message: str) -> None:
        if progress is not None:
            progress(message)


def search(
    query: SearchQuery,
    save: bool = True,
    config: DiscoveryConfig | None = None,
    progress: ProgressCallback | None = None,
) -> SearchResult:
    """便捷函数：等价于 ``SearchService(config).search(query, save)``。"""
    return SearchService(config=config).search(query, save=save, progress=progress)
