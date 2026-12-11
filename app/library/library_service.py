"""文献库服务：查 / 看 / 改 / 删 / 重解析 / 重分类 / 一致性体检。

复用关系（不重复造轮子）：

- 论文元数据：``data.database.PaperRegistry``
- 分析结果：``app.analysis.AnalysisStore`` + ``AnalysisService``（重解析）
- 分类结果：``app.classification.ClassificationStore`` + ``ClassificationService``（重分类）
- 向量：``app.rag.vector_store``（经由 :class:`ChromaVectorIndex`）

本模块唯一"新写"的是**跨表一致性动作**：删除要同时清 5 张表 + 向量 + 解析产物，
且失败时必须可回滚。这类操作无法复用单个 store 的方法——各自开连接就失去原子性，
所以这里用一个连接、一个事务完成，并在向量删除失败时**直接放弃写库**。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from data.database.paper_registry import DB_PATH, PaperRegistry

from .query import LibraryQuery, build_sql, row_to_dict
from .vector_index import ChunkHit, ChromaVectorIndex, VectorIndexError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PARSED_DIR = PROJECT_ROOT / "data" / "parsed"

#: 删除时按顺序清理的表（先子表后主表，便于将来加外键）
_DELETE_ORDER = (
    "paper_metadata_conflicts",
    "paper_metadata_history",
    "paper_metadata_provenance",
    "paper_tags",
    "paper_classification",
    "paper_analysis",
    "paper_downloads",
    "papers",
)

#: 可修改的元数据字段（与 PaperRegistry.update_metadata 的白名单一致）
EDITABLE_FIELDS = (
    "title",
    "authors",
    "year",
    "abstract",
    "keywords",
    "category",
    # CCF/SCI 分区判定的输入；用户可手工补录（例如本地导入的 PDF 没有检索候选元数据）
    "publication",
    "issn",
    "eissn",
    "doi",
    "arxiv_id",
)

#: 语义检索时把 k 放大多少倍再过滤（过滤会砍掉一部分，留余量）
SEMANTIC_OVERSCAN = 4


def decode_json_list(value: Any) -> list[Any]:
    """把 JSON 数组字符串还原成列表。

    为什么统一在这里做：``path_names`` 等列存的是 JSON 字符串，若调用方
    直接 ``" / ".join(value)`` 会把字符串逐字符拼出来（阶段 4 踩过这个坑）。
    """
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        return list(value)
    text = str(value).strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return [text]
    if isinstance(data, list):
        return data
    return [data]


def _norm_path(path: str | Path) -> str:
    """路径归一（大小写不敏感 + 解析符号链接），用于跨模块比对。"""
    try:
        return str(Path(path).resolve()).casefold()
    except OSError:
        return str(path).casefold()


@dataclass
class PathIndex:
    """file_path → paper_id 的反查表，用来认领没有 paper_id 的老向量。"""

    by_path: dict[str, str]
    by_name: dict[str, list[str]]
    ids: set[str]

    @classmethod
    def build(cls, papers: Iterable[dict[str, Any]]) -> "PathIndex":
        by_path: dict[str, str] = {}
        by_name: dict[str, list[str]] = {}
        ids: set[str] = set()
        for paper in papers:
            paper_id = str(paper.get("paper_id") or "")
            path = str(paper.get("file_path") or "")
            if not paper_id:
                continue
            ids.add(paper_id)
            if not path:
                continue
            by_path[_norm_path(path)] = paper_id
            name = Path(path).name.casefold()
            bucket = by_name.setdefault(name, [])
            if paper_id not in bucket:
                bucket.append(paper_id)
        return cls(by_path=by_path, by_name=by_name, ids=ids)

    def resolve(self, file_path: str | None, source: str | None = None) -> str | None:
        if file_path:
            hit = self.by_path.get(_norm_path(file_path))
            if hit:
                return hit
        if source:
            candidates = self.by_name.get(Path(source).name.casefold()) or []
            # 同名文件可能属于多篇论文（不同目录），此时无法判定归属，宁可不认领
            if len(candidates) == 1:
                return candidates[0]
        return None


class LibraryService:
    """个人文献库的读写入口。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        registry: Any = None,
        analysis_store: Any = None,
        classification_store: Any = None,
        vector_index: Any = None,
        chroma_dir: str | Path | None = None,
        parsed_dir: str | Path | None = None,
        analysis_service: Any = None,
        classification_service: Any = None,
        ingestion: Any = None,
    ) -> None:
        self.registry = registry if registry is not None else PaperRegistry(db_path or DB_PATH)
        self.db_path = Path(getattr(self.registry, "db_path", db_path or DB_PATH))
        self.parsed_dir = Path(parsed_dir) if parsed_dir else DEFAULT_PARSED_DIR
        #: 向量库目录（隔离验证/副本库时显式传入；None 表示用默认）
        self.chroma_dir = str(chroma_dir) if chroma_dir else None

        # 两个存储都惰性构造：只读命令（--list / --health / --stats）不该
        # 因为一次查询就在库里 CREATE TABLE 出分析表与分类表。
        self._analysis_store = analysis_store
        self._classification_store = classification_store

        self.vector_index = (
            vector_index
            if vector_index is not None
            else ChromaVectorIndex(persist_dir=chroma_dir)
        )

        self._analysis_service = analysis_service
        self._classification_service = classification_service
        self._ingestion = ingestion

    # ---------------------------- 依赖懒加载 ---------------------------- #

    @property
    def analysis_store(self) -> Any:
        if self._analysis_store is None:
            from app.analysis.store import AnalysisStore

            store = AnalysisStore(db_path=self.db_path, parsed_dir=self.parsed_dir)
            store.initialize()
            self._analysis_store = store
        return self._analysis_store

    @property
    def classification_store(self) -> Any:
        if self._classification_store is None:
            from app.classification.store import ClassificationStore

            store = ClassificationStore(self.db_path)
            store.initialize()
            self._classification_store = store
        return self._classification_store

    @property
    def analysis_service(self) -> Any:
        if self._analysis_service is None:
            from app.analysis.analysis_service import AnalysisService

            self._analysis_service = AnalysisService(
                registry=self.registry, store=self.analysis_store
            )
        return self._analysis_service

    @property
    def classification_service(self) -> Any:
        if self._classification_service is None:
            from app.classification.classification_service import ClassificationService

            self._classification_service = ClassificationService(
                store=self.classification_store,
                analysis_store=self.analysis_store,
                registry=self.registry,
            )
        return self._classification_service

    @property
    def ingestion(self) -> Any:
        if self._ingestion is None:
            from app.services.paper_ingestion_service import PaperIngestionService

            # 必须跟随本服务的 db_path / chroma_dir：否则指向副本库的
            # LibraryService 会把向量写进生产库（隔离验证会污染真实数据）。
            self._ingestion = PaperIngestionService(
                db_path=str(self.db_path),
                chroma_dir=self.chroma_dir
                or getattr(self.vector_index, "persist_dir", None),
            )
        return self._ingestion

    # ---------------------------- 基础设施 ---------------------------- #

    def tables(self) -> set[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        return {row[0] for row in rows}

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """短连接 + 显式关闭。

        Phase 1 审计（B-11/R14）发现这里返回裸连接：``with`` 只提交事务不关闭，
        Windows 下句柄堆积；API 常驻进程会高频调用 ``detail()``，必须显式关闭。
        """
        connection = sqlite3.connect(self.db_path, timeout=15.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 15000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def parsed_path_of(self, paper_id: str) -> Path:
        """解析产物路径（与 AnalysisStore.parsed_path 同一规则）。

        单独实现是为了让 ``--show`` / ``--delete`` 不必构造 AnalysisStore——
        构造它会顺带 CREATE TABLE，在只读命令里属于副作用。
        """
        safe = str(paper_id).replace("/", "_").replace("\\", "_")
        return self.parsed_dir / f"{safe}.json"

    def _path_index(self) -> PathIndex:
        return PathIndex.build(self.registry.list_papers())

    def _resolve(
        self,
        paper_id: str | None,
        file_path: str | None,
        source: str | None,
        index: PathIndex,
    ) -> str | None:
        """确定分块归属：优先元数据里的 paper_id，其次按文件路径反查。

        传 ``index`` 而不是逐条查库：一篇论文几十上百个分块，逐个 ``get_paper``
        会把一次详情查询放大成上百次 SQL。
        """
        if paper_id and paper_id in index.ids:
            return paper_id
        return index.resolve(file_path, source)

    # ---------------------------- 检索 ---------------------------- #

    def search(self, query: LibraryQuery) -> dict[str, Any]:
        """按元数据条件检索，返回 ``{total, items, query}``。"""
        tables = self.tables()
        if "papers" not in tables:
            return {"total": 0, "items": [], "query": query.describe()}

        list_sql, count_sql, params = build_sql(query, tables)
        with self._connect() as connection:
            total = connection.execute(count_sql, params).fetchone()[0]
            rows = connection.execute(list_sql, [*params, query.limit, query.offset]).fetchall()

        items = [row_to_dict(row) for row in rows]
        self._attach_tag_counts(items)
        return {
            "total": int(total),
            "items": items,
            "query": query.describe(),
            "limit": query.limit,
            "offset": query.offset,
        }

    def _attach_tag_counts(self, items: Sequence[dict[str, Any]]) -> None:
        """批量补上标签数量（逐条查会产生 N 次查询）。"""
        if not items or "paper_tags" not in self.tables():
            return
        ids = [item["paper_id"] for item in items]
        placeholders = ", ".join("?" for _ in ids)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT paper_id, tag_type, COUNT(*) AS n
                FROM paper_tags
                WHERE paper_id IN ({placeholders})
                GROUP BY paper_id, tag_type
                """,
                ids,
            ).fetchall()

        bucket: dict[str, dict[str, int]] = {}
        for row in rows:
            bucket.setdefault(row["paper_id"], {})[row["tag_type"]] = int(row["n"])
        for item in items:
            counts = bucket.get(item["paper_id"], {})
            item["tag_counts"] = {
                "keyword": counts.get("keyword", 0),
                "method": counts.get("method", 0),
                "application": counts.get("application", 0),
            }

    def semantic_search(
        self,
        text: str,
        k: int = 5,
        query: LibraryQuery | None = None,
        score_threshold: float = 0.0,
    ) -> dict[str, Any]:
        """向量语义检索，可叠加元数据过滤。

        过滤方式：先在 SQLite 里算出"允许的 paper_id 集合"，再对向量命中做后置过滤。
        不用 Chroma 的 ``where={"paper_id": {"$in": ...}}``，因为老向量根本没有
        ``paper_id`` 字段，用 where 会把它们全部排除，等于丢掉一半语料。
        """
        index = self._path_index()
        try:
            hits = self.vector_index.search(
                text, k=max(k, k * SEMANTIC_OVERSCAN), score_threshold=score_threshold
            )
        except VectorIndexError as exc:
            return {"items": [], "error": str(exc), "query": text, "scanned": 0}

        allowed: set[str] | None = None
        if query is not None and not query.is_empty:
            candidates = LibraryQuery(**{**query.__dict__, "limit": 500, "offset": 0})
            found = self.search(candidates)
            allowed = {item["paper_id"] for item in found["items"]}

        best: dict[str, dict[str, Any]] = {}
        unresolved = 0
        for hit in hits:
            paper_id = self._resolve(hit.paper_id, hit.file_path, hit.source, index)
            if not paper_id:
                unresolved += 1
                continue
            if allowed is not None and paper_id not in allowed:
                continue
            current = best.get(paper_id)
            if current is not None and current["score"] >= hit.score:
                continue
            paper = self.registry.get_paper(paper_id) or {}
            best[paper_id] = {
                "paper_id": paper_id,
                "title": paper.get("title") or "",
                "year": paper.get("year"),
                "category": paper.get("category") or "",
                "score": round(hit.score, 4),
                "page": hit.page,
                "snippet": _snippet(hit),
                "source": hit.source or "",
                "matched_by": ["semantic"],
                "tag_counts": {},
            }

        items = sorted(best.values(), key=lambda item: item["score"], reverse=True)[:k]
        return {
            "items": items,
            "query": text,
            "scanned": len(hits),
            "unresolved": unresolved,
            "filtered": allowed is not None,
        }

    def hybrid_search(
        self,
        text: str,
        k: int = 5,
        query: LibraryQuery | None = None,
    ) -> dict[str, Any]:
        """元数据检索 + 语义检索的并集。

        合并规则（刻意简单，便于解释）：

        - 两边都命中 → ``matched_by=["metadata","semantic"]``，取语义分；
        - 只有元数据命中 → 分 0，排在有语义分的后面；
        - 只有语义命中 → 正常语义分。

        排序键是 ``(命中方式数, 语义分)``：双通道命中优先，其次按语义相关度。
        """
        metadata_result = self.search(query or LibraryQuery(limit=max(k, 20)))
        semantic_result = self.semantic_search(text, k=k, query=query)

        merged: dict[str, dict[str, Any]] = {}
        for item in metadata_result["items"]:
            merged[item["paper_id"]] = {
                **item,
                "score": 0.0,
                "matched_by": ["metadata"],
                "snippet": "",
            }
        for item in semantic_result["items"]:
            existing = merged.get(item["paper_id"])
            if existing is None:
                merged[item["paper_id"]] = item
            else:
                existing["score"] = item["score"]
                existing["matched_by"] = ["metadata", "semantic"]
                existing["snippet"] = item["snippet"]
                existing["page"] = item["page"]

        items = sorted(
            merged.values(),
            key=lambda item: (len(item["matched_by"]), item["score"]),
            reverse=True,
        )[:k]
        return {
            "items": items,
            "query": text,
            "metadata_total": metadata_result["total"],
            "semantic_scanned": semantic_result.get("scanned", 0),
            "error": semantic_result.get("error"),
        }

    # ---------------------------- 详情 ---------------------------- #

    def detail(self, paper_id: str, include_analysis: bool = True) -> dict[str, Any]:
        """论文详情：元数据 + 分析 + 分类 + 标签 + 下载记录 + 向量状态 + 文件状态。"""
        paper = self.registry.get_paper(paper_id)
        if not paper:
            return {"success": False, "error": f"未找到论文：{paper_id}"}

        detail: dict[str, Any] = {
            "success": True,
            "paper": paper,
            "tags": {},
            "file": _file_state(paper.get("file_path")),
            "metadata_history": self.registry.metadata_history(paper_id),
            "metadata_conflicts": self.registry.metadata_conflicts(paper_id),
        }

        # 把 sqlite_master 查询并入同一连接：实测详情一次会开 4 个 SQLite 连接，
        # 连接关闭占总耗时的大头（Windows 文件系统/杀软影响），能合并就合并。
        with self._connect() as connection:
            tables = {
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "paper_analysis" in tables:
                row = connection.execute(
                    "SELECT * FROM paper_analysis WHERE paper_id = ?", (paper_id,)
                ).fetchone()
                detail["analysis"] = dict(row) if row else None
            else:
                detail["analysis"] = None

            if "paper_classification" in tables:
                row = connection.execute(
                    "SELECT * FROM paper_classification WHERE paper_id = ?", (paper_id,)
                ).fetchone()
                classification = dict(row) if row else None
                if classification:
                    classification["path_names"] = decode_json_list(
                        classification.get("path_names")
                    )
                    classification["review_reasons"] = decode_json_list(
                        classification.get("review_reasons")
                    )
                    classification["needs_review"] = bool(classification.get("needs_review"))
                detail["classification"] = classification
            else:
                detail["classification"] = None

            if "paper_downloads" in tables:
                row = connection.execute(
                    "SELECT * FROM paper_downloads WHERE paper_id = ?", (paper_id,)
                ).fetchone()
                detail["download"] = dict(row) if row else None
            else:
                detail["download"] = None

            if "paper_tags" in tables:
                rows = connection.execute(
                    "SELECT tag, tag_type, source FROM paper_tags WHERE paper_id = ? ORDER BY tag_type, tag",
                    (paper_id,),
                ).fetchall()
                grouped: dict[str, list[str]] = {}
                for row in rows:
                    grouped.setdefault(row["tag_type"], []).append(row["tag"])
                detail["tags"] = grouped

        # 向量分块数：优先用 count_for_paper（Chroma where 过滤，库内完成），
        # 注入的替代实现若没有该方法则回退到全量扫描（保持兼容）。
        try:
            counter = getattr(self.vector_index, "count_for_paper", None)
            if callable(counter):
                chunk_count = counter(paper_id, [str(paper.get("file_path") or "")])
            else:
                raise AttributeError("count_for_paper")
        except Exception:
            index = self._path_index()
            chunk_count = 0
            for row in self.vector_index.iter_rows():
                owner = self._resolve(
                    str(row.get("paper_id") or ""),
                    str(row.get("file_path") or ""),
                    str(row.get("source") or ""),
                    index,
                )
                if owner == paper_id:
                    chunk_count += 1
        detail["vector_chunks"] = chunk_count

        parsed_path = self.parsed_path_of(paper_id)
        detail["parsed"] = {
            "path": str(parsed_path) if parsed_path else "",
            "exists": bool(parsed_path and parsed_path.exists()),
        }

        if include_analysis and detail.get("analysis"):
            detail["structured"] = self._structured_highlights(paper_id)
        return detail

    def _structured_highlights(self, paper_id: str) -> dict[str, Any] | None:
        """抽取结构化分析的全部字段，供详情页展示（失败不影响详情）。

        此前硬编码 4 个字段（research_problem / methodology / contributions /
        limitations），10 个字段中 6 个没有 UI：dataset / evaluation_metrics /
        experimental_results / research_field / research_motivation /
        model_architecture（BUG-34）。

        现在遍历 ``analysis.iter_fields()`` 全部字段，并带上**证据引文**
        （quote + 页码 + 是否通过原文比对）——用户才能判断"这条结论的原文依据
        是什么、是否核验过"，而不是只看到一个 verified 布尔值。
        """
        try:
            analysis = self.analysis_store.load_analysis(paper_id)
        except Exception:
            return None
        if analysis is None:
            return None

        from app.analysis.schemas import FIELD_LABELS

        highlights: dict[str, Any] = {
            "filled_fields": analysis.filled_field_count(),
            "evidence_valid": analysis.evidence_valid,
            "model": analysis.model,
            "prompt_version": analysis.prompt_version,
        }
        for name, field_value in analysis.iter_fields():
            if field_value is None or field_value.is_empty:
                continue
            evidence = []
            for item in getattr(field_value, "evidence", []) or []:
                quote = (getattr(item, "quote", "") or "").strip()
                if not quote:
                    continue
                evidence.append(
                    {
                        "quote": quote[:400],
                        "page": getattr(item, "page", None),
                        "verified": getattr(item, "verified", None),
                    }
                )
            highlights[name] = {
                "label": FIELD_LABELS.get(name, name),
                "summary": (getattr(field_value, "summary", "") or "").strip(),
                "items": [str(item) for item in (getattr(field_value, "items", []) or [])][:8],
                "pages": list(getattr(field_value, "pages", []) or []),
                "model_cited_pages": list(
                    getattr(field_value, "model_cited_pages", None) or []
                ),
                "verified": getattr(field_value, "verified", None),
                "evidence": evidence,
            }
        return highlights

    # ---------------------------- 修改 ---------------------------- #

    def update_metadata(self, paper_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        """更新元数据，并同步卫星表里的标题副本。

        为什么需要同步：``paper_analysis`` / ``paper_classification`` /
        ``paper_downloads`` 各自存了一份 ``title``（便于单独查询）。只改 papers
        会让同一个库出现两个标题——报告和列表页就会各说各话。
        """
        paper = self.registry.get_paper(paper_id)
        if not paper:
            return {"success": False, "error": f"未找到论文：{paper_id}"}

        cleaned = {key: value for key, value in fields.items() if key in EDITABLE_FIELDS}
        unknown = sorted(set(fields) - set(EDITABLE_FIELDS))
        if not cleaned:
            return {
                "success": False,
                "error": "没有可更新字段",
                "ignored": unknown,
                "allowed": list(EDITABLE_FIELDS),
            }

        changed = {
            key: value
            for key, value in cleaned.items()
            if str(paper.get(key) if paper.get(key) is not None else "") != str(value)
        }
        if not changed:
            return {
                "success": True,
                "paper_id": paper_id,
                "changed": {},
                "message": "字段值未变化",
                "ignored": unknown,
            }

        updated = self.registry.update_metadata(paper_id, **changed)
        if not updated:
            return {"success": False, "error": "注册表更新失败"}

        synced: dict[str, int] = {}
        if "title" in changed:
            synced = self._sync_title(paper_id, str(changed["title"]))

        return {
            "success": True,
            "paper_id": paper_id,
            "changed": changed,
            "synced": synced,
            "ignored": unknown,
            "message": "元数据已更新",
        }

    def _sync_title(self, paper_id: str, title: str) -> dict[str, int]:
        tables = self.tables()
        result: dict[str, int] = {}
        with self._connect() as connection:
            for table in ("paper_analysis", "paper_classification", "paper_downloads"):
                if table not in tables:
                    continue
                cursor = connection.execute(
                    f"UPDATE {table} SET title = ? WHERE paper_id = ?", (title, paper_id)
                )
                result[table] = cursor.rowcount
            connection.commit()
        return result

    # ---------------------------- 删除 ---------------------------- #

    def delete(
        self,
        paper_id: str,
        *,
        delete_file: bool = False,
        delete_parsed: bool = True,
    ) -> dict[str, Any]:
        """删除论文：向量 → 数据库行 → （可选）PDF 与解析产物。

        顺序不能反：
        - 先删向量：向量库删除失败时，数据库记录必须**保持完整**，否则会留下
          "有记录没向量"的半死状态，且无法重试（记录没了就找不到 file_path 去清向量）；
        - 再删数据库：单事务覆盖 5 张表；
        - 最后删文件：文件删掉就不可恢复，放在最后，且需要显式开关。
        """
        paper = self.registry.get_paper(paper_id)
        if not paper:
            return {"success": False, "error": f"未找到论文：{paper_id}"}

        paths = [str(paper.get("file_path") or "")]
        if "paper_downloads" in self.tables():
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT pdf_path FROM paper_downloads WHERE paper_id = ?", (paper_id,)
                ).fetchone()
            if row and row["pdf_path"]:
                paths.append(str(row["pdf_path"]))

        try:
            removed_vectors = self.vector_index.delete_paper(paper_id, [p for p in paths if p])
        except VectorIndexError as exc:
            return {
                "success": False,
                "stage": "vectors",
                "error": f"向量删除失败，数据库记录未改动：{exc}",
            }

        counts = self._delete_rows(paper_id)

        parsed_removed = False
        if delete_parsed:
            try:
                parsed_path = self.parsed_path_of(paper_id)
                if parsed_path.exists():
                    parsed_path.unlink()
                    parsed_removed = True
            except Exception:
                parsed_removed = False

        file_removed = False
        kept_files: list[str] = []
        if delete_file:
            for path in sorted({p for p in paths if p}):
                target = Path(path)
                if not target.exists():
                    continue
                try:
                    target.unlink()
                    file_removed = True
                except OSError:
                    kept_files.append(str(target))
        else:
            kept_files = [p for p in sorted({p for p in paths if p}) if Path(p).exists()]

        return {
            "success": counts.get("papers", 0) > 0,
            "paper_id": paper_id,
            "title": paper.get("title") or "",
            "vectors_removed": removed_vectors,
            "rows_removed": counts,
            "parsed_removed": parsed_removed,
            "file_removed": file_removed,
            "kept_files": kept_files,
            "message": "论文已从文献库移除",
        }

    def _delete_rows(self, paper_id: str) -> dict[str, int]:
        tables = self.tables()
        counts: dict[str, int] = {}
        with self._connect() as connection:
            for table in _DELETE_ORDER:
                if table not in tables:
                    continue
                cursor = connection.execute(
                    f"DELETE FROM {table} WHERE paper_id = ?", (paper_id,)
                )
                counts[table] = cursor.rowcount
        return counts

    # ---------------------------- 重解析 / 重分类 / 重建索引 ---------------------------- #

    def reparse(self, paper_id: str, *, analyze: bool = True, force: bool = True) -> dict[str, Any]:
        """重新解析 PDF（可选连带重跑结构化抽取）。"""
        if not self.registry.get_paper(paper_id):
            return {"success": False, "error": f"未找到论文：{paper_id}"}

        try:
            if analyze:
                outcome = self.analysis_service.analyze(paper_id, force=force)
                payload = outcome.to_dict()
                return {"success": bool(outcome.ok), "mode": "parse+analyze", **payload}
            parsed = self.analysis_service.parse_only(paper_id, force=force)
            return {
                "success": True,
                "mode": "parse-only",
                "paper_id": paper_id,
                "pages": parsed.page_count,
                "sections": len(parsed.sections),
                "references": len(parsed.references),
                "needs_ocr": parsed.needs_ocr,
                "warnings": list(parsed.warnings),
            }
        except Exception as exc:
            return {"success": False, "error": f"{type(exc).__name__}: {exc}"}

    def reclassify(self, paper_id: str, *, force: bool = True) -> dict[str, Any]:
        """重新分类（需要已有结构化分析结果，否则会返回 skipped）。"""
        if not self.registry.get_paper(paper_id):
            return {"success": False, "error": f"未找到论文：{paper_id}"}

        try:
            outcome = self.classification_service.classify(paper_id, force=force)
        except Exception as exc:
            return {"success": False, "error": f"{type(exc).__name__}: {exc}"}

        payload = outcome.to_dict()
        payload["success"] = bool(outcome.ok)
        if outcome.skipped:
            payload["hint"] = "该论文缺少结构化分析，请先用 --reparse 生成"
        return payload

    def reindex(self, paper_id: str) -> dict[str, Any]:
        """重建该论文的向量索引：先按多键清干净，再写入。

        复用 ``PaperIngestionService`` 的 PDF 读取与切块（保证与首建索引的切法一致），
        但写入用本模块的 ``add_chunks``——它会在插入前查重，而 ingestion 的
        ``_write_vectors`` 是无条件 add。
        """
        paper = self.registry.get_paper(paper_id)
        if not paper:
            return {"success": False, "error": f"未找到论文：{paper_id}"}

        file_path = Path(str(paper.get("file_path") or ""))
        if not file_path.exists():
            return {
                "success": False,
                "error": f"原始 PDF 不存在：{file_path}",
                "missing_file": True,
            }

        try:
            removed = self.vector_index.delete_paper(paper_id, [str(file_path)])
        except VectorIndexError as exc:
            return {"success": False, "stage": "vectors", "error": f"旧向量清理失败：{exc}"}

        try:
            self.registry.update_index_status(paper_id, "processing")
        except Exception:
            pass

        try:
            pages = self.ingestion._read_pdf(file_path)
            chunks = self.ingestion._build_chunks(pages, paper_id)
            if not chunks:
                raise ValueError("没有可索引的文本（可能是扫描版 PDF）")
            written = self.vector_index.add_chunks(chunks)
        except Exception as exc:
            try:
                self.registry.update_index_status(paper_id, "failed")
            except Exception:
                pass
            return {
                "success": False,
                "stage": "index",
                "error": f"{type(exc).__name__}: {exc}",
                "vectors_removed": removed,
            }

        self.registry.update_index_status(paper_id, "indexed")
        return {
            "success": True,
            "paper_id": paper_id,
            "vectors_removed": removed,
            "chunks": len(chunks),
            "vectors_added": written,
            "skipped": max(0, len(chunks) - written),
            "pages": len(pages),
        }

    def ensure_indexed(self, paper_id: str, *, force: bool = False) -> dict[str, Any]:
        """确保论文已建立向量索引（**非破坏**：只新增缺失分块，不删除旧向量）。

        与 :meth:`reindex` 的分工：

        - ``ensure_indexed``：主流水线入库后调用。已有分块就跳过；没有才建。
          失败只更新 ``index_status='failed'``，**不影响论文元数据**。
        - ``reindex``：用户显式要求重建。先按多键删除旧向量，再写入。

        这样"处理论文"和"索引向量"是两个独立状态：索引失败不会让一篇
        已经解析、分析、分类完成的论文从库里消失。
        """
        paper = self.registry.get_paper(paper_id)
        if not paper:
            return {"success": False, "stage": "registry", "error": f"未找到论文：{paper_id}"}

        file_path = Path(str(paper.get("file_path") or ""))
        if not file_path.exists():
            try:
                self.registry.update_index_status(paper_id, "failed")
            except Exception:
                pass
            return {
                "success": False,
                "stage": "file",
                "error": f"原始 PDF 不存在：{file_path}",
                "missing_file": True,
            }

        try:
            existing = self.vector_index.count_for_paper(paper_id, [str(file_path)])
        except Exception:
            existing = 0

        status = str(paper.get("index_status") or "")
        if not force and existing > 0:
            if status != "indexed":
                try:
                    self.registry.update_index_status(paper_id, "indexed")
                except Exception:
                    pass
            return {
                "success": True,
                "skipped": True,
                "reason": "already_indexed",
                "chunks": existing,
            }

        try:
            self.registry.update_index_status(paper_id, "processing")
        except Exception:
            pass

        try:
            pages = self.ingestion._read_pdf(file_path)
            chunks = self.ingestion._build_chunks(pages, paper_id)
            if not chunks:
                raise ValueError("没有可索引的文本（可能是扫描版 PDF）")
            written = self.vector_index.add_chunks(chunks)
        except Exception as exc:
            try:
                self.registry.update_index_status(paper_id, "failed")
            except Exception:
                pass
            return {
                "success": False,
                "stage": "index",
                "error": f"{type(exc).__name__}: {exc}",
            }

        try:
            self.registry.update_index_status(paper_id, "indexed")
        except Exception:
            pass
        return {
            "success": True,
            "skipped": False,
            "chunks": len(chunks),
            "vectors_added": written,
            "reused": max(0, len(chunks) - written),
            "pages": len(pages),
        }

    # ---------------------------- 一致性 ---------------------------- #

    def health(self) -> dict[str, Any]:
        """一致性体检：文件丢失、向量缺失/残留、状态错位、重复分块。"""
        papers = self.registry.list_papers()
        by_id = {str(paper.get("paper_id") or ""): paper for paper in papers}
        index = PathIndex.build(papers)

        chunk_counts: dict[str, int] = {}
        orphans: dict[str, int] = {}
        seen_keys: dict[tuple[str, int, int], int] = {}
        total_vectors = 0
        unresolved_total = 0

        for row in self.vector_index.iter_rows():
            total_vectors += 1
            paper_id = str(row.get("paper_id") or "")
            owner = paper_id if paper_id in by_id else index.resolve(
                str(row.get("file_path") or ""), str(row.get("source") or "")
            )
            if not owner:
                unresolved_total += 1
                key = str(row.get("file_path") or row.get("source") or "<unknown>")
                orphans[key] = orphans.get(key, 0) + 1
                continue
            chunk_counts[owner] = chunk_counts.get(owner, 0) + 1
            page = _as_int(row.get("page"))
            chunk_index = _as_int(row.get("chunk_index"))
            if page is not None and chunk_index is not None:
                seen_keys[(owner, page, chunk_index)] = (
                    seen_keys.get((owner, page, chunk_index), 0) + 1
                )

        missing_file: list[dict[str, Any]] = []
        vectors_missing: list[dict[str, Any]] = []
        status_mismatch: list[dict[str, Any]] = []
        for paper_id, paper in by_id.items():
            state = _file_state(paper.get("file_path"))
            if not state["exists"]:
                missing_file.append(
                    {
                        "paper_id": paper_id,
                        "title": paper.get("title") or "",
                        "file_path": state["path"],
                    }
                )
            chunks = chunk_counts.get(paper_id, 0)
            status = str(paper.get("index_status") or "")
            if chunks == 0 and status == "indexed":
                vectors_missing.append(
                    {
                        "paper_id": paper_id,
                        "title": paper.get("title") or "",
                        "index_status": status,
                    }
                )
            elif chunks > 0 and status not in ("indexed", "processing"):
                status_mismatch.append(
                    {
                        "paper_id": paper_id,
                        "title": paper.get("title") or "",
                        "index_status": status,
                        "chunks": chunks,
                    }
                )

        duplicates = [
            {"paper_id": paper_id, "page": page, "chunk_index": chunk_index, "count": count}
            for (paper_id, page, chunk_index), count in seen_keys.items()
            if count > 1
        ]

        issues = {
            "missing_file": missing_file,
            "vectors_missing": vectors_missing,
            "status_mismatch": status_mismatch,
            "orphan_vectors": [
                {"key": key, "chunks": count} for key, count in sorted(orphans.items())
            ],
            "duplicate_chunks": duplicates,
        }
        counts = {name: len(items) for name, items in issues.items()}
        return {
            "ok": not any(counts.values()),
            "papers": len(papers),
            "vectors": {
                "total": total_vectors,
                "resolved": total_vectors - unresolved_total,
                "orphan": unresolved_total,
            },
            "counts": counts,
            "issues": issues,
        }

    def repair_vectors(self, *, apply: bool = False) -> dict[str, Any]:
        """把缺 ``paper_id`` 的老向量按文件路径认领到论文上。

        只改元数据，不改向量内容，因此代价很低；认领之后删除与检索都能按
        paper_id 精确工作。
        """
        index = self._path_index()
        updates: dict[str, dict[str, Any]] = {}
        skipped: list[dict[str, Any]] = []

        for row in self.vector_index.iter_rows():
            chunk_id = str(row.get("id") or "")
            current = str(row.get("paper_id") or "")
            if current and current in index.ids:
                continue
            owner = index.resolve(
                str(row.get("file_path") or ""), str(row.get("source") or "")
            )
            if owner:
                updates[chunk_id] = {"paper_id": owner}
            else:
                skipped.append(
                    {
                        "id": chunk_id,
                        "file_path": row.get("file_path"),
                        "source": row.get("source"),
                    }
                )

        result = {
            "candidates": len(updates),
            "skipped": len(skipped),
            # 按文件聚合后展示：逐个分块打印会出现几十行同一个文件名，看着像 bug
            "skipped_samples": _group_samples(skipped),
            "applied": False,
            "updated": 0,
        }
        if not apply or not updates:
            return result

        try:
            result["updated"] = self.vector_index.update_metadata(updates)
        except VectorIndexError as exc:
            result["error"] = str(exc)
            return result
        result["applied"] = True
        return result

    def gc_orphans(self, *, apply: bool = False) -> dict[str, Any]:
        """清理无法归属到任何论文的分块。

        默认只报告不删除：这些向量可能属于"还没登记但文件已存在"的论文，
        先看一眼再决定。
        """
        index = self._path_index()
        orphan_ids: list[str] = []
        samples: list[dict[str, Any]] = []

        for row in self.vector_index.iter_rows():
            paper_id = str(row.get("paper_id") or "")
            if paper_id and paper_id in index.ids:
                continue
            owner = index.resolve(
                str(row.get("file_path") or ""), str(row.get("source") or "")
            )
            if owner:
                continue
            chunk_id = str(row.get("id") or "")
            orphan_ids.append(chunk_id)
            samples.append(
                {
                    "id": chunk_id,
                    "file_path": row.get("file_path"),
                    "source": row.get("source"),
                }
            )

        result = {
            "orphan_chunks": len(orphan_ids),
            "samples": _group_samples(samples),
            "applied": False,
            "deleted": 0,
        }
        if not apply or not orphan_ids:
            return result

        try:
            result["deleted"] = self.vector_index.delete_ids(orphan_ids)
        except VectorIndexError as exc:
            result["error"] = str(exc)
            return result
        result["applied"] = True
        return result

    # ---------------------------- 统计 ---------------------------- #

    def stats(self) -> dict[str, Any]:
        tables = self.tables()
        with self._connect() as connection:
            total = (
                connection.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
                if "papers" in tables
                else 0
            )
            by_year = _group(connection, "papers", "year", tables)
            by_status = _group(connection, "papers", "index_status", tables)
            by_category = _group(connection, "papers", "category", tables)
            by_l1 = _group(connection, "paper_classification", "l1", tables)
            pending_review = (
                connection.execute(
                    "SELECT COUNT(*) FROM paper_classification WHERE needs_review = 1"
                ).fetchone()[0]
                if "paper_classification" in tables
                else 0
            )
            analyzed = (
                connection.execute(
                    "SELECT COUNT(*) FROM paper_analysis WHERE analysis_status = 'ok'"
                ).fetchone()[0]
                if "paper_analysis" in tables
                else 0
            )

        try:
            vector_summary = self.vector_index.summarize()
        except VectorIndexError as exc:
            vector_summary = {"error": str(exc)}

        return {
            "papers": int(total),
            "analyzed": int(analyzed or 0),
            "needs_review": int(pending_review or 0),
            "by_year": by_year,
            "by_index_status": by_status,
            "by_category": by_category,
            "by_l1": by_l1,
            "vectors": vector_summary,
        }


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #


def _group_samples(rows: Sequence[dict[str, Any]], limit: int = 5) -> list[dict[str, Any]]:
    """把逐分块的样本聚合成「每个文件多少块」，避免刷屏。"""
    bucket: dict[str, int] = {}
    order: list[str] = []
    for row in rows:
        label = str(row.get("source") or row.get("file_path") or "<unknown>")
        if label not in bucket:
            bucket[label] = 0
            order.append(label)
        bucket[label] += 1
    return [{"label": label, "chunks": bucket[label]} for label in order[:limit]]


def _snippet(hit: ChunkHit, limit: int = 300) -> str:
    text = " ".join((hit.text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _file_state(path: Any) -> dict[str, Any]:
    text = str(path or "")
    if not text:
        return {"path": "", "exists": False, "size": 0}
    target = Path(text)
    try:
        exists = target.exists()
        size = target.stat().st_size if exists else 0
    except OSError:
        exists = False
        size = 0
    return {"path": text, "exists": exists, "size": size}


def _group(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    tables: set[str],
    limit: int = 10,
) -> list[dict[str, Any]]:
    if table not in tables:
        return []
    rows = connection.execute(
        f"""
        SELECT COALESCE({column}, '未标注') AS value, COUNT(*) AS n
        FROM {table}
        GROUP BY {column}
        ORDER BY n DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [{"value": row["value"], "count": int(row["n"])} for row in rows]
