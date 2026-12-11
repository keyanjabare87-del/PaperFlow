"""下载状态管理（SQLite）。

职责边界：**只管下载状态，不登记论文元数据**。
论文元数据仍由 `data/database/paper_registry.py` 的 `PaperRegistry` 负责；
本表通过 ``paper_id`` 与之关联（下载成功后才会有 ``P-`` 开头的 paper_id），
因此**不存在第二套论文登记系统**。

表结构 `paper_downloads`
------------------------
必需字段（需求指定）：``paper_id`` / ``pdf_path`` / ``pdf_url`` / ``download_source`` /
``license`` / ``file_hash`` / ``download_status`` / ``download_time`` / ``error_message``

补充字段（为可运维性）：
``candidate_id``  候选 ID（`C-...`），**下载前就有**，作为表主键
``title``         便于状态查询时直接阅读，避免每次都去 join papers
``duplicate_of``  重复文件时指向已入库的 paper_id
``attempts``      累计尝试次数（用于跨运行重试控制）
``started_at``    本次开始时间；配合 ``reset_stale`` 回收进程崩溃遗留的 downloading
``created_at``/``updated_at``  审计用

状态机
------
::

    pending ──► downloading ──► downloaded
                    │           └─► duplicate        （哈希命中已入库文件）
                    ├─► unavailable                  （非 OA / 链接失效 / 被访问控制拒绝）
                    ├─► invalid_pdf                  （HTML 页 / 截断 / 加密 / 0 页）
                    └─► failed                       （重试耗尽或不可重试的网络错误）

``failed`` 在满足 ``attempts < max_attempts`` 时可再次进入 ``downloading``；
其余为终态，需 ``--force`` 才会重做。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

# 状态常量
PENDING = "pending"
DOWNLOADING = "downloading"
DOWNLOADED = "downloaded"
FAILED = "failed"
UNAVAILABLE = "unavailable"
INVALID_PDF = "invalid_pdf"
DUPLICATE = "duplicate"

#: 全部合法状态
ALL_STATUSES: tuple[str, ...] = (
    PENDING,
    DOWNLOADING,
    DOWNLOADED,
    FAILED,
    UNAVAILABLE,
    INVALID_PDF,
    DUPLICATE,
)

#: 终态（不再自动重试）
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {DOWNLOADED, UNAVAILABLE, INVALID_PDF, DUPLICATE}
)

#: 需求要求的六个状态（用于自检：确保未被误删）
REQUIRED_STATUSES: tuple[str, ...] = (
    PENDING,
    DOWNLOADING,
    DOWNLOADED,
    FAILED,
    UNAVAILABLE,
    INVALID_PDF,
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class DownloadManager:
    """`paper_downloads` 表的读写与状态流转。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            from .config import DownloadConfig

            db_path = DownloadConfig.from_env().database_path
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    # ---------------------------- 初始化 ---------------------------- #

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """打开连接并在退出时**关闭**。

        注意：`with sqlite3.connect(...)` 只管理事务、不关闭连接，
        在 Windows 上会留下文件句柄导致库文件无法删除/移动，
        批量下载时还会累积句柄。因此这里显式 close。
        """
        connection = sqlite3.connect(self.db_path, timeout=15.0)
        connection.row_factory = sqlite3.Row
        # 并发下载时多线程写同一库，busy_timeout 可显著减少 locked 错误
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
        # （build_services 每个 pipeline 任务都会构造本 manager）。
        from app.core.schema_guard import already_initialized, mark_initialized

        tables = ("paper_downloads", "paper_ccf_evidence")
        if already_initialized(self.db_path, tables):
            return
        with self._connect() as connection:
            # 不使用 WAL：在部分环境（含受管控的文件系统/容器）下，WAL 需要创建 -shm
            # 共享内存文件，失败时并发写入会报 "attempt to write a readonly database"。
            # 本项目写入都是毫秒级短事务，靠 busy_timeout 串行化已足够。
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_downloads (
                    candidate_id     TEXT PRIMARY KEY,
                    paper_id         TEXT,
                    title            TEXT NOT NULL DEFAULT '',
                    pdf_url          TEXT,
                    pdf_path         TEXT,
                    download_source  TEXT,
                    license          TEXT,
                    file_hash        TEXT,
                    download_status  TEXT NOT NULL DEFAULT 'pending',
                    download_time    TEXT,
                    error_message    TEXT,
                    duplicate_of     TEXT,
                    attempts         INTEGER NOT NULL DEFAULT 0,
                    size_bytes       INTEGER,
                    started_at       TEXT,
                    created_at       TEXT NOT NULL,
                    updated_at       TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_downloads_status "
                "ON paper_downloads(download_status)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_downloads_hash "
                "ON paper_downloads(file_hash)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_downloads_paper "
                "ON paper_downloads(paper_id)"
            )
            # CCF 认证证据：下载时留档，供事后复核"为什么判定为 CCF-A"
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_ccf_evidence (
                    paper_id           TEXT PRIMARY KEY,
                    candidate_id       TEXT,
                    status             TEXT NOT NULL,
                    rank               TEXT,
                    catalog_version    TEXT,
                    catalog_sha256     TEXT,
                    venue_raw          TEXT,
                    venue_canonical    TEXT,
                    venue_type         TEXT,
                    venue_category     TEXT,
                    match_mode         TEXT,
                    match_note         TEXT,
                    matched_entry      TEXT,
                    checked_at         TEXT,
                    created_at         TEXT NOT NULL,
                    updated_at         TEXT NOT NULL
                )
                """
            )
        mark_initialized(self.db_path, tables)

    # ---------------------------- 写入 ---------------------------- #

    def ensure(
        self,
        candidate_id: str,
        title: str = "",
        pdf_url: str | None = None,
        download_source: str | None = None,
        license_text: str | None = None,
    ) -> dict[str, Any]:
        """确保记录存在，并刷新描述性字段（**不 touching 状态**）。"""
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO paper_downloads (
                    candidate_id, title, pdf_url, download_source, license,
                    download_status, attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(candidate_id) DO UPDATE SET
                    title = excluded.title,
                    pdf_url = COALESCE(excluded.pdf_url, paper_downloads.pdf_url),
                    download_source = COALESCE(
                        excluded.download_source, paper_downloads.download_source
                    ),
                    license = COALESCE(excluded.license, paper_downloads.license),
                    updated_at = excluded.updated_at
                """,
                (
                    candidate_id,
                    title[:500],
                    pdf_url,
                    download_source,
                    license_text,
                    PENDING,
                    now,
                    now,
                ),
            )
        return self.get(candidate_id) or {}

    def mark_downloading(self, candidate_id: str) -> int:
        """进入 downloading 状态，attempts +1，返回新的 attempts。"""
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE paper_downloads
                SET download_status = ?, attempts = attempts + 1,
                    started_at = ?, updated_at = ?, error_message = NULL
                WHERE candidate_id = ?
                """,
                (DOWNLOADING, now, now, candidate_id),
            )
            row = connection.execute(
                "SELECT attempts FROM paper_downloads WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
        return int(row["attempts"]) if row else 0

    def mark_downloaded(
        self,
        candidate_id: str,
        paper_id: str,
        pdf_path: str | Path,
        file_hash: str,
        size_bytes: int,
        download_time: str | None = None,
        download_source: str | None = None,
        license_text: str | None = None,
        pdf_url: str | None = None,
    ) -> None:
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE paper_downloads
                SET download_status = ?, paper_id = ?, pdf_path = ?, file_hash = ?,
                    size_bytes = ?, download_time = ?, error_message = NULL,
                    duplicate_of = NULL,
                    download_source = COALESCE(?, download_source),
                    license = COALESCE(?, license),
                    pdf_url = COALESCE(?, pdf_url),
                    updated_at = ?
                WHERE candidate_id = ?
                """,
                (
                    DOWNLOADED,
                    paper_id,
                    str(pdf_path),
                    file_hash,
                    int(size_bytes),
                    download_time or now,
                    download_source,
                    license_text,
                    pdf_url,
                    now,
                    candidate_id,
                ),
            )

    def mark_duplicate(
        self,
        candidate_id: str,
        duplicate_of: str,
        file_hash: str | None = None,
        pdf_path: str | None = None,
        size_bytes: int | None = None,
        paper_id: str | None = None,
    ) -> None:
        """哈希命中已入库文件：不复制文件，指向已有路径。"""
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE paper_downloads
                SET download_status = ?, duplicate_of = ?, file_hash = ?,
                    paper_id = COALESCE(?, paper_id),
                    pdf_path = COALESCE(?, pdf_path),
                    size_bytes = COALESCE(?, size_bytes),
                    download_time = ?, updated_at = ?,
                    error_message = ?
                WHERE candidate_id = ?
                """,
                (
                    DUPLICATE,
                    duplicate_of,
                    file_hash,
                    paper_id,
                    pdf_path,
                    size_bytes,
                    now,
                    now,
                    f"与已入库论文 {duplicate_of} 的文件内容相同（SHA256 一致）",
                    candidate_id,
                ),
            )

    def mark_failure(
        self,
        candidate_id: str,
        status: str,
        error_message: str,
        size_bytes: int | None = None,
    ) -> None:
        """把记录置为失败类状态（failed / unavailable / invalid_pdf）。"""
        if status not in {FAILED, UNAVAILABLE, INVALID_PDF}:
            raise ValueError(f"mark_failure 不支持状态 {status!r}")

        now = _now()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE paper_downloads
                SET download_status = ?, error_message = ?, updated_at = ?,
                    download_time = COALESCE(download_time, ?),
                    size_bytes = COALESCE(?, size_bytes)
                WHERE candidate_id = ?
                """,
                (status, (error_message or "")[:1000], now, now, size_bytes, candidate_id),
            )

    # ---------------------------- 查询 ---------------------------- #

    def get(self, candidate_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM paper_downloads WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
        return dict(row) if row else None

    def find_by_hash(self, file_hash: str) -> dict[str, Any] | None:
        """按文件哈希查已下载记录（用于跨运行去重）。"""
        if not file_hash:
            return None
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM paper_downloads
                WHERE file_hash = ? AND download_status IN (?, ?)
                ORDER BY updated_at DESC LIMIT 1
                """,
                (file_hash, DOWNLOADED, DUPLICATE),
            ).fetchone()
        return dict(row) if row else None

    def save_ccf_evidence(
        self,
        paper_id: str,
        candidate_id: str,
        verdict: dict[str, Any],
    ) -> None:
        """保存 CCF 判定证据（下载后留档，可复核）。"""
        now = _now()
        matched = verdict.get("matched_entry") or {}
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO paper_ccf_evidence (
                    paper_id, candidate_id, status, rank, catalog_version,
                    catalog_sha256, venue_raw, venue_canonical, venue_type,
                    venue_category, match_mode, match_note, matched_entry,
                    checked_at, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(paper_id) DO UPDATE SET
                    candidate_id=excluded.candidate_id,
                    status=excluded.status,
                    rank=excluded.rank,
                    catalog_version=excluded.catalog_version,
                    catalog_sha256=excluded.catalog_sha256,
                    venue_raw=excluded.venue_raw,
                    venue_canonical=excluded.venue_canonical,
                    venue_type=excluded.venue_type,
                    venue_category=excluded.venue_category,
                    match_mode=excluded.match_mode,
                    match_note=excluded.match_note,
                    matched_entry=excluded.matched_entry,
                    checked_at=excluded.checked_at,
                    updated_at=excluded.updated_at
                """,
                (
                    paper_id,
                    candidate_id,
                    str(verdict.get("status") or "UNKNOWN"),
                    verdict.get("rank"),
                    verdict.get("catalog_version"),
                    verdict.get("catalog_source_sha256"),
                    verdict.get("venue_raw"),
                    verdict.get("venue_canonical"),
                    verdict.get("venue_type"),
                    verdict.get("venue_category"),
                    verdict.get("match_mode"),
                    verdict.get("match_note"),
                    json.dumps(matched, ensure_ascii=False) if matched else None,
                    verdict.get("checked_at"),
                    now,
                    now,
                ),
            )

    def get_ccf_evidence(self, paper_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM paper_ccf_evidence WHERE paper_id = ?", (paper_id,)
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        if item.get("matched_entry"):
            try:
                item["matched_entry"] = json.loads(item["matched_entry"])
            except (TypeError, ValueError):
                item["matched_entry"] = None
        return item

    def list_records(
        self,
        status: str | Iterable[str] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM paper_downloads"
        params: list[Any] = []

        if status is not None:
            statuses = [status] if isinstance(status, str) else list(status)
            placeholders = ",".join("?" for _ in statuses)
            sql += f" WHERE download_status IN ({placeholders})"
            params.extend(statuses)

        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(int(limit))

        with self._connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def stats(self) -> dict[str, int]:
        """各状态计数（含 0 值，便于直接展示）。"""
        result = {status: 0 for status in ALL_STATUSES}
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT download_status, COUNT(*) AS total "
                "FROM paper_downloads GROUP BY download_status"
            ).fetchall()
        for row in rows:
            result[row["download_status"]] = int(row["total"])
        return result

    def total(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM paper_downloads"
            ).fetchone()
        return int(row["total"]) if row else 0

    def reset_stale(self, older_than_minutes: int = 60) -> int:
        """把超时仍处于 ``downloading`` 的记录改判为 ``failed``。

        用于回收「进程被强杀 / 断电」遗留的中间状态——否则该记录永远停在 downloading，
        既不会被重试，也无法被查询为失败。
        """
        from datetime import timedelta

        cutoff = (datetime.now() - timedelta(minutes=older_than_minutes)).isoformat(
            timespec="seconds"
        )
        now = _now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE paper_downloads
                SET download_status = ?, updated_at = ?,
                    error_message = '下载进程中断（超时未更新），已标记为失败'
                WHERE download_status = ?
                  AND (started_at IS NULL OR started_at <= ?)
                """,
                (FAILED, now, DOWNLOADING, cutoff),
            )
            return cursor.rowcount or 0
