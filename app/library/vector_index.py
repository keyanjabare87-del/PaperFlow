"""Chroma 向量库的一致性封装。

这一层存在的唯一理由：**向量库里的数据和 SQLite 不是天然对齐的**。
本项目实测（阶段 0 审计 + 阶段 6 复核）：

- ``paperflow_papers`` 集合共 175 条向量；
- 只有 53 条带 ``paper_id``（新管线写入的），其余 122 条来自更早的
  ``app/rag/library_manager.py``，元数据里只有 ``source`` / ``file_path``；
- 于是 ``delete(where={"paper_id": ...})`` 对这 122 条**完全无效**，
  删除论文后向量会残留，重新索引则产生第二份内容。

所以这里统一做三件事：

1. **删除要认多个键**：``paper_id`` 删一遍，``file_path`` 再删一遍（含规范路径），
   两者取并集才能覆盖新旧两种写入方式；
2. **chunk id 必须稳定**：``sha256(paper_id + page + chunk_index + text)``，
   与 ``PaperIngestionService._write_vectors`` 同一公式，重复索引只会命中同一 id；
3. **元数据可回填**：把缺 ``paper_id`` 的老向量按 ``file_path`` 认领到论文上，
   不回填就只能永远靠文件名猜归属。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Sequence

from app.core.paths import CHROMA_DIR as DEFAULT_CHROMA_DIR
from app.core.paths import PROJECT_ROOT
COLLECTION_NAME = "paperflow_papers"

#: 单次 get 的分页大小（Chroma 单次返回有上限，全量拉取必须分页）
PAGE_SIZE = 500


class VectorIndexError(RuntimeError):
    """向量库操作失败（调用方应中止后续写库动作，避免数据不一致）。"""


@dataclass
class ChunkHit:
    """一次语义检索命中的分块。"""

    text: str
    metadata: dict[str, Any]
    score: float = 0.0

    @property
    def paper_id(self) -> str | None:
        value = self.metadata.get("paper_id")
        return str(value) if value else None

    @property
    def file_path(self) -> str | None:
        value = self.metadata.get("file_path")
        return str(value) if value else None

    @property
    def source(self) -> str | None:
        value = self.metadata.get("source")
        return str(value) if value else None

    @property
    def page(self) -> int | None:
        value = self.metadata.get("page")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None


def make_chunk_id(metadata: dict[str, Any], text: str) -> str:
    """与阶段 2/3 的写入逻辑保持一致的分块 ID。

    用 ``paper_id + page + chunk_index + text`` 而不是随机 UUID：
    同一篇论文重复索引时，只有内容真的变了才会产生新 ID，未变的分块自动命中旧记录。
    """
    raw = (
        str(metadata.get("paper_id", ""))
        + str(metadata.get("page", ""))
        + str(metadata.get("chunk_index", ""))
        + text
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ChromaVectorIndex:
    """对 ``paperflow_papers`` 集合的受控访问。

    Args:
        store: 已构造的 ``langchain_chroma.Chroma``；None 表示按项目默认路径懒加载。
            注入是为了测试时能塞入内存实现，不必触碰真实向量库。
    """

    def __init__(
        self,
        store: Any = None,
        collection_name: str = COLLECTION_NAME,
        persist_dir: str | Path | None = None,
    ) -> None:
        self._store = store
        self.collection_name = collection_name
        #: 指定时自建客户端（用于隔离验证/副本库），None 表示用项目默认目录
        self.persist_dir = str(persist_dir) if persist_dir else None

    # ---------------------------- 基础设施 ---------------------------- #

    def store(self) -> Any:
        if self._store is None:
            try:
                if self.persist_dir:
                    from langchain_chroma import Chroma

                    # 复用 RAG 模块的嵌入函数，避免出现两套 embedding 配置
                    from app.rag.vector_store import embeddings

                    self._store = Chroma(
                        collection_name=self.collection_name,
                        embedding_function=embeddings,
                        persist_directory=self.persist_dir,
                    )
                else:
                    from app.rag.vector_store import get_vector_store

                    self._store = get_vector_store()
            except Exception as exc:  # pragma: no cover - 依赖缺失时给出可读原因
                raise VectorIndexError(f"向量库依赖不可用：{type(exc).__name__}: {exc}") from exc
        return self._store

    @staticmethod
    def _metadata_of(row: dict[str, Any]) -> dict[str, Any]:
        meta = dict(row.get("metadata") or {})
        # 老数据可能把 paper_id 写成空字符串
        if meta.get("paper_id") == "":
            meta.pop("paper_id", None)
        return meta

    def count(self, where: dict[str, Any] | None = None) -> int:
        """按条件计数（用于删除前后对比，确认真的删掉了）。"""
        try:
            payload = self.store().get(where=where, include=[])
        except Exception as exc:
            raise VectorIndexError(f"向量计数失败：{type(exc).__name__}: {exc}") from exc
        return len(payload.get("ids") or [])

    def count_for_paper(self, paper_id: str, file_paths: Sequence[str] = ()) -> int:
        """统计某篇论文的分块数（新旧写入方式取并集，不重复计数）。

        新数据带 ``paper_id``，老数据只有 ``file_path``/``source``；
        两者可能同时存在。用 Chroma ``$or`` 做并集（同一分块即使两个条件都命中
        也只返回一次），比"先数 paper_id、为 0 再数路径"更准确。
        """
        def _count(where: dict[str, Any]) -> int:
            try:
                return self.count(where)
            except VectorIndexError:
                return 0

        clauses: list[dict[str, Any]] = []
        if paper_id:
            clauses.append({"paper_id": paper_id})
        for path in file_paths:
            if path:
                clauses.append({"file_path": str(path)})

        if len(clauses) == 1:
            total = _count(clauses[0])
        elif len(clauses) > 1:
            total = _count({"$or": clauses})
        else:
            total = 0
        if total:
            return total

        # 并集查不到（或当前 Chroma 不支持 $or）时，回退到 paper_id 单查
        total = _count({"paper_id": paper_id}) if paper_id else 0
        if total:
            return total
        for clause in clauses:
            total = _count(clause)
            if total:
                return total
        # 最后回退到文件名（老数据可能只写了 source）
        for path in file_paths:
            if not path:
                continue
            name = Path(str(path)).name
            if name:
                total = _count({"source": name})
                if total:
                    return total
        return 0

    def iter_rows(self, batch: int = PAGE_SIZE) -> Iterator[dict[str, Any]]:
        """分页遍历全部分块，产出 ``{id, ...metadata}``。"""
        offset = 0
        while True:
            try:
                payload = self.store().get(
                    include=["metadatas"], limit=batch, offset=offset
                )
            except Exception as exc:
                raise VectorIndexError(f"读取向量元数据失败：{type(exc).__name__}: {exc}") from exc

            ids = payload.get("ids") or []
            metadatas = payload.get("metadatas") or []
            if not ids:
                return

            for chunk_id, metadata in zip(ids, metadatas):
                row = {"id": chunk_id}
                row.update(self._metadata_of({"metadata": metadata}))
                yield row

            if len(ids) < batch:
                return
            offset += len(ids)

    # ---------------------------- 检索 ---------------------------- #

    def search(
        self,
        query: str,
        k: int = 5,
        score_threshold: float = 0.0,
        paper_ids: Sequence[str] | None = None,
    ) -> list[ChunkHit]:
        """语义检索。返回按相关度降序的分块。

        ``paper_ids`` 非空时**在向量库层过滤**（``where={"paper_id": {"$in": ...}}``），
        而不是取完全库 top-k 再在内存里筛。后者在指定论文问答时会把目标论文
        整段丢掉：实测「这篇论文提出了什么方法？」翻译后全库 top-12 不含
        目标论文，过滤后证据为空，误报"未找到依据"。
        """
        if not (query or "").strip():
            return []
        scope = [str(item) for item in paper_ids] if paper_ids else []
        try:
            pairs = self.store().similarity_search_with_relevance_scores(
                query,
                k=max(1, int(k)),
                filter={"paper_id": {"$in": scope}} if scope else None,
            )
        except Exception as exc:
            raise VectorIndexError(f"语义检索失败：{type(exc).__name__}: {exc}") from exc

        hits: list[ChunkHit] = []
        for document, score in pairs:
            try:
                value = float(score)
            except (TypeError, ValueError):
                value = 0.0
            if value < score_threshold:
                continue
            hits.append(
                ChunkHit(
                    text=document.page_content,
                    metadata=dict(document.metadata or {}),
                    score=value,
                )
            )
        return hits

    # ---------------------------- 写入 ---------------------------- #

    def add_chunks(self, chunks: Sequence[dict[str, Any]]) -> int:
        """写入分块，已存在的 ID 自动跳过。

        Args:
            chunks: ``[{"text": str, "metadata": {...}}]``，与
                ``PaperIngestionService._build_chunks`` 的输出一致。

        Returns:
            实际新增条数（跳过的重复项不计）。
        """
        if not chunks:
            return 0

        ids: list[str] = []
        texts: list[str] = []
        metadatas: list[dict[str, Any]] = []
        seen: set[str] = set()

        for chunk in chunks:
            text = str(chunk.get("text") or "")
            metadata = dict(chunk.get("metadata") or {})
            if not text.strip() or not metadata.get("paper_id"):
                continue
            chunk_id = make_chunk_id(metadata, text)
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            ids.append(chunk_id)
            texts.append(text)
            metadatas.append(metadata)

        if not ids:
            return 0

        # 写入守卫：embedding 模型/维度与集合记录不一致时拒绝写入，
        # 避免把不同向量空间的块混进同一集合（不清库，只报错）。
        from app.rag.embedding_guard import EmbeddingMismatch, guard_write

        try:
            guard_write(self.store())
        except EmbeddingMismatch as exc:
            raise VectorIndexError(str(exc)) from exc

        try:
            existing = set(self.store().get(ids=ids, include=[]).get("ids") or [])
            keep = [index for index, chunk_id in enumerate(ids) if chunk_id not in existing]
            if not keep:
                return 0
            self.store().add_texts(
                texts=[texts[index] for index in keep],
                metadatas=[metadatas[index] for index in keep],
                ids=[ids[index] for index in keep],
            )
            # 空集合首次写入后补记维度（此前没有向量可读，metadata 只有模型名）
            try:
                from app.rag.embedding_guard import ensure_metadata

                ensure_metadata(self.store())
            except Exception:
                pass
        except Exception as exc:
            raise VectorIndexError(f"写入向量失败：{type(exc).__name__}: {exc}") from exc

        return len(keep)

    def delete_ids(self, ids: Sequence[str]) -> int:
        ids = [str(item) for item in ids if item]
        if not ids:
            return 0
        try:
            self.store().delete(ids=ids)
        except Exception as exc:
            raise VectorIndexError(f"删除向量失败：{type(exc).__name__}: {exc}") from exc
        return len(ids)

    def delete_paper(self, paper_id: str, file_paths: Sequence[str] = ()) -> int:
        """删除一篇论文的全部分块。

        多个键各删一次（不是"或"关系而是并集）：新向量认 ``paper_id``，
        老向量只认 ``file_path``，漏掉任何一种都会留下残渣并让重建产生重复。
        """
        targets: list[str] = []
        for path in file_paths:
            if not path:
                continue
            for variant in {str(path), str(Path(path))}:
                if variant and variant not in targets:
                    targets.append(variant)
            try:
                resolved = str(Path(path).resolve())
                if resolved not in targets:
                    targets.append(resolved)
            except OSError:
                pass

        removed = 0
        if paper_id:
            before = self.count({"paper_id": paper_id})
            if before:
                self._delete_where({"paper_id": paper_id})
                removed += before

        for path in targets:
            before = self.count({"file_path": path})
            if before:
                self._delete_where({"file_path": path})
                removed += before

        return removed

    def _delete_where(self, where: dict[str, Any]) -> None:
        try:
            self.store().delete(where=where)
        except Exception as exc:
            raise VectorIndexError(f"按 {where} 删除向量失败：{type(exc).__name__}: {exc}") from exc

    def update_metadata(self, updates: dict[str, dict[str, Any]]) -> int:
        """合并更新分块的元数据（按 id）。

        用底层集合的 ``update``，先把旧元数据读出来再合并——Chroma 的 update
        会以传入的 metadata 覆盖整条记录，直接传增量会把 ``page`` 等键抹掉。
        """
        if not updates:
            return 0

        ids = list(updates)
        try:
            payload = self.store().get(ids=ids, include=["metadatas"])
        except Exception as exc:
            raise VectorIndexError(f"读取待更新向量失败：{type(exc).__name__}: {exc}") from exc

        found_ids = payload.get("ids") or []
        found_meta = payload.get("metadatas") or []
        merged_ids: list[str] = []
        merged_meta: list[dict[str, Any]] = []
        for chunk_id, metadata in zip(found_ids, found_meta):
            base = dict(metadata or {})
            base.update(updates.get(chunk_id) or {})
            merged_ids.append(chunk_id)
            merged_meta.append(base)

        if not merged_ids:
            return 0

        try:
            collection = getattr(self.store(), "_collection", None)
            if collection is None:
                raise VectorIndexError("当前向量库实现不支持元数据更新")
            collection.update(ids=merged_ids, metadatas=merged_meta)
        except VectorIndexError:
            raise
        except Exception as exc:
            raise VectorIndexError(f"更新向量元数据失败：{type(exc).__name__}: {exc}") from exc

        return len(merged_ids)

    # ---------------------------- 统计 ---------------------------- #

    def summarize(self) -> dict[str, Any]:
        """汇总向量库规模与归属情况（体检与统计共用）。"""
        total = 0
        with_paper_id = 0
        by_paper: dict[str, int] = {}
        by_file: dict[str, int] = {}
        uncategorized = 0

        for row in self.iter_rows():
            total += 1
            paper_id = str(row.get("paper_id") or "")
            if paper_id:
                with_paper_id += 1
                by_paper[paper_id] = by_paper.get(paper_id, 0) + 1
            else:
                uncategorized += 1
            file_path = str(row.get("file_path") or "")
            if file_path:
                by_file[file_path] = by_file.get(file_path, 0) + 1

        return {
            "total": total,
            "with_paper_id": with_paper_id,
            "without_paper_id": uncategorized,
            "by_paper": by_paper,
            "by_file": by_file,
            "collection": self.collection_name,
            "chroma_dir": self.persist_dir or str(DEFAULT_CHROMA_DIR),
        }
