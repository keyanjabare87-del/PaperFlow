"""证据收集：从向量库取原文分块，并解析出所属论文。

为什么不用 ``app.rag.retriever.search_papers``：

1. 它不返回 ``paper_id``，只有文件名 ``source``；而"限定在某篇论文里提问"必须靠
   paper_id 过滤（同名的 PDF 不止一个）。
2. 它不能按论文范围过滤，单篇深度阅读会混进别的论文。
3. 老向量（阶段 6 实测有 122/175 条）没有 ``paper_id`` 字段，只能靠
   ``file_path`` 反查——``PathIndex``（阶段 6）已经实现了这套归属解析。

因此这里用同一个向量库（``app.rag.vector_store``），经由
``ChromaVectorIndex`` + ``PathIndex`` 取证据，**没有另建索引**。
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Sequence

from data.database.paper_registry import DB_PATH, PaperRegistry

from app.library.library_service import PathIndex
from app.library.vector_index import ChromaVectorIndex, ChunkHit, VectorIndexError

from .schemas import Evidence

#: 展示用片段的最大长度
MAX_QUOTE_CHARS = 600


def _squash(text: str, limit: int = MAX_QUOTE_CHARS) -> str:
    """折叠空白供展示（保留原文用词，不改写）。"""
    value = " ".join((text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


class EvidenceRetriever:
    """向量证据检索。

    Args:
        registry: 论文登记表（用于把分块映射回论文标题）。
        vector_index: 向量索引；None 表示按 ``chroma_dir`` 懒构造。
        chroma_dir: 指定 Chroma 目录（隔离验证/副本库用）。
    """

    def __init__(
        self,
        registry: Any = None,
        vector_index: Any = None,
        chroma_dir: str | Path | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        self.registry = registry if registry is not None else PaperRegistry(db_path or DB_PATH)
        self.vector_index = (
            vector_index if vector_index is not None else ChromaVectorIndex(persist_dir=chroma_dir)
        )
        self.last_error = ""
        # Phase 5（O-C5）：collect 结果 TTL 缓存（键含查询/范围/k/阈值）。
        # 证据分块与嵌入均确定性，TTL 只防"文献库变更后短窗口内误用"；60s 足够覆盖前端重复提问。
        self._collect_cache: dict[str, tuple[float, float, list[Evidence]]] = {}
        self._collect_ttl = 60.0

    # ---------------------------- 基础信息 ---------------------------- #

    def papers(self) -> dict[str, dict[str, Any]]:
        return {str(item["paper_id"]): item for item in self.registry.list_papers()}

    def titles(self) -> dict[str, str]:
        return {
            paper_id: str(item.get("title") or "")
            for paper_id, item in self.papers().items()
        }

    def title_of(self, paper_id: str) -> str:
        paper = self.registry.get_paper(paper_id)
        return str((paper or {}).get("title") or "")

    # ---------------------------- 检索 ---------------------------- #

    def collect(
        self,
        query: str,
        k: int = 6,
        paper_ids: Sequence[str] | None = None,
        min_score: float = 0.0,
    ) -> list[Evidence]:
        """检索证据（带 60s TTL 缓存，O-C5）。

        Args:
            query: 检索内容（自然语言问题即可）。
            k: 最多返回多少条证据。
            paper_ids: 限定论文范围；None 表示全库。
            min_score: 相似度下限。

        Returns:
            按相关度降序、ID 为 E1..En 的证据列表。向量库异常时返回空列表，
            原因记在 ``last_error``——**不抛异常**，让上层能明确回答"未找到依据"。
        """
        cache_key = self._collect_cache_key(query, paper_ids, k, min_score)
        now = time.monotonic()
        hit = self._collect_cache.get(cache_key)
        if hit is not None and now - hit[0] < self._collect_ttl:
            self.last_error = ""
            return hit[2]
        self.last_error = ""
        if not (query or "").strip() or k <= 0:
            return []

        allowed = {str(item) for item in paper_ids} if paper_ids else None

        try:
            # 指定论文时把范围下推到向量库：先全库 top-k 再内存过滤，
            # 会把目标论文的分块整段挤掉（实测中文问句命中为空）。
            hits = self.vector_index.search(
                query,
                k=max(k * 4, 12),
                score_threshold=min_score,
                paper_ids=list(allowed) if allowed else None,
            )
        except VectorIndexError as exc:
            self.last_error = str(exc)
            return []

        papers = self.papers()
        index = PathIndex.build(papers.values())

        seen: dict[tuple[str, int | None, int | None], Evidence] = {}
        for hit in hits:
            paper_id = self._resolve(hit, index, papers)
            if not paper_id:
                continue
            if allowed is not None and paper_id not in allowed:
                continue
            key = (paper_id, hit.page, _as_int(hit.metadata.get("chunk_index")))
            current = seen.get(key)
            if current is not None and current.score >= hit.score:
                continue
            seen[key] = self._to_evidence(paper_id, papers, hit)

        ordered = sorted(seen.values(), key=lambda item: item.score, reverse=True)[:k]
        for position, item in enumerate(ordered, start=1):
            item.evidence_id = f"E{position}"
        self._collect_cache[cache_key] = (time.monotonic(), time.monotonic(), ordered)
        if len(self._collect_cache) > 128:
            oldest = min(self._collect_cache.items(), key=lambda kv: kv[1][0])
            self._collect_cache.pop(oldest[0], None)
        return ordered

    @staticmethod
    def _collect_cache_key(
        query: str,
        paper_ids: Sequence[str] | None,
        k: int,
        min_score: float,
    ) -> str:
        import hashlib

        payload = json.dumps(
            {
                "q": " ".join((query or "").split()),
                "ids": sorted(str(i) for i in paper_ids) if paper_ids else [],
                "k": k,
                "min_score": min_score,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]

    def _resolve(
        self,
        hit: ChunkHit,
        index: PathIndex,
        papers: dict[str, dict[str, Any]],
    ) -> str | None:
        if hit.paper_id and hit.paper_id in papers:
            return hit.paper_id
        return index.resolve(hit.file_path, hit.source)

    @staticmethod
    def _to_evidence(
        paper_id: str,
        papers: dict[str, dict[str, Any]],
        hit: ChunkHit,
    ) -> Evidence:
        paper = papers.get(paper_id) or {}
        return Evidence(
            evidence_id="",
            paper_id=paper_id,
            title=str(paper.get("title") or ""),
            page=hit.page,
            content=hit.text,
            quote=_squash(hit.text),
            chunk_index=_as_int(hit.metadata.get("chunk_index")),
            score=hit.score,
            source=str(hit.source or ""),
        )


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def evidence_from_text(
    paper_id: str,
    title: str,
    page: int | None,
    text: str,
    evidence_id: str = "E1",
) -> Evidence:
    """把一段已知原文（如章节正文）包装成证据。

    用于单篇深度阅读：章节内容本来就来自本论文，不需要再检索一次；
    但它同样要经过引用校验，才能把模型"抄错"的内容挡在外面。
    """
    return Evidence(
        evidence_id=evidence_id,
        paper_id=paper_id,
        title=title,
        page=page,
        content=text or "",
        quote=_squash(text or ""),
        chunk_index=None,
        score=1.0,
        source="section",
    )


def merge_evidence(groups: Iterable[Sequence[Evidence]], k: int | None = None) -> list[Evidence]:
    """合并多组证据，**按相关度重排**并重排 ID。

    历史实现保持"组内顺序、跨组追加"，结果第二组（中文问句的英文翻译检索）
    永远排在第一组之后；当第一组已经凑满 k 条时，翻译检索的高分证据被整段截掉，
    中文问句的增强等于没做（实测：Adam 段落 p7 在翻译检索里排第 1，合并后却消失）。

    现在按 ``score`` 降序合并；分数相同则保持原始先后（稳定排序）。
    跨查询的相似度来自同一个嵌入空间，可以直接比较。
    """
    merged: list[Evidence] = []
    seen: set[tuple[str, int | None, str]] = set()
    for group in groups:
        for item in group:
            key = (item.paper_id, item.page, item.content[:80])
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    # 稳定排序：分数高的在前，同分保持组内原顺序
    merged.sort(key=lambda item: -float(item.score or 0.0))
    if k is not None:
        merged = merged[:k]
    # 重新编号必须**复制**而不是就地改：``groups`` 里的 Evidence 可能来自
    # ``EvidenceRetriever._collect_cache``（60s TTL）。就地改会污染缓存对象——
    # 下次缓存命中拿到的对象带着上一次合并的编号，与本次 prompt 里的编号不一致。
    return [replace(item, evidence_id=f"E{position}") for position, item in enumerate(merged, start=1)]


def registry_db_path(registry: Any) -> Path:
    return Path(getattr(registry, "db_path", DB_PATH))


def _unused(_: sqlite3.Connection) -> None:  # pragma: no cover - 仅用于类型检查占位
    return None
