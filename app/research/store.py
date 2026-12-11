"""研究 Agent 持久化：独立 SQLite（``data/api/research.sqlite``）。

设计（对齐 TaskStore 的规范）
----------------------------
- **独立库**：不改 ``paper_registry_v2.sqlite`` / ``api_tasks.sqlite``；
  回滚只需停止服务并删除本文件，已有论文数据零影响。
- **不重复存储可推导内容**：论文元数据不进本库，只存 ``paper_id`` 与证据定位；
  工具原始输出不落库，只存统一结果摘要 + 证据引用。
- **迁移**：使用 ``app.core.schema_version.apply_migrations``，追加版本不改写旧版本。

表职责
------
``research_sessions``  会话目标与状态
``research_plans``     计划快照（可编辑，含版本）
``research_steps``     步骤：目标/理由/工具/参数/状态/时间/结果/失败/重试原因
``research_evidence``  证据：paper_id + 页码/原文片段 + 来源工具 + 可追溯 ID
``research_decisions`` 用户确认/修改计划/跳过/重试等审计记录
``research_strategies`` 子问题拆解与检索策略（版本化）
``research_memory``     会话记忆：短期任务态 / 用户显式偏好 / 证据事实（分层）
``research_relations``  论文关系边（相关工作/引用），含来源与获取时间，去重
``research_checkpoints`` 安全检查点：暂停/恢复前核对副作用步骤
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.core.paths import PROJECT_ROOT
from app.core.schema_version import apply_migrations

DEFAULT_RESEARCH_DB = PROJECT_ROOT / "data" / "api" / "research.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS research_sessions (
    session_id    TEXT PRIMARY KEY,
    goal          TEXT NOT NULL,
    intent        TEXT NOT NULL DEFAULT 'explore',
    status        TEXT NOT NULL DEFAULT 'planning',
    scope         TEXT NOT NULL DEFAULT '{}',
    current_step  INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    completed_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_research_sessions_status ON research_sessions(status);

CREATE TABLE IF NOT EXISTS research_plans (
    plan_id       TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    version       INTEGER NOT NULL DEFAULT 1,
    summary       TEXT NOT NULL DEFAULT '',
    steps         TEXT NOT NULL DEFAULT '[]',
    status        TEXT NOT NULL DEFAULT 'draft',
    created_at    TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_research_plans_session ON research_plans(session_id, version);

CREATE TABLE IF NOT EXISTS research_steps (
    step_id       TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    plan_id       TEXT NOT NULL,
    ordinal       INTEGER NOT NULL,
    objective     TEXT NOT NULL,
    rationale     TEXT NOT NULL DEFAULT '',
    tool          TEXT NOT NULL DEFAULT '',
    params_digest TEXT NOT NULL DEFAULT '{}',
    status        TEXT NOT NULL DEFAULT 'pending',
    result_summary TEXT NOT NULL DEFAULT '',
    error         TEXT NOT NULL DEFAULT '',
    retryable     INTEGER NOT NULL DEFAULT 0,
    adjust_reason TEXT NOT NULL DEFAULT '',
    tool_call_id  TEXT NOT NULL DEFAULT '',
    result_metrics TEXT NOT NULL DEFAULT '{}',
    trace_id      TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    started_at    TEXT,
    ended_at      TEXT,
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_research_steps_session ON research_steps(session_id, ordinal);

CREATE TABLE IF NOT EXISTS research_evidence (
    evidence_id   TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    step_id       TEXT NOT NULL,
    paper_id      TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    page          INTEGER,
    quote         TEXT NOT NULL DEFAULT '',
    source_tool   TEXT NOT NULL DEFAULT '',
    coverage      TEXT NOT NULL DEFAULT 'full_text',
    dimension     TEXT NOT NULL DEFAULT '',
    candidate_id  TEXT NOT NULL DEFAULT '',
    verified      INTEGER,
    created_at    TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_research_evidence_session ON research_evidence(session_id);
CREATE INDEX IF NOT EXISTS idx_research_evidence_paper ON research_evidence(paper_id);

CREATE TABLE IF NOT EXISTS research_decisions (
    decision_id   TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    kind          TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_research_decisions_session ON research_decisions(session_id, created_at);

CREATE TABLE IF NOT EXISTS research_strategies (
    strategy_id   TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    version       INTEGER NOT NULL DEFAULT 1,
    content       TEXT NOT NULL DEFAULT '{}',
    source        TEXT NOT NULL DEFAULT 'rules',
    created_at    TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_research_strategies_session ON research_strategies(session_id, version);

CREATE TABLE IF NOT EXISTS research_memory (
    memory_id     TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    tier          TEXT NOT NULL,
    memory_key    TEXT NOT NULL,
    content       TEXT NOT NULL DEFAULT '{}',
    source        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    UNIQUE(session_id, tier, memory_key),
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_research_memory_session ON research_memory(session_id, tier);

CREATE TABLE IF NOT EXISTS research_relations (
    relation_id   TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    from_paper    TEXT NOT NULL DEFAULT '',
    to_paper      TEXT NOT NULL DEFAULT '',
    relation      TEXT NOT NULL DEFAULT 'related_topic',
    source        TEXT NOT NULL DEFAULT '',
    evidence_id   TEXT NOT NULL DEFAULT '',
    obtained_at   TEXT NOT NULL,
    UNIQUE(session_id, from_paper, to_paper, relation),
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_research_relations_session ON research_relations(session_id, relation);

CREATE TABLE IF NOT EXISTS research_checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    step_id       TEXT NOT NULL DEFAULT '',
    ordinal       INTEGER NOT NULL DEFAULT 0,
    state         TEXT NOT NULL DEFAULT '{}',
    safe          INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_research_checkpoints_session ON research_checkpoints(session_id, created_at);

CREATE TABLE IF NOT EXISTS research_narratives (
    session_id    TEXT PRIMARY KEY,
    content       TEXT NOT NULL DEFAULT '{}',
    source        TEXT NOT NULL DEFAULT 'template',
    model_info    TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);

CREATE TABLE IF NOT EXISTS research_semantic_conflicts (
    conflict_id   TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    evidence_a    TEXT NOT NULL,
    evidence_b    TEXT NOT NULL,
    relation      TEXT NOT NULL,
    reason        TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT 'model',
    created_at    TEXT NOT NULL,
    UNIQUE(session_id, evidence_a, evidence_b),
    FOREIGN KEY(session_id) REFERENCES research_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_research_semantic_conflicts_session ON research_semantic_conflicts(session_id);

CREATE TABLE IF NOT EXISTS research_events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    event      TEXT NOT NULL,
    data       TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_research_events_session ON research_events(session_id, seq);

-- Agent Runtime trace（v4）：thread_id=会话，run_id=任务实例，trace_id=执行轨迹
CREATE TABLE IF NOT EXISTS research_traces (
    trace_id      TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    run_id        TEXT NOT NULL,
    goal          TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'running',
    terminate_reason TEXT NOT NULL DEFAULT '',
    budget        TEXT NOT NULL DEFAULT '{}',
    result        TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_research_traces_session ON research_traces(session_id, run_id);

CREATE TABLE IF NOT EXISTS research_trace_events (
    event_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id      TEXT NOT NULL,
    kind          TEXT NOT NULL,
    payload       TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    FOREIGN KEY(trace_id) REFERENCES research_traces(trace_id)
);
CREATE INDEX IF NOT EXISTS idx_research_trace_events_trace ON research_trace_events(trace_id, event_id);
"""

_REQUIRED_COLUMNS: dict[str, dict[str, str]] = {}


def _migrate_v1(conn: sqlite3.Connection) -> None:
    for table, columns in _REQUIRED_COLUMNS.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not existing:
            continue
        for column, col_type in columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """增量升级 v1 库：步骤增加机器可读指标/追踪列。

    新表由 ``_SCHEMA`` 的 ``CREATE TABLE IF NOT EXISTS`` 创建，此处只补列；
    每列先检查再 ALTER，保证迁移可安全重试。
    """
    existing = {row[1] for row in conn.execute("PRAGMA table_info(research_steps)")}
    if not existing:
        return
    for column, col_type in (
        ("result_metrics", "TEXT NOT NULL DEFAULT '{}'"),
        ("trace_id", "TEXT NOT NULL DEFAULT ''"),
        ("checkpoint_id", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in existing:
            conn.execute(f"ALTER TABLE research_steps ADD COLUMN {column} {col_type}")

    evidence_columns = {row[1] for row in conn.execute("PRAGMA table_info(research_evidence)")}
    if evidence_columns:
        for column, col_type in (
            ("dimension", "TEXT NOT NULL DEFAULT ''"),
            ("candidate_id", "TEXT NOT NULL DEFAULT ''"),
            ("verified", "INTEGER"),
        ):
            if column not in evidence_columns:
                conn.execute(f"ALTER TABLE research_evidence ADD COLUMN {column} {col_type}")


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """增量升级 v2 库：模型综述与语义冲突结果表。

    与 ``_SCHEMA`` 中的定义保持一致；逐条 CREATE IF NOT EXISTS，可安全重试。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS research_narratives ("
        "session_id TEXT PRIMARY KEY, content TEXT NOT NULL DEFAULT '{}',"
        " source TEXT NOT NULL DEFAULT 'template', model_info TEXT NOT NULL DEFAULT '{}',"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " FOREIGN KEY(session_id) REFERENCES research_sessions(session_id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS research_semantic_conflicts ("
        "conflict_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,"
        " evidence_a TEXT NOT NULL, evidence_b TEXT NOT NULL, relation TEXT NOT NULL,"
        " reason TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'model',"
        " created_at TEXT NOT NULL, UNIQUE(session_id, evidence_a, evidence_b),"
        " FOREIGN KEY(session_id) REFERENCES research_sessions(session_id))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_research_semantic_conflicts_session"
        " ON research_semantic_conflicts(session_id)"
    )


def _migrate_v4(conn: sqlite3.Connection) -> None:
    """v4：Agent Runtime trace 表（只新增，不改写既有表；删表即可回滚）。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS research_traces ("
        "trace_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, run_id TEXT NOT NULL,"
        " goal TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'running',"
        " terminate_reason TEXT NOT NULL DEFAULT '', budget TEXT NOT NULL DEFAULT '{}',"
        " result TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_research_traces_session"
        " ON research_traces(session_id, run_id)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS research_trace_events ("
        "event_id INTEGER PRIMARY KEY AUTOINCREMENT, trace_id TEXT NOT NULL,"
        " kind TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,"
        " FOREIGN KEY(trace_id) REFERENCES research_traces(trace_id))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_research_trace_events_trace"
        " ON research_trace_events(trace_id, event_id)"
    )


_MIGRATIONS = {1: _migrate_v1, 2: _migrate_v2, 3: _migrate_v3, 4: _migrate_v4}
RESEARCH_SCHEMA_VERSION = max(_MIGRATIONS)


def _now() -> str:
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


class ResearchStore:
    def __init__(self, db_path: str | Path = DEFAULT_RESEARCH_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            apply_migrations(conn, "research", _MIGRATIONS)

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

    # ---------------- session ---------------- #

    def create_session(self, session_id: str, goal: str, intent: str, scope: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO research_sessions(session_id,goal,intent,status,scope,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (session_id, goal, intent, "planning", _dumps(scope), now, now),
            )
        return self.get_session(session_id) or {}

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM research_sessions WHERE session_id=?", (session_id,)).fetchone()
        return self._session_dict(row)

    def update_session(self, session_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"goal", "intent", "status", "scope", "current_step", "completed_at"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return self.get_session(session_id)
        if "scope" in sets:
            sets["scope"] = _dumps(sets["scope"])
        sets["updated_at"] = _now()
        with self._connect() as conn:
            conn.execute(
                f"UPDATE research_sessions SET {', '.join(k + '=?' for k in sets)} WHERE session_id=?",
                (*sets.values(), session_id),
            )
        return self.get_session(session_id)

    def list_sessions(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM research_sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._session_dict(row) for row in rows]

    def list_by_status(self, statuses: list[str], limit: int = 100) -> list[dict[str, Any]]:
        """按状态查询会话（服务启动时恢复中断会话用）。"""
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM research_sessions WHERE status IN ({placeholders})"
                " ORDER BY updated_at LIMIT ?",
                (*statuses, limit),
            ).fetchall()
        return [self._session_dict(row) for row in rows]

    def mark_interrupted(self, session_id: str) -> None:
        """进程重启后把残留 running 状态改为 paused（执行线程已不存在）。"""
        with self._connect() as conn:
            conn.execute(
                "UPDATE research_sessions SET status='paused', updated_at=? "
                "WHERE session_id=? AND status='running'",
                (_now(), session_id),
            )

    def recover_running_to_paused(self) -> int:
        """把所有 running 会话标记为 paused，返回受影响行数。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE research_sessions SET status='paused', updated_at=? WHERE status='running'",
                (_now(),),
            )
            return cursor.rowcount or 0

    @staticmethod
    def _session_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["scope"] = _loads(data.get("scope"), {})
        return data

    # ---------------- plan ---------------- #

    def save_plan(self, plan_id: str, session_id: str, steps: list[dict[str, Any]], summary: str = "") -> dict[str, Any]:
        with self._connect() as conn:
            version = conn.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM research_plans WHERE session_id=?", (session_id,)
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO research_plans(plan_id,session_id,version,summary,steps,status,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (plan_id, session_id, version, summary, _dumps(steps), "draft", _now()),
            )
        return self.get_plan(plan_id) or {}

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM research_plans WHERE plan_id=?", (plan_id,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["steps"] = _loads(data.get("steps"), [])
        return data

    def latest_plan(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM research_plans WHERE session_id=? ORDER BY version DESC LIMIT 1", (session_id,)
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["steps"] = _loads(data.get("steps"), [])
        return data

    def set_plan_status(self, plan_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE research_plans SET status=? WHERE plan_id=?", (status, plan_id))

    # ---------------- steps ---------------- #

    def add_steps(self, plan_id: str, session_id: str, steps: list[dict[str, Any]]) -> None:
        now = _now()
        with self._connect() as conn:
            for index, step in enumerate(steps):
                conn.execute(
                    "INSERT OR REPLACE INTO research_steps("
                    "step_id,session_id,plan_id,ordinal,objective,rationale,tool,params_digest,"
                    "status,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        step["step_id"], session_id, plan_id, int(step.get("ordinal", index)),
                        step.get("objective", ""), step.get("rationale", ""),
                        step.get("tool", ""), _dumps(step.get("params", {})),
                        step.get("status", "pending"), now,
                    ),
                )

    def get_step(self, step_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM research_steps WHERE step_id=?", (step_id,)).fetchone()
        return self._step_dict(row)

    def list_steps(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM research_steps WHERE session_id=? ORDER BY ordinal", (session_id,)
            ).fetchall()
        return [self._step_dict(row) for row in rows]

    def update_step(self, step_id: str, **fields: Any) -> None:
        allowed = {
            "status", "result_summary", "error", "retryable", "adjust_reason",
            "tool_call_id", "started_at", "ended_at", "params_digest", "objective", "rationale", "tool",
            "result_metrics", "trace_id", "checkpoint_id",
        }
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        if "params_digest" in sets:
            sets["params_digest"] = _dumps(sets["params_digest"])
        if "result_metrics" in sets:
            sets["result_metrics"] = _dumps(sets["result_metrics"])
        if "retryable" in sets:
            sets["retryable"] = 1 if sets["retryable"] else 0
        with self._connect() as conn:
            conn.execute(
                f"UPDATE research_steps SET {', '.join(k + '=?' for k in sets)} WHERE step_id=?",
                (*sets.values(), step_id),
            )

    def delete_steps_after(self, plan_id: str, ordinal: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM research_steps WHERE plan_id=? AND ordinal>?", (plan_id, ordinal))

    @staticmethod
    def _step_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["params"] = _loads(data.get("params_digest"), {})
        data["result_metrics"] = _loads(data.get("result_metrics"), {})
        data.pop("params_digest", None)
        data["retryable"] = bool(data.get("retryable"))
        return data

    # ---------------- evidence ---------------- #

    def add_evidence(self, session_id: str, step_id: str, items: list[dict[str, Any]]) -> None:
        now = _now()
        with self._connect() as conn:
            for item in items:
                conn.execute(
                    "INSERT OR REPLACE INTO research_evidence("
                    "evidence_id,session_id,step_id,paper_id,title,page,quote,source_tool,coverage,"
                    "dimension,candidate_id,verified,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        item["evidence_id"], session_id, step_id,
                        item.get("paper_id", ""), item.get("title", ""),
                        item.get("page"), item.get("quote", ""),
                        item.get("source_tool", ""), item.get("coverage", "full_text"),
                        item.get("dimension", ""), item.get("candidate_id", ""),
                        None if item.get("verified") is None else int(bool(item["verified"])),
                        now,
                    ),
                )

    def list_evidence(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM research_evidence WHERE session_id=? ORDER BY created_at, evidence_id",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------------- decisions ---------------- #

    def add_decision(self, session_id: str, kind: str, detail: dict[str, Any]) -> None:
        with self._connect() as conn:
            import uuid
            conn.execute(
                "INSERT INTO research_decisions(decision_id,session_id,kind,detail,created_at)"
                " VALUES(?,?,?,?,?)",
                (f"D-{uuid.uuid4().hex[:12]}", session_id, kind, _dumps(detail), _now()),
            )

    def list_decisions(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM research_decisions WHERE session_id=? ORDER BY created_at", (session_id,)
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["detail"] = _loads(data.get("detail"), {})
            result.append(data)
        return result

    # ---------------- 事件（跨进程 SSE 共享） ---------------- #

    def append_event(self, session_id: str, event: str, data: dict[str, Any]) -> int:
        """写入一条事件，返回自增序号（作为 SSE 游标）。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO research_events(session_id,event,data,created_at) VALUES(?,?,?,?)",
                (session_id, event, _dumps(data), _now()),
            )
            return int(cursor.lastrowid or 0)

    def list_events(self, session_id: str, since: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT seq,event,data,created_at FROM research_events"
                " WHERE session_id=? AND seq>? ORDER BY seq LIMIT ?",
                (session_id, since, limit),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["data"] = _loads(item.get("data"), {})
            result.append(item)
        return result

    def clear_events(self, session_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM research_events WHERE session_id=?", (session_id,))

    # ---------------- Agent Runtime trace ---------------- #

    def create_trace(self, trace_id: str, session_id: str, run_id: str, goal: str) -> dict[str, Any]:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO research_traces("
                "trace_id,session_id,run_id,goal,status,terminate_reason,budget,result,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (trace_id, session_id, run_id, goal, "running", "", "{}", "{}", now, now),
            )
        return self.get_trace(trace_id) or {}

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM research_traces WHERE trace_id=?", (trace_id,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["budget"] = _loads(data.get("budget"), {})
        data["result"] = _loads(data.get("result"), {})
        return data

    def list_traces(self, session_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if session_id:
                rows = conn.execute(
                    "SELECT * FROM research_traces WHERE session_id=? ORDER BY created_at DESC LIMIT ?",
                    (session_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM research_traces ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["budget"] = _loads(item.get("budget"), {})
            item["result"] = _loads(item.get("result"), {})
            result.append(item)
        return result

    def update_trace(self, trace_id: str, **fields: Any) -> None:
        allowed = {"status", "terminate_reason", "budget", "result"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        if "budget" in sets:
            sets["budget"] = _dumps(sets["budget"])
        if "result" in sets:
            sets["result"] = _dumps(sets["result"])
        sets["updated_at"] = _now()
        with self._connect() as conn:
            conn.execute(
                f"UPDATE research_traces SET {', '.join(k + '=?' for k in sets)} WHERE trace_id=?",
                (*sets.values(), trace_id),
            )

    def append_trace_event(self, trace_id: str, kind: str, payload: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO research_trace_events(trace_id,kind,payload,created_at) VALUES(?,?,?,?)",
                (trace_id, kind, _dumps(payload), _now()),
            )

    def list_trace_events(self, trace_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT event_id,kind,payload,created_at FROM research_trace_events"
                " WHERE trace_id=? ORDER BY event_id",
                (trace_id,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = _loads(item.get("payload"), {})
            result.append(item)
        return result

    # ---------------- strategy ---------------- #

    def save_strategy(
        self, session_id: str, content: dict[str, Any], source: str = "rules"
    ) -> dict[str, Any]:
        import uuid

        strategy_id = f"RT-{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            version = conn.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM research_strategies WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO research_strategies(strategy_id,session_id,version,content,source,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (strategy_id, session_id, version, _dumps(content), source, _now()),
            )
        return self.get_strategy(strategy_id) or {}

    def get_strategy(self, strategy_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM research_strategies WHERE strategy_id=?", (strategy_id,)
            ).fetchone()
        return self._strategy_dict(row)

    def latest_strategy(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM research_strategies WHERE session_id=? ORDER BY version DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return self._strategy_dict(row)

    @staticmethod
    def _strategy_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["content"] = _loads(data.get("content"), {})
        return data

    # ---------------- memory（分层） ---------------- #

    def set_memory(
        self,
        session_id: str,
        tier: str,
        key: str,
        content: Any,
        source: str = "",
    ) -> None:
        """写入会话记忆；同 tier+key 覆盖，不重复存储。"""
        import uuid

        allowed_tiers = {"task_state", "preference", "evidence_fact"}
        if tier not in allowed_tiers:
            raise ValueError(f"未知记忆层：{tier}")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO research_memory(memory_id,session_id,tier,memory_key,content,source,created_at)"
                " VALUES(?,?,?,?,?,?,?)"
                " ON CONFLICT(session_id,tier,memory_key) DO UPDATE SET"
                " content=excluded.content, source=excluded.source, created_at=excluded.created_at",
                (
                    f"RM-{uuid.uuid4().hex[:12]}", session_id, tier, str(key)[:200],
                    _dumps(content), str(source)[:200], _now(),
                ),
            )

    def list_memory(self, session_id: str, tier: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM research_memory WHERE session_id=?"
        params: list[Any] = [session_id]
        if tier:
            sql += " AND tier=?"
            params.append(tier)
        sql += " ORDER BY created_at, memory_id"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["content"] = _loads(data.get("content"), {})
            result.append(data)
        return result

    # ---------------- relations ---------------- #

    def add_relations(self, session_id: str, items: list[dict[str, Any]]) -> int:
        """写入论文关系边；按 (from,to,relation) 去重，返回新增条数。"""
        import uuid

        if not items:
            return 0
        now = _now()
        added = 0
        with self._connect() as conn:
            for item in items:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO research_relations("
                    "relation_id,session_id,from_paper,to_paper,relation,source,evidence_id,obtained_at)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (
                        f"RL-{uuid.uuid4().hex[:12]}", session_id,
                        str(item.get("from_paper") or ""), str(item.get("to_paper") or ""),
                        str(item.get("relation") or "related_topic"),
                        str(item.get("source") or ""), str(item.get("evidence_id") or ""), now,
                    ),
                )
                added += cursor.rowcount
        return added

    def list_relations(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM research_relations WHERE session_id=? ORDER BY obtained_at, relation_id",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------------- checkpoints ---------------- #

    def add_checkpoint(
        self, session_id: str, step_id: str, ordinal: int, state: dict[str, Any], *, safe: bool
    ) -> dict[str, Any]:
        import uuid

        checkpoint_id = f"CK-{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO research_checkpoints(checkpoint_id,session_id,step_id,ordinal,state,safe,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    checkpoint_id, session_id, step_id, ordinal,
                    _dumps(state), 1 if safe else 0, _now(),
                ),
            )
        return self.get_checkpoint(checkpoint_id) or {}

    def get_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM research_checkpoints WHERE checkpoint_id=?", (checkpoint_id,)
            ).fetchone()
        return self._checkpoint_dict(row)

    def latest_checkpoint(self, session_id: str, *, safe_only: bool = False) -> dict[str, Any] | None:
        sql = "SELECT * FROM research_checkpoints WHERE session_id=?"
        params: list[Any] = [session_id]
        if safe_only:
            sql += " AND safe=1"
        sql += " ORDER BY created_at DESC, checkpoint_id DESC LIMIT 1"
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return self._checkpoint_dict(row)

    @staticmethod
    def _checkpoint_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["state"] = _loads(data.get("state"), {})
        data["safe"] = bool(data.get("safe"))
        return data


    # ---------------- narrative ---------------- #

    def save_narrative(
        self,
        session_id: str,
        content: dict[str, Any],
        *,
        source: str,
        model_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO research_narratives(session_id,content,source,model_info,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(session_id) DO UPDATE SET"
                " content=excluded.content, source=excluded.source,"
                " model_info=excluded.model_info, updated_at=excluded.updated_at",
                (
                    session_id, _dumps(content), source, _dumps(model_info or {}), now, now,
                ),
            )
        return self.get_narrative(session_id) or {}

    def get_narrative(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM research_narratives WHERE session_id=?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["content"] = _loads(data.get("content"), {})
        data["model_info"] = _loads(data.get("model_info"), {})
        return data

    # ---------------- semantic conflicts ---------------- #

    def replace_semantic_conflicts(
        self, session_id: str, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """整批替换该会话的语义冲突结果，避免旧结果残留。"""
        import uuid

        now = _now()
        with self._connect() as conn:
            conn.execute("DELETE FROM research_semantic_conflicts WHERE session_id=?", (session_id,))
            for item in items:
                conn.execute(
                    "INSERT INTO research_semantic_conflicts("
                    "conflict_id,session_id,evidence_a,evidence_b,relation,reason,source,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (
                        f"SC-{uuid.uuid4().hex[:12]}", session_id,
                        str(item.get("evidence_a") or ""), str(item.get("evidence_b") or ""),
                        str(item.get("relation") or "unknown"), str(item.get("reason") or "")[:500],
                        str(item.get("source") or "model"), now,
                    ),
                )
        return self.list_semantic_conflicts(session_id)

    def list_semantic_conflicts(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM research_semantic_conflicts WHERE session_id=? ORDER BY created_at, conflict_id",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]


__all__ = ["ResearchStore", "DEFAULT_RESEARCH_DB", "RESEARCH_SCHEMA_VERSION"]
