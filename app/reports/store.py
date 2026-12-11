"""报告版本持久化：独立 SQLite（``data/api/report_versions.sqlite``）。

为什么独立库
------------
1. 回滚只需停止服务并删除本文件，不触碰 ``paper_registry_v2.sqlite`` 与 Chroma；
2. 报告是"追加式版本"，与论文元数据生命周期不同，混进主库会牵动所有读写方；
3. 与 ``research.sqlite`` / ``api_tasks.sqlite`` 的既有做法一致。

写入约束
--------
- 新报告**永远 INSERT 新行**，不 UPDATE 旧版本内容；
- 失败记录也 INSERT，但 ``status=failed``，``latest()`` 只返回成功版本；
- 用户编辑 / 恢复历史版本同样以新版本写入，``source`` 字段区分来源。

迁移沿用 ``app.core.schema_version.apply_migrations``，追加版本不改旧版本号。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.core.paths import PROJECT_ROOT
from app.core.schema_version import apply_migrations

from .schemas import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_PENDING,
    ReportEvidence,
    ReportVersion,
)

DEFAULT_REPORT_DB = PROJECT_ROOT / "data" / "api" / "report_versions.sqlite"
DEFAULT_SECTIONS_DIR = PROJECT_ROOT / "data" / "reports" / "sections"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS report_versions (
    report_id           TEXT PRIMARY KEY,
    paper_id            TEXT NOT NULL,
    report_type         TEXT NOT NULL,
    generation_version  INTEGER NOT NULL,
    source              TEXT NOT NULL DEFAULT 'model',
    status              TEXT NOT NULL DEFAULT 'pending',
    content             TEXT NOT NULL DEFAULT '{}',
    evidence            TEXT NOT NULL DEFAULT '[]',
    model_name          TEXT NOT NULL DEFAULT '',
    prompt_version      TEXT NOT NULL DEFAULT '',
    user_instruction    TEXT NOT NULL DEFAULT '',
    focus_sections      TEXT NOT NULL DEFAULT '[]',
    template_id         TEXT NOT NULL DEFAULT '',
    depth               TEXT NOT NULL DEFAULT 'standard',
    signature           TEXT NOT NULL DEFAULT '',
    error               TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE(paper_id, report_type, generation_version)
);
CREATE INDEX IF NOT EXISTS idx_report_versions_paper
    ON report_versions(paper_id, report_type, generation_version DESC);
CREATE INDEX IF NOT EXISTS idx_report_versions_status
    ON report_versions(status);
CREATE INDEX IF NOT EXISTS idx_report_versions_signature
    ON report_versions(signature);
"""

_MIGRATIONS: dict[int, Any] = {}
REPORT_SCHEMA_VERSION = max(_MIGRATIONS) if _MIGRATIONS else 0


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


class ReportStore:
    """``report_versions`` 表与章节中间结果文件存取。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        sections_dir: str | Path | None = None,
    ) -> None:
        # 在调用时读模块级变量：测试 conftest patch DEFAULT_* 即可生效，
        # 与 app.research.store / app.analysis.store 的做法一致。
        self.db_path = Path(db_path or DEFAULT_REPORT_DB)
        self.sections_dir = Path(sections_dir or DEFAULT_SECTIONS_DIR)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.sections_dir.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            if _MIGRATIONS:
                apply_migrations(conn, "report_versions", _MIGRATIONS)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---------------------------- 版本写入 ---------------------------- #

    def next_version(self, paper_id: str, report_type: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(generation_version), 0) + 1 AS n "
                "FROM report_versions WHERE paper_id=? AND report_type=?",
                (paper_id, report_type),
            ).fetchone()
        return int(row["n"] if row else 1)

    def create_pending(
        self,
        *,
        paper_id: str,
        report_type: str,
        model_name: str = "",
        prompt_version: str = "",
        user_instruction: str = "",
        focus_sections: list[str] | None = None,
        template_id: str = "",
        depth: str = "standard",
        signature: str = "",
        source: str = "model",
    ) -> ReportVersion:
        """INSERT 一条 pending 版本；不覆盖任何已有行。"""
        version = ReportVersion(
            report_id=f"RPT-{uuid.uuid4().hex[:12]}",
            paper_id=paper_id,
            report_type=report_type,
            generation_version=self.next_version(paper_id, report_type),
            source=source,
            status=STATUS_PENDING,
            model_name=model_name,
            prompt_version=prompt_version,
            user_instruction=user_instruction,
            focus_sections=list(focus_sections or []),
            template_id=template_id,
            depth=depth,
            signature=signature,
        )
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO report_versions("
                "report_id,paper_id,report_type,generation_version,source,status,"
                "content,evidence,model_name,prompt_version,user_instruction,"
                "focus_sections,template_id,depth,signature,error,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    version.report_id, paper_id, report_type, version.generation_version,
                    source, STATUS_PENDING, "{}", "[]", model_name, prompt_version,
                    user_instruction, _dumps(list(focus_sections or [])), template_id,
                    depth, signature, "", now, now,
                ),
            )
        return version

    def save_success(
        self,
        report_id: str,
        *,
        content: dict[str, Any],
        evidence: list[ReportEvidence],
    ) -> ReportVersion | None:
        """把 pending 版本标记为成功并写入内容（只写这一行）。"""
        now = _now()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE report_versions SET status=?, content=?, evidence=?, "
                "error='', updated_at=? WHERE report_id=? AND status=?",
                (STATUS_OK, _dumps(content),
                 _dumps([item.model_dump() for item in evidence]), now,
                 report_id, STATUS_PENDING),
            )
            if cursor.rowcount == 0:
                return None
        return self.get(report_id)

    def mark_failed(self, report_id: str, error: str) -> ReportVersion | None:
        """标记失败；失败版本保留为审计记录，不影响任何成功版本。"""
        now = _now()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE report_versions SET status=?, error=?, updated_at=? "
                "WHERE report_id=? AND status=?",
                (STATUS_FAILED, (error or "")[:2000], now, report_id, STATUS_PENDING),
            )
            if cursor.rowcount == 0:
                return None
        return self.get(report_id)

    # ---------------------------- 查询 ---------------------------- #

    @staticmethod
    def _decode(row: sqlite3.Row | None) -> ReportVersion | None:
        if row is None:
            return None
        data = dict(row)
        data["content"] = _loads(data.get("content"), {})
        data["focus_sections"] = _loads(data.get("focus_sections"), [])
        raw_evidence = _loads(data.get("evidence"), [])
        data["evidence"] = [
            ReportEvidence.model_validate(item)
            for item in raw_evidence if isinstance(item, dict)
        ]
        return ReportVersion.model_validate(data)

    def get(self, report_id: str) -> ReportVersion | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM report_versions WHERE report_id=?", (report_id,)
            ).fetchone()
        return self._decode(row)

    def latest(
        self,
        paper_id: str,
        report_type: str,
        *,
        only_success: bool = True,
    ) -> ReportVersion | None:
        """最新版本。默认只返回成功版本——失败生成不得成为"当前报告"。"""
        sql = (
            "SELECT * FROM report_versions WHERE paper_id=? AND report_type=?"
        )
        params: list[Any] = [paper_id, report_type]
        if only_success:
            sql += " AND status=?"
            params.append(STATUS_OK)
        sql += " ORDER BY generation_version DESC LIMIT 1"
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return self._decode(row)

    def list_versions(
        self,
        paper_id: str,
        report_type: str | None = None,
        *,
        limit: int = 50,
    ) -> list[ReportVersion]:
        sql = "SELECT * FROM report_versions WHERE paper_id=?"
        params: list[Any] = [paper_id]
        if report_type:
            sql += " AND report_type=?"
            params.append(report_type)
        sql += " ORDER BY report_type, generation_version DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [item for item in (self._decode(row) for row in rows) if item is not None]

    def find_by_signature(self, signature: str) -> ReportVersion | None:
        """命中相同签名的成功版本即复用（不调用模型）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM report_versions WHERE signature=? AND status=? "
                "ORDER BY created_at DESC LIMIT 1",
                (signature, STATUS_OK),
            ).fetchone()
        return self._decode(row)

    def paper_ids_without_report(self, report_type: str) -> list[str]:
        """库中已有报告论文的补集，供批量生成使用。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT paper_id FROM report_versions "
                "WHERE report_type=? AND status=?",
                (report_type, STATUS_OK),
            ).fetchall()
        return [str(row["paper_id"]) for row in rows]

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT report_type, status, COUNT(*) AS n FROM report_versions "
                "GROUP BY report_type, status"
            ).fetchall()
        result: dict[str, Any] = {}
        for row in rows:
            result.setdefault(str(row["report_type"]), {})[str(row["status"])] = int(row["n"])
        return result

    # ---------------------------- 章节中间结果 ---------------------------- #

    def sections_path(self, paper_id: str, signature: str) -> Path:
        safe = paper_id.replace("/", "_").replace("\\", "_")
        safe_sig = signature.replace("/", "_").replace("\\", "_")
        return self.sections_dir / f"{safe}.{safe_sig}.json"

    def save_sections(self, paper_id: str, signature: str, sections: list[dict[str, Any]]) -> Path:
        path = self.sections_path(paper_id, signature)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_dumps(sections), encoding="utf-8")
        return path

    def load_sections(self, paper_id: str, signature: str) -> list[dict[str, Any]] | None:
        path = self.sections_path(paper_id, signature)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, list) else None


__all__ = [
    "DEFAULT_REPORT_DB", "DEFAULT_SECTIONS_DIR", "REPORT_SCHEMA_VERSION",
    "ReportStore",
]
