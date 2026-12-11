"""任务持久化：独立 SQLite（``data/api/api_tasks.sqlite``）。

设计说明
--------
- **不改既有库结构**：任务表放在独立文件，与 ``paper_registry_v2.sqlite`` 完全隔离；
  Phase 1 约束（不改数据库结构）仍然成立——这是一个新库，不是对旧库的迁移。
- 进程内 TaskManager 是权威；本表用于**崩溃后可查询**（重启时把 running 标记为 failed，
  pipeline 任务保留 ``thread_id`` 可从 LangGraph checkpoint 恢复）。
- 单写者：所有写操作经 TaskManager 的锁串行；连接短开短关（Windows 句柄）。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.core.schema_version import apply_migrations

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_tasks (
    task_id     TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    stage       TEXT NOT NULL DEFAULT '',
    message     TEXT NOT NULL DEFAULT '',
    params      TEXT NOT NULL DEFAULT '{}',
    progress    TEXT NOT NULL DEFAULT '[]',
    progress_seq INTEGER NOT NULL DEFAULT 0,
    result      TEXT,
    errors      TEXT NOT NULL DEFAULT '[]',
    thread_id   TEXT,
    resume_of   TEXT,
    resumable   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    started_at  TEXT,
    completed_at TEXT,
    result_summary TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_tasks_status ON api_tasks(status);
CREATE INDEX IF NOT EXISTS idx_api_tasks_created ON api_tasks(created_at);
CREATE TABLE IF NOT EXISTS api_idempotency (
    idem_key   TEXT PRIMARY KEY,
    task_id    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

# Phase 6：老库迁移——列存在性检查后增量 ALTER（仅本任务库，不触碰业务库）
_REQUIRED_COLUMNS = {
    "started_at": "TEXT",
    "completed_at": "TEXT",
    "result_summary": "TEXT",
    # 进度总行数（单调递增，永不回退）。progress 数组会被截断，
    # SSE 游标不能基于 len(progress)，必须基于这个序号（BUG-04）。
    "progress_seq": "INTEGER NOT NULL DEFAULT 0",
    "heartbeat_at": "TEXT",
}

_TERMINAL = ("completed", "failed", "cancelled")
_ALLOWED_TRANSITIONS = {
    "pending": {"running", "failed", "cancelled"},
    "running": {"completed", "failed", "cancelled"},
    "completed": set(), "failed": set(), "cancelled": set(),
}


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """v1 迁移：补齐 Phase 6 新增列（幂等，老库可能已手工加过）。"""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(api_tasks)")}
    for column, col_type in _REQUIRED_COLUMNS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE api_tasks ADD COLUMN {column} {col_type}")


#: 迁移表：新增迁移时追加 ``{n: 函数}``，不要修改已发布的版本号。
def _add_task_diagnostics(conn: sqlite3.Connection) -> None:
    _add_missing_columns(conn)


_MIGRATIONS = {1: _add_missing_columns, 2: _add_task_diagnostics}

#: 当前任务库 schema 版本（由迁移表推导，避免两处各写一个数字）。
TASK_SCHEMA_VERSION = max(_MIGRATIONS)


def _stable_params(params: dict[str, Any]) -> str:
    """参数指纹（不含时间戳类字段），用于双击去重。"""
    clean = {k: v for k, v in (params or {}).items() if k not in ("resume_of",)}
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, default=str)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TaskStore:
    """api_tasks 表的读写（仅本模块访问）。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """增量迁移（GAP-31：带版本记录，失败不会前进版本号）。"""
        apply_migrations(conn, "api_tasks", _MIGRATIONS)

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

    # ---------------------------- 写 ---------------------------- #

    # ---------------------------- 幂等键（Phase 6） ---------------------------- #

    def idem_get(self, idem_key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT task_id FROM api_idempotency WHERE idem_key = ?", (idem_key,)
            ).fetchone()
        return row["task_id"] if row else None

    def idem_put(self, idem_key: str, task_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO api_idempotency (idem_key, task_id, created_at) VALUES (?, ?, ?)",
                (idem_key, task_id, _now()),
            )

    def find_recent_duplicate(self, kind: str, params_key: str, window_seconds: int) -> str | None:
        """同类型同参数在时间窗内的任务视为重复提交（防双击），返回其 task_id。"""
        cutoff = datetime.fromisoformat(_now()).timestamp() - window_seconds
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT task_id, params, created_at FROM api_tasks
                WHERE kind = ? AND status IN ('pending', 'running')
                ORDER BY created_at DESC LIMIT 20
                """,
                (kind,),
            ).fetchall()
        for row in rows:
            try:
                created = datetime.fromisoformat(row["created_at"]).timestamp()
            except ValueError:
                continue
            if created < cutoff:
                continue
            try:
                old_params = json.loads(row["params"] or "{}")
            except ValueError:
                continue
            if _stable_params(old_params) == params_key:
                return row["task_id"]
        return None

    def find_resume(self, original_task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM api_tasks WHERE resume_of=? ORDER BY created_at DESC LIMIT 1",
                                (original_task_id,)).fetchone()
        return self._decode(row) if row else None

    # ---------------------------- 写 ---------------------------- #

    def mark_started(self, task_id: str) -> None:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE api_tasks SET status='running', started_at=COALESCE(started_at, ?), heartbeat_at=?, updated_at=? WHERE task_id=? AND status='pending'",
                (_now(), _now(), _now(), task_id),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"illegal task transition to running: {task_id}")

    def touch_heartbeat(self, task_id: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE api_tasks SET heartbeat_at=?,updated_at=? WHERE task_id=? AND status='running'",
                         (_now(), _now(), task_id))

    def mark_finished(
        self,
        task_id: str,
        *,
        status: str,
        message: str,
        result: dict[str, Any] | None = None,
        errors: list[Any] | None = None,
        result_summary: dict[str, Any] | None = None,
    ) -> None:
        with self._connect() as conn:
            if status not in _TERMINAL:
                raise ValueError(f"terminal status required: {status}")
            row = conn.execute("SELECT status FROM api_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None or status not in _ALLOWED_TRANSITIONS.get(row["status"], set()):
                raise ValueError(f"illegal task transition {row['status'] if row else 'missing'} -> {status}")
            cursor = conn.execute(
                """
                UPDATE api_tasks
                SET status=?, message=?, result=?, errors=?, result_summary=?,
                    completed_at=?, updated_at=?
                WHERE task_id=? AND status=?
                """,
                (
                    status,
                    message[:500],
                    json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
                    json.dumps(errors, ensure_ascii=False, default=str) if errors is not None else "[]",
                    json.dumps(result_summary, ensure_ascii=False, default=str) if result_summary else None,
                    _now(),
                    _now(),
                    task_id,
                    row["status"],
                ),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"task transition raced: {task_id}")

    def create(
        self,
        task_id: str,
        kind: str,
        params: dict[str, Any],
        *,
        thread_id: str | None = None,
        resume_of: str | None = None,
        resumable: bool = False,
    ) -> dict[str, Any]:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO api_tasks
                    (task_id, kind, status, params, thread_id, resume_of,
                     resumable, created_at, updated_at)
                VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    kind,
                    json.dumps(params, ensure_ascii=False),
                    thread_id,
                    resume_of,
                    int(resumable),
                    now,
                    now,
                ),
            )
        return self.get(task_id) or {}

    def update(
        self,
        task_id: str,
        *,
        status: str | None = None,
        stage: str | None = None,
        message: str | None = None,
        result: dict[str, Any] | None = None,
        errors: list[Any] | None = None,
        append_progress: str | None = None,
        progress_limit: int = 200,
        result_summary: dict[str, Any] | None = None,
    ) -> None:
        sets: list[str] = ["updated_at = ?"]
        values: list[Any] = [_now()]
        sets.append("heartbeat_at = ?")
        values.append(_now())
        if status is not None:
            sets.append("status = ?")
            values.append(status)
            if status in _TERMINAL:
                sets.append("completed_at = ?")
                values.append(_now())
        if stage is not None:
            sets.append("stage = ?")
            values.append(stage)
        if message is not None:
            sets.append("message = ?")
            values.append(message[:500])
        if result is not None:
            sets.append("result = ?")
            values.append(json.dumps(result, ensure_ascii=False, default=str))
        if errors is not None:
            sets.append("errors = ?")
            values.append(json.dumps(errors, ensure_ascii=False, default=str))
        if result_summary is not None:
            sets.append("result_summary = ?")
            values.append(json.dumps(result_summary, ensure_ascii=False, default=str))
        if append_progress is not None:
            # 占位：progress / progress_seq 的值要在同一个连接里读出来再填
            sets.append("progress = ?")
            values.append(None)
            sets.append("progress_seq = ?")
            values.append(None)
        values.append(task_id)
        with self._connect() as conn:
            if status is not None:
                row = conn.execute("SELECT status FROM api_tasks WHERE task_id=?", (task_id,)).fetchone()
                if row is None or status not in _ALLOWED_TRANSITIONS.get(row["status"], set()):
                    raise ValueError(f"illegal task transition {row['status'] if row else 'missing'} -> {status}")
            if append_progress is not None:
                # 读-改-写必须在**同一连接同一事务**内完成：
                # 分两个连接会丢行（并发 emit 时），且游标依赖单调序号。
                row = conn.execute(
                    "SELECT progress, progress_seq FROM api_tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                current = json.loads(row["progress"]) if row else []
                seq = int(row["progress_seq"] or 0) if row else 0
                current.append(append_progress)
                # values 末尾三项：progress 占位、progress_seq 占位、task_id
                values[len(values) - 3] = json.dumps(current[-progress_limit:], ensure_ascii=False)
                values[len(values) - 2] = seq + 1
            conn.execute(
                f"UPDATE api_tasks SET {', '.join(sets)} WHERE task_id = ?",
                values,
            )

    def _progress_of(self, task_id: str) -> list[str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT progress FROM api_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return json.loads(row["progress"]) if row else []

    # ---------------------------- 读 ---------------------------- #

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM api_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._decode(row) if row else None

    def list(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM api_tasks"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._decode(row) for row in rows]

    def counts(self) -> dict[str, int]:
        """按状态聚合任务数（单条 GROUP BY，供 Dashboard 使用）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM api_tasks GROUP BY status"
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}

    def mark_interrupted_on_startup(self, stale_seconds: int = 60) -> int:
        """只将心跳超时的遗留任务标为失败，避免并行服务实例误伤活任务。"""
        now = _now()
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max(30, stale_seconds))).isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute("""SELECT task_id,kind,stage FROM api_tasks
                WHERE status IN ('pending','running')
                AND COALESCE(heartbeat_at,updated_at,created_at) < ?""", (cutoff,)).fetchall()
            for row in rows:
                resumable = row["kind"] == "pipeline"
                error = {"code": "TASK_INTERRUPTED", "message": "服务重启后检测到任务心跳超时",
                         "stage": row["stage"], "retryable": resumable,
                         "recommended_action": "从断点恢复" if resumable else "检查阶段结果后重新提交"}
                conn.execute("""UPDATE api_tasks SET status='failed', resumable=?,
                    message='服务重启导致任务中断', errors=?, completed_at=?, updated_at=?
                    WHERE task_id=? AND status IN ('pending','running')""",
                    (int(resumable), json.dumps([error], ensure_ascii=False), now, now, row["task_id"]))
        return len(rows)

    # ---------------------------- 内部 ---------------------------- #

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for key in ("params", "progress", "errors"):
            try:
                data[key] = json.loads(data.get(key) or ("{}" if key == "params" else "[]"))
            except (TypeError, ValueError):
                data[key] = {} if key == "params" else []
        data["result"] = json.loads(data["result"]) if data.get("result") else None
        data["result_summary"] = (
            json.loads(data["result_summary"]) if data.get("result_summary") else None
        )
        data["resumable"] = bool(data.get("resumable"))
        return data
