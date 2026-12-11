"""解析与分析结果的持久化。

两级存储，各司其职
------------------
1. **原文级产物**（章节、页码、参考文献）→ ``data/parsed/{paper_id}.json``
   体积大、变动少，放文件系统；SQLite 只存路径。这样既有可读存档，
   又不必在库里塞几万字正文。
2. **结构化分析**（10 个字段）→ SQLite 表 ``paper_analysis``
   需要按 paper_id 查询、统计与 join，放库里更合适。

为什么新建表而不是给 ``papers`` 加列
------------------------------------
``papers`` 表已被 ingestion / RAG / 工具层共用，加列会牵动全部读写方；
且"解析/分析状态"的生命周期与论文元数据不同。新建表 + ``paper_id`` 关联，
既满足"结果可持久化"，又不动既有结构。

**不改 ``papers.index_status``**：该字段语义是"向量索引状态"
（pending/processing/indexed/failed），与"文本解析状态"不是一回事。
把解析状态混进去会让下游对 `indexed` 的语义产生歧义，因此解析/分析状态
独立记录在本表。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .schemas import AnalysisRecord, PaperAnalysis, ParsedPaper

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PARSED_DIR = PROJECT_ROOT / "data" / "parsed"

# 解析状态
PARSE_PENDING = "pending"
PARSE_PARSED = "parsed"
PARSE_NEEDS_OCR = "needs_ocr"
PARSE_FAILED = "failed"

# 分析状态
ANALYSIS_PENDING = "pending"
ANALYSIS_OK = "ok"
ANALYSIS_SKIPPED = "skipped"
ANALYSIS_FAILED = "failed"

PARSE_STATUSES: tuple[str, ...] = (PARSE_PENDING, PARSE_PARSED, PARSE_NEEDS_OCR, PARSE_FAILED)
ANALYSIS_STATUSES: tuple[str, ...] = (
    ANALYSIS_PENDING,
    ANALYSIS_OK,
    ANALYSIS_SKIPPED,
    ANALYSIS_FAILED,
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _default_db_path() -> Path:
    """与论文登记表同库，便于按 paper_id 关联。"""
    from data.database.paper_registry import DB_PATH

    return Path(DB_PATH)


class AnalysisStore:
    """``paper_analysis`` 表 + ``data/parsed`` 文件存取。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        parsed_dir: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else _default_db_path()
        self.parsed_dir = Path(parsed_dir) if parsed_dir else DEFAULT_PARSED_DIR
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.parsed_dir.mkdir(parents=True, exist_ok=True)
        self.initialize()

    # ---------------------------- 初始化 ---------------------------- #

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """短连接 + 显式关闭（Windows 上不关闭会导致库文件被占用）。"""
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
        # 首次建表串行化：4 个 store 并发初始化同一个库时，DDL 与日志模式切换
        # 会互相抢锁（压测实测 "attempt to write a readonly database"）。
        from app.core.schema_guard import serialized_init

        with serialized_init(self.db_path):
            self._initialize_locked()

    def _initialize_locked(self) -> None:
        # 幂等 DDL 的进程级去重：表已存在时跳过，省掉无谓的写锁获取
        # （build_services 每个 pipeline 任务都会构造本 store）。
        from app.core.schema_guard import already_initialized, mark_initialized

        if already_initialized(self.db_path, "paper_analysis"):
            return
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_analysis (
                    paper_id        TEXT PRIMARY KEY,
                    title           TEXT NOT NULL DEFAULT '',
                    parse_status    TEXT NOT NULL DEFAULT 'pending',
                    analysis_status TEXT NOT NULL DEFAULT 'pending',
                    model           TEXT DEFAULT '',
                    prompt_version  TEXT DEFAULT '',
                    page_count      INTEGER DEFAULT 0,
                    filled_fields   INTEGER DEFAULT 0,
                    evidence_valid  INTEGER,
                    parsed_path     TEXT,
                    analysis_json   TEXT,
                    error_message   TEXT,
                    created_at      TEXT NOT NULL,
                    updated_at      TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_analysis_parse_status "
                "ON paper_analysis(parse_status)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_analysis_status "
                "ON paper_analysis(analysis_status)"
            )
        mark_initialized(self.db_path, "paper_analysis")

    # ---------------------------- 解析产物（JSON 文件） ---------------------------- #

    def parsed_path(self, paper_id: str) -> Path:
        safe = paper_id.replace("/", "_").replace("\\", "_")
        return self.parsed_dir / f"{safe}.json"

    def save_parsed(self, parsed: ParsedPaper) -> Path:
        """把解析结果写成 JSON（含章节正文，便于人工核查与重建）。"""
        path = self.parsed_path(parsed.paper_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(parsed.model_dump(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    def load_parsed(self, paper_id: str) -> ParsedPaper | None:
        path = self.parsed_path(paper_id)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return ParsedPaper.model_validate(payload)

    # ---------------------------- 分析记录（SQLite） ---------------------------- #

    def ensure(self, paper_id: str, title: str = "") -> dict[str, Any]:
        """确保记录存在（不覆盖既有状态）。"""
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO paper_analysis (paper_id, title, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET
                    title = CASE WHEN excluded.title <> '' THEN excluded.title
                                 ELSE paper_analysis.title END,
                    updated_at = excluded.updated_at
                """,
                (paper_id, title[:500], now, now),
            )
        return self.get(paper_id) or {}

    def mark_parse(
        self,
        paper_id: str,
        parse_status: str,
        parsed_path: str | None = None,
        page_count: int = 0,
        error_message: str | None = None,
        title: str = "",
    ) -> None:
        if parse_status not in PARSE_STATUSES:
            raise ValueError(f"未知解析状态：{parse_status}")
        self.ensure(paper_id, title)
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE paper_analysis
                SET parse_status = ?, parsed_path = COALESCE(?, parsed_path),
                    page_count = ?, error_message = ?, updated_at = ?
                WHERE paper_id = ?
                """,
                (parse_status, parsed_path, page_count, error_message, _now(), paper_id),
            )

    def save_analysis(
        self,
        analysis: PaperAnalysis,
        parsed_path: str | None = None,
        page_count: int = 0,
    ) -> None:
        """写入/更新结构化分析结果。"""
        payload = json.dumps(analysis.model_dump(), ensure_ascii=False)
        now = _now()
        self.ensure(analysis.paper_id, analysis.title)
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE paper_analysis
                SET parse_status = ?, analysis_status = ?, model = ?, prompt_version = ?,
                    page_count = ?, filled_fields = ?, evidence_valid = ?,
                    parsed_path = COALESCE(?, parsed_path),
                    analysis_json = ?, error_message = NULL, updated_at = ?
                WHERE paper_id = ?
                """,
                (
                    PARSE_PARSED,
                    ANALYSIS_OK,
                    analysis.model,
                    analysis.prompt_version,
                    page_count,
                    analysis.filled_field_count(),
                    None if analysis.evidence_valid is None else int(analysis.evidence_valid),
                    parsed_path,
                    payload,
                    now,
                    analysis.paper_id,
                ),
            )

    def mark_analysis_failed(
        self,
        paper_id: str,
        analysis_status: str,
        error_message: str,
    ) -> None:
        if analysis_status not in ANALYSIS_STATUSES:
            raise ValueError(f"未知分析状态：{analysis_status}")
        self.ensure(paper_id)
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE paper_analysis
                SET analysis_status = ?, error_message = ?, updated_at = ?
                WHERE paper_id = ?
                """,
                (analysis_status, (error_message or "")[:2000], _now(), paper_id),
            )

    def get(self, paper_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM paper_analysis WHERE paper_id = ?", (paper_id,)
            ).fetchone()
        return dict(row) if row else None

    def load_analysis(self, paper_id: str) -> PaperAnalysis | None:
        """从库中还原完整的 :class:`PaperAnalysis`。"""
        record = self.get(paper_id)
        if not record or not record.get("analysis_json"):
            return None
        try:
            payload = json.loads(record["analysis_json"])
        except json.JSONDecodeError:
            return None
        return PaperAnalysis.model_validate(payload)

    def list_records(
        self,
        parse_status: str | None = None,
        analysis_status: str | None = None,
        limit: int = 100,
    ) -> list[AnalysisRecord]:
        sql = (
            "SELECT paper_id, title, parse_status, analysis_status, model, prompt_version, "
            "page_count, filled_fields, evidence_valid, parsed_path, created_at, updated_at, "
            "error_message FROM paper_analysis WHERE 1=1"
        )
        params: list[Any] = []
        if parse_status:
            sql += " AND parse_status = ?"
            params.append(parse_status)
        if analysis_status:
            sql += " AND analysis_status = ?"
            params.append(analysis_status)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(int(limit))

        with self._connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [AnalysisRecord.model_validate(dict(row)) for row in rows]

    def stats(self) -> dict[str, dict[str, int]]:
        """按解析状态与分析状态分别统计（含 0 值）。"""
        parse_counts = {status: 0 for status in PARSE_STATUSES}
        analysis_counts = {status: 0 for status in ANALYSIS_STATUSES}

        with self._connect() as connection:
            for row in connection.execute(
                "SELECT parse_status, COUNT(*) AS n FROM paper_analysis GROUP BY parse_status"
            ):
                parse_counts[row["parse_status"]] = int(row["n"])
            for row in connection.execute(
                "SELECT analysis_status, COUNT(*) AS n FROM paper_analysis GROUP BY analysis_status"
            ):
                analysis_counts[row["analysis_status"]] = int(row["n"])

        return {"parse": parse_counts, "analysis": analysis_counts}

    def analyzed_paper_ids(self) -> set[str]:
        """已成功完成分析（或判定为无需分析）的论文 ID 集合。"""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT paper_id FROM paper_analysis WHERE analysis_status IN (?, ?)",
                (ANALYSIS_OK, ANALYSIS_SKIPPED),
            ).fetchall()
        return {row["paper_id"] for row in rows}
