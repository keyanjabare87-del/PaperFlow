"""分类结果的持久化（SQLite）。

两张表，各司其职
----------------
``paper_classification``：一篇论文一条当前分类（含自动结果快照）
``paper_tags``：标签明细，一条一标签（便于"按标签查论文"）

为什么标签要单独建表
--------------------
若把标签塞进分类表的一个 JSON 字段，"找出所有用了 Transformer 的论文"
就只能全表扫描 + 字符串匹配。独立表 + 索引后，按标签检索是 O(log n)，
也便于统计标签分布、清理错标。

人工修改的留痕
--------------
``auto_*`` 列保存**机器给出的原始结果**；``l1/l2/...`` 保存**当前生效结果**。
否则人工改过之后就再也说不清"模型原来判的是什么、置信度多少"，
也就无法评估分类器的真实表现。
``status`` 取值：``auto``（机器结果）/ ``reviewed``（人工确认过）/ ``edited``（人工改过）。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from .classifier import Classification
from .tag_generator import (
    SOURCE_USER,
    TAG_APPLICATION,
    TAG_KEYWORD,
    TAG_METHOD,
    Tag,
)

# 记录状态
STATUS_AUTO = "auto"
STATUS_REVIEWED = "reviewed"
STATUS_EDITED = "edited"

ALL_STATUSES: tuple[str, ...] = (STATUS_AUTO, STATUS_REVIEWED, STATUS_EDITED)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _default_db_path() -> Path:
    """与论文登记表同库，便于按 paper_id 关联。"""
    from data.database.paper_registry import DB_PATH

    return Path(DB_PATH)


class ClassificationStore:
    """分类与标签的读写。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else _default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    # ---------------------------- 初始化 ---------------------------- #

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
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

    def initialize(self) -> None:
        # 首次建表串行化（理由见 app/core/schema_guard.serialized_init）
        from app.core.schema_guard import serialized_init

        with serialized_init(self.db_path):
            self._initialize_locked()

    def _initialize_locked(self) -> None:
        # 幂等 DDL 的进程级去重：表已存在时跳过，省掉无谓的写锁获取
        # （build_services 每个 pipeline 任务都会构造本 store）。
        from app.core.schema_guard import already_initialized, mark_initialized

        tables = ("paper_classification", "paper_tags")
        if already_initialized(self.db_path, tables):
            return
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_classification (
                    paper_id          TEXT PRIMARY KEY,
                    title             TEXT NOT NULL DEFAULT '',
                    status            TEXT NOT NULL DEFAULT 'auto',
                    l1                TEXT,
                    l2                TEXT,
                    l3                TEXT,
                    path_ids          TEXT NOT NULL DEFAULT '[]',
                    path_names        TEXT NOT NULL DEFAULT '[]',
                    additional_paths  TEXT NOT NULL DEFAULT '[]',
                    raw_path          TEXT NOT NULL DEFAULT '[]',
                    confidence        REAL NOT NULL DEFAULT 0,
                    needs_review      INTEGER NOT NULL DEFAULT 1,
                    review_reasons    TEXT NOT NULL DEFAULT '[]',
                    reasoning         TEXT DEFAULT '',
                    model             TEXT DEFAULT '',
                    prompt_version    TEXT DEFAULT '',
                    taxonomy_version  TEXT DEFAULT '',
                    auto_l1           TEXT,
                    auto_l2           TEXT,
                    auto_path_ids     TEXT,
                    auto_path_names   TEXT,
                    auto_confidence   REAL,
                    auto_needs_review INTEGER,
                    review_note       TEXT,
                    created_at        TEXT NOT NULL,
                    updated_at        TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_tags (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    paper_id   TEXT NOT NULL,
                    tag        TEXT NOT NULL,
                    tag_type   TEXT NOT NULL,
                    source     TEXT NOT NULL DEFAULT 'free',
                    created_at TEXT NOT NULL,
                    UNIQUE(paper_id, tag_type, tag)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_class_l1 ON paper_classification(l1)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_class_review "
                "ON paper_classification(needs_review)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_tags_tag ON paper_tags(tag)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_tags_paper ON paper_tags(paper_id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_tags_type ON paper_tags(tag_type)"
            )
        mark_initialized(self.db_path, tables)

    # ---------------------------- 写入 ---------------------------- #

    def save(self, classification: Classification) -> None:
        """保存机器分类结果（覆盖当前结果，同时刷新 auto_* 快照）。"""
        now = _now()
        existing = self.get(classification.paper_id)
        created_at = existing["created_at"] if existing else now

        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO paper_classification (
                    paper_id, title, status, l1, l2, l3, path_ids, path_names,
                    additional_paths, raw_path, confidence, needs_review, review_reasons,
                    reasoning, model, prompt_version, taxonomy_version,
                    auto_l1, auto_l2, auto_path_ids, auto_path_names,
                    auto_confidence, auto_needs_review,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET
                    title = excluded.title,
                    status = ?,
                    l1 = excluded.l1, l2 = excluded.l2, l3 = excluded.l3,
                    path_ids = excluded.path_ids, path_names = excluded.path_names,
                    additional_paths = excluded.additional_paths, raw_path = excluded.raw_path,
                    confidence = excluded.confidence,
                    needs_review = excluded.needs_review,
                    review_reasons = excluded.review_reasons,
                    reasoning = excluded.reasoning,
                    model = excluded.model, prompt_version = excluded.prompt_version,
                    taxonomy_version = excluded.taxonomy_version,
                    auto_l1 = excluded.auto_l1, auto_l2 = excluded.auto_l2,
                    auto_path_ids = excluded.auto_path_ids,
                    auto_path_names = excluded.auto_path_names,
                    auto_confidence = excluded.auto_confidence,
                    auto_needs_review = excluded.auto_needs_review,
                    updated_at = excluded.updated_at
                """,
                (
                    classification.paper_id,
                    classification.title[:500],
                    STATUS_AUTO,
                    classification.l1,
                    classification.l2,
                    classification.l3,
                    json.dumps(classification.path_ids, ensure_ascii=False),
                    json.dumps(classification.path_names, ensure_ascii=False),
                    json.dumps(classification.additional_paths, ensure_ascii=False),
                    json.dumps(classification.raw_path, ensure_ascii=False),
                    float(classification.confidence),
                    1 if classification.needs_review else 0,
                    json.dumps(classification.review_reasons, ensure_ascii=False),
                    classification.reasoning,
                    classification.model,
                    classification.prompt_version,
                    classification.taxonomy_version,
                    classification.l1,
                    classification.l2,
                    json.dumps(classification.path_ids, ensure_ascii=False),
                    json.dumps(classification.path_names, ensure_ascii=False),
                    float(classification.confidence),
                    1 if classification.needs_review else 0,
                    created_at,
                    now,
                    STATUS_AUTO,  # 重新分类：状态回到 auto
                ),
            )

        self.replace_tags(classification.paper_id, classification.keywords, TAG_KEYWORD)
        self.replace_tags(classification.paper_id, classification.methods, TAG_METHOD)
        self.replace_tags(classification.paper_id, classification.applications, TAG_APPLICATION)

    def replace_tags(self, paper_id: str, tags: Sequence[Tag], tag_type: str) -> None:
        """整体替换某一类标签。"""
        now = _now()
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM paper_tags WHERE paper_id = ? AND tag_type = ?",
                (paper_id, tag_type),
            )
            for tag in tags:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO paper_tags (paper_id, tag, tag_type, source, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (paper_id, tag.text, tag_type, tag.source, now),
                )

    def apply_manual(
        self,
        paper_id: str,
        *,
        path_ids: Sequence[str],
        path_names: Sequence[str],
        tags: dict[str, Sequence[Tag]] | None = None,
        note: str = "",
        mark_reviewed_only: bool = False,
    ) -> bool:
        """保存人工修改结果。

        Args:
            path_ids / path_names: 人工确定的分类路径（两者等长）。
            tags: 要替换的标签，键为 ``keyword`` / ``method`` / ``application``。
            note: 修改说明（留痕）。
            mark_reviewed_only: 仅标记为已确认，不改分类与标签。

        Returns:
            是否更新成功（论文不存在时 False）。
        """
        existing = self.get(paper_id)
        if existing is None:
            return False

        now = _now()
        status = STATUS_REVIEWED if mark_reviewed_only else STATUS_EDITED

        with self._connect() as connection:
            if mark_reviewed_only:
                connection.execute(
                    """
                    UPDATE paper_classification
                    SET status = ?, needs_review = 0, review_note = ?, updated_at = ?
                    WHERE paper_id = ?
                    """,
                    (status, note[:1000], now, paper_id),
                )
            else:
                if len(path_ids) != len(path_names):
                    raise ValueError("path_ids 与 path_names 长度不一致")
                connection.execute(
                    """
                    UPDATE paper_classification
                    SET status = ?, needs_review = 0,
                        l1 = ?, l2 = ?, l3 = ?,
                        path_ids = ?, path_names = ?,
                        review_note = ?, updated_at = ?
                    WHERE paper_id = ?
                    """,
                    (
                        status,
                        path_names[0] if path_names else None,
                        path_names[1] if len(path_names) > 1 else None,
                        path_names[2] if len(path_names) > 2 else None,
                        json.dumps(list(path_ids), ensure_ascii=False),
                        json.dumps(list(path_names), ensure_ascii=False),
                        note[:1000],
                        now,
                        paper_id,
                    ),
                )

        if tags and not mark_reviewed_only:
            for tag_type, tag_list in tags.items():
                self.replace_tags(paper_id, list(tag_list), tag_type)

        return True

    def clear(self, paper_id: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM paper_classification WHERE paper_id = ?", (paper_id,))
            connection.execute("DELETE FROM paper_tags WHERE paper_id = ?", (paper_id,))

    # ---------------------------- 查询 ---------------------------- #

    #: 需要从 JSON 字符串还原成列表的列
    JSON_LIST_COLUMNS: tuple[str, ...] = (
        "path_ids",
        "path_names",
        "additional_paths",
        "raw_path",
        "review_reasons",
        "auto_path_ids",
        "auto_path_names",
    )

    @classmethod
    def _decode_row(cls, record: dict[str, Any]) -> dict[str, Any]:
        """把一行的 JSON 列还原成列表，并把 needs_review 转成布尔。

        **所有查询入口都必须经过这里**：否则调用方拿到的是 JSON 字符串，
        对字符串做 ``" / ".join()`` 会得到逐字符拼接的结果（实测踩过这个坑）。
        """
        for key in cls.JSON_LIST_COLUMNS:
            if key in record:
                record[key] = _safe_json_list(record.get(key))
        if "needs_review" in record:
            record["needs_review"] = bool(record.get("needs_review"))
        return record

    def get(self, paper_id: str) -> dict[str, Any] | None:
        """读取一条记录（含解析后的标签）。"""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM paper_classification WHERE paper_id = ?", (paper_id,)
            ).fetchone()
            if row is None:
                return None
            record = dict(row)
            tags = connection.execute(
                "SELECT tag, tag_type, source FROM paper_tags WHERE paper_id = ? ORDER BY id",
                (paper_id,),
            ).fetchall()

        record["tags"] = [dict(tag) for tag in tags]
        return self._decode_row(record)

    def tags_of(self, paper_id: str, tag_type: str | None = None) -> list[str]:
        sql = "SELECT tag FROM paper_tags WHERE paper_id = ?"
        params: list[Any] = [paper_id]
        if tag_type:
            sql += " AND tag_type = ?"
            params.append(tag_type)
        with self._connect() as connection:
            rows = connection.execute(sql + " ORDER BY id", params).fetchall()
        return [row["tag"] for row in rows]

    def list_records(
        self,
        *,
        needs_review: bool | None = None,
        l1: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM paper_classification WHERE 1=1"
        params: list[Any] = []
        if needs_review is not None:
            sql += " AND needs_review = ?"
            params.append(1 if needs_review else 0)
        if l1:
            sql += " AND l1 = ?"
            params.append(l1)
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(int(limit))

        with self._connect() as connection:
            rows = connection.execute(sql, params).fetchall()

        return [self._decode_row(dict(row)) for row in rows]

    def list_by_tag(self, tag: str, limit: int = 100) -> list[dict[str, Any]]:
        """按标签查论文（标签表独立建表的意义所在）。"""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT c.* FROM paper_classification c
                JOIN paper_tags t ON t.paper_id = c.paper_id
                WHERE lower(t.tag) = lower(?)
                ORDER BY c.updated_at DESC LIMIT ?
                """,
                (tag, int(limit)),
            ).fetchall()
        return [self._decode_row(dict(row)) for row in rows]

    def classified_paper_ids(self) -> set[str]:
        with self._connect() as connection:
            rows = connection.execute("SELECT paper_id FROM paper_classification").fetchall()
        return {row["paper_id"] for row in rows}

    def stats(self) -> dict[str, Any]:
        """分类总览：状态分布、一级分类分布、待确认数量、标签 Top N。"""
        with self._connect() as connection:
            status_rows = connection.execute(
                "SELECT status, COUNT(*) AS n FROM paper_classification GROUP BY status"
            ).fetchall()
            l1_rows = connection.execute(
                "SELECT COALESCE(l1, '(未分类)') AS name, COUNT(*) AS n "
                "FROM paper_classification GROUP BY l1 ORDER BY n DESC"
            ).fetchall()
            review_count = connection.execute(
                "SELECT COUNT(*) AS n FROM paper_classification WHERE needs_review = 1"
            ).fetchone()["n"]
            total = connection.execute(
                "SELECT COUNT(*) AS n FROM paper_classification"
            ).fetchone()["n"]
            tag_rows = connection.execute(
                "SELECT tag, tag_type, COUNT(*) AS n FROM paper_tags "
                "GROUP BY tag, tag_type ORDER BY n DESC LIMIT 15"
            ).fetchall()

        return {
            "total": int(total),
            "needs_review": int(review_count),
            "by_status": {row["status"]: int(row["n"]) for row in status_rows},
            "by_l1": {row["name"]: int(row["n"]) for row in l1_rows},
            "top_tags": [
                {"tag": row["tag"], "type": row["tag_type"], "count": int(row["n"])}
                for row in tag_rows
            ],
        }


def _safe_json_list(value: Any) -> list:
    """把库里的 JSON 字符串还原成列表；损坏时返回空列表而不是抛错。"""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []
