"""模型配置持久化（独立 SQLite，**不改动任何业务库**）。

设计约束
--------
1. 独立文件 ``data/api/model_configs.sqlite``，与 ``paper_registry_v2.sqlite``
   / ``api_tasks.sqlite`` 完全隔离，失败不影响论文数据。
2. 初始化幂等：``CREATE TABLE IF NOT EXISTS`` + ``PRAGMA user_version``，
   可重复执行；不删除、不覆盖已有配置。
3. 密文与元数据同表但**永不返回给调用方**：:meth:`ModelConfigStore.get_secret`
   是唯一出口，且只由 Provider 工厂在内存中使用。
4. 默认模型唯一：部分唯一索引 ``WHERE is_default=1``（按 kind 区分 chat/embedding），
   从数据库层防止"两个默认模型"。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.discovery.config import PROJECT_ROOT
from app.models import crypto

DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "api" / "model_configs.sqlite"

SCHEMA_VERSION = 1

KIND_CHAT = "chat"
KIND_EMBEDDING = "embedding"
KINDS = (KIND_CHAT, KIND_EMBEDDING)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class ModelConfig:
    """一个模型配置的**公开**视图（不含密钥）。"""

    id: str
    provider: str
    kind: str
    model_name: str
    display_name: str = ""
    base_url: str = ""
    api_version: str = ""
    timeout_s: float = 120.0
    temperature: float = 0.2
    max_tokens: int = 0
    enabled: bool = True
    is_default: bool = False
    key_hint: str = ""
    capabilities: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    last_status: str = "unknown"
    last_checked: str = ""
    created_at: str = ""
    updated_at: str = ""

    @property
    def has_key(self) -> bool:
        return bool(self.key_hint)

    def public_dict(self) -> dict[str, Any]:
        """API 返回结构：**只有掩码提示，没有密文/明文**。"""
        return {
            "id": self.id,
            "provider": self.provider,
            "kind": self.kind,
            "model_name": self.model_name,
            "display_name": self.display_name or self.model_name,
            "base_url": self.base_url,
            "api_version": self.api_version,
            "timeout_s": self.timeout_s,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "enabled": self.enabled,
            "is_default": self.is_default,
            "has_key": self.has_key,
            "key_hint": self.key_hint,
            "capabilities": self.capabilities,
            "last_status": self.last_status,
            "last_checked": self.last_checked,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class ModelConfigStore:
    """线程安全的配置存储（每次操作独立连接，低并发场景足够）。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            env_path = (os.environ.get("PAPERFLOW_MODEL_DB") or "").strip()
            db_path = Path(env_path) if env_path else DEFAULT_DB_PATH
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.initialize()

    # ---------------------------- 基础设施 ---------------------------- #

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _session(self):
        """连接上下文：提交/回滚后**关闭连接**（Windows 上否则会锁库文件）。"""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        """建表（幂等）并写入本地默认配置。"""
        with self._lock, self._session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS model_configs (
                    id              TEXT PRIMARY KEY,
                    provider        TEXT NOT NULL,
                    kind            TEXT NOT NULL DEFAULT 'chat',
                    display_name    TEXT NOT NULL DEFAULT '',
                    model_name      TEXT NOT NULL,
                    base_url        TEXT NOT NULL DEFAULT '',
                    api_version     TEXT NOT NULL DEFAULT '',
                    secret_blob     TEXT,
                    key_hint        TEXT NOT NULL DEFAULT '',
                    timeout_s       REAL NOT NULL DEFAULT 120,
                    temperature     REAL NOT NULL DEFAULT 0.2,
                    max_tokens      INTEGER NOT NULL DEFAULT 0,
                    capabilities_json TEXT NOT NULL DEFAULT '{}',
                    extra_json      TEXT NOT NULL DEFAULT '{}',
                    enabled         INTEGER NOT NULL DEFAULT 1,
                    is_default      INTEGER NOT NULL DEFAULT 0,
                    last_status     TEXT NOT NULL DEFAULT 'unknown',
                    last_checked    TEXT NOT NULL DEFAULT '',
                    created_at      TEXT NOT NULL,
                    updated_at      TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_bindings (
                    task_type   TEXT PRIMARY KEY,
                    config_id   TEXT,
                    updated_at  TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schema_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_model_default_chat
                    ON model_configs(kind) WHERE is_default = 1;

                CREATE INDEX IF NOT EXISTS idx_model_kind_enabled
                    ON model_configs(kind, enabled);
                """
            )
            # 版本号**未变时不写**。
            # 实测（schema 已就绪的库）：`INSERT OR REPLACE` 同值 与 `PRAGMA user_version=N`
            # 即使值完全相同也会真实写文件（文件变更计数器递增），而 `CREATE ... IF NOT EXISTS`
            # 与 `PRAGMA journal_mode=WAL` 不会。本方法在每次构造 ModelConfigStore 时都会执行
            # （AnalysisService -> PaperAnalyzer -> 模型路由），因此"只读操作也写库"。
            row = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
            if row is None or str(row[0]) != str(SCHEMA_VERSION):
                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            if int(conn.execute("PRAGMA user_version").fetchone()[0]) != SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self._seed_defaults(conn)

    def _seed_defaults(self, conn: sqlite3.Connection) -> None:
        """首次运行写入本地默认模型；**不覆盖用户已有配置**。"""
        now = _now()
        chat_count = conn.execute(
            "SELECT COUNT(*) FROM model_configs WHERE kind='chat'"
        ).fetchone()[0]
        if chat_count == 0:
            from app.llm.providers import PROVIDER_SPECS

            spec = PROVIDER_SPECS["ollama"]
            conn.execute(
                """
                INSERT INTO model_configs
                (id, provider, kind, display_name, model_name, base_url, api_version,
                 secret_blob, key_hint, timeout_s, temperature, max_tokens,
                 capabilities_json, extra_json, enabled, is_default,
                 last_status, last_checked, created_at, updated_at)
                VALUES (?, ?, 'chat', ?, ?, ?, '', NULL, '', ?, ?, 0, ?, '{}', 1, 0,
                        'unknown', '', ?, ?)
                """,
                (
                    "cfg-local-qwen3",
                    "ollama",
                    "Qwen3 4B（本地默认）",
                    "qwen3:4b",
                    spec.default_base_url,
                    300.0,
                    0.2,
                    json.dumps({"structured_output": "json_object"}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            # 使用显式 UPDATE 触发部分唯一索引校验
            conn.execute(
                "UPDATE model_configs SET is_default=1 WHERE id='cfg-local-qwen3'"
            )

        embedding_count = conn.execute(
            "SELECT COUNT(*) FROM model_configs WHERE kind='embedding'"
        ).fetchone()[0]
        if embedding_count == 0:
            spec = PROVIDER_SPECS["ollama"]
            conn.execute(
                """
                INSERT INTO model_configs
                (id, provider, kind, display_name, model_name, base_url, api_version,
                 secret_blob, key_hint, timeout_s, temperature, max_tokens,
                 capabilities_json, extra_json, enabled, is_default,
                 last_status, last_checked, created_at, updated_at)
                VALUES (?, ?, 'embedding', ?, ?, ?, '', NULL, '', ?, 0, 0, '{}', '{}', 1, 0,
                        'unknown', '', ?, ?)
                """,
                (
                    "cfg-embed-nomic",
                    "ollama",
                    "nomic-embed-text（本地默认）",
                    "nomic-embed-text",
                    spec.default_base_url,
                    120.0,
                    now,
                    now,
                ),
            )
            conn.execute(
                "UPDATE model_configs SET is_default=1 WHERE id='cfg-embed-nomic'"
            )

    # ---------------------------- 查询 ---------------------------- #

    @staticmethod
    def _row_to_config(row: sqlite3.Row) -> ModelConfig:
        try:
            capabilities = json.loads(row["capabilities_json"] or "{}")
        except ValueError:
            capabilities = {}
        try:
            extra = json.loads(row["extra_json"] or "{}")
        except ValueError:
            extra = {}
        return ModelConfig(
            id=row["id"],
            provider=row["provider"],
            kind=row["kind"],
            model_name=row["model_name"],
            display_name=row["display_name"],
            base_url=row["base_url"],
            api_version=row["api_version"],
            timeout_s=float(row["timeout_s"]),
            temperature=float(row["temperature"]),
            max_tokens=int(row["max_tokens"]),
            enabled=bool(row["enabled"]),
            is_default=bool(row["is_default"]),
            key_hint=row["key_hint"],
            capabilities=capabilities,
            extra=extra,
            last_status=row["last_status"],
            last_checked=row["last_checked"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def list(self, *, kind: str | None = None, enabled_only: bool = False) -> list[ModelConfig]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._session() as conn:
            rows = conn.execute(
                f"SELECT * FROM model_configs {where} ORDER BY kind, is_default DESC, created_at",
                params,
            ).fetchall()
        return [self._row_to_config(row) for row in rows]

    def get(self, config_id: str) -> ModelConfig | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM model_configs WHERE id = ?", (config_id,)
            ).fetchone()
        return self._row_to_config(row) if row else None

    def get_default(self, kind: str = KIND_CHAT) -> ModelConfig | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM model_configs WHERE kind = ? AND is_default = 1", (kind,)
            ).fetchone()
        return self._row_to_config(row) if row else None

    def get_secret(self, config_id: str) -> str:
        """**唯一**的密钥出口：供 Provider 工厂在内存中使用。"""
        with self._session() as conn:
            row = conn.execute(
                "SELECT secret_blob FROM model_configs WHERE id = ?", (config_id,)
            ).fetchone()
        if not row or not row["secret_blob"]:
            return ""
        return crypto.decrypt(row["secret_blob"])

    # ---------------------------- 写入 ---------------------------- #

    @staticmethod
    def new_id() -> str:
        return f"cfg-{uuid.uuid4().hex[:10]}"

    def create(
        self,
        *,
        provider: str,
        model_name: str,
        kind: str = KIND_CHAT,
        display_name: str = "",
        base_url: str = "",
        api_version: str = "",
        api_key: str = "",
        timeout_s: float = 120.0,
        temperature: float = 0.2,
        max_tokens: int = 0,
        capabilities: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
        enabled: bool = True,
        make_default: bool = False,
    ) -> ModelConfig:
        config_id = self.new_id()
        now = _now()
        secret_blob = crypto.encrypt(api_key) if api_key else None
        hint = crypto.mask(api_key)

        with self._lock, self._session() as conn:
            if make_default:
                conn.execute(
                    "UPDATE model_configs SET is_default=0 WHERE kind = ?", (kind,)
                )
            conn.execute(
                """
                INSERT INTO model_configs
                (id, provider, kind, display_name, model_name, base_url, api_version,
                 secret_blob, key_hint, timeout_s, temperature, max_tokens,
                 capabilities_json, extra_json, enabled, is_default,
                 last_status, last_checked, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unknown', '', ?, ?)
                """,
                (
                    config_id,
                    provider,
                    kind,
                    display_name or model_name,
                    model_name,
                    base_url,
                    api_version,
                    secret_blob,
                    hint,
                    float(timeout_s),
                    float(temperature),
                    int(max_tokens),
                    json.dumps(capabilities or {}, ensure_ascii=False),
                    json.dumps(extra or {}, ensure_ascii=False),
                    1 if enabled else 0,
                    1 if make_default else 0,
                    now,
                    now,
                ),
            )
        config = self.get(config_id)
        assert config is not None
        return config

    def update(self, config_id: str, fields: dict[str, Any]) -> ModelConfig | None:
        """只更新传入的字段；``api_key`` 特殊处理（None=保留，""=清除）。"""
        allowed = {
            "provider",
            "kind",
            "display_name",
            "model_name",
            "base_url",
            "api_version",
            "timeout_s",
            "temperature",
            "max_tokens",
            "capabilities_json",
            "extra_json",
            "enabled",
        }
        sets: list[str] = []
        params: list[Any] = []

        for key in allowed:
            if key not in fields:
                continue
            value = fields[key]
            if key in ("capabilities_json", "extra_json") and isinstance(value, dict):
                value = json.dumps(value, ensure_ascii=False)
            if key == "enabled":
                value = 1 if value else 0
            sets.append(f"{key} = ?")
            params.append(value)

        if "api_key" in fields:
            api_key = fields["api_key"]
            if api_key is None:
                pass  # 保留旧凭证
            elif api_key == "":
                sets.extend(["secret_blob = NULL", "key_hint = ''"])
            else:
                sets.extend(["secret_blob = ?", "key_hint = ?"])
                params.extend([crypto.encrypt(api_key), crypto.mask(api_key)])

        if not sets:
            return self.get(config_id)

        sets.append("updated_at = ?")
        params.append(_now())
        params.append(config_id)

        with self._lock, self._session() as conn:
            cursor = conn.execute(
                f"UPDATE model_configs SET {', '.join(sets)} WHERE id = ?", params
            )
            if cursor.rowcount == 0:
                return None
        return self.get(config_id)

    def delete(self, config_id: str) -> bool:
        with self._lock, self._session() as conn:
            conn.execute("UPDATE task_bindings SET config_id=NULL WHERE config_id=?", (config_id,))
            cursor = conn.execute("DELETE FROM model_configs WHERE id = ?", (config_id,))
            return cursor.rowcount > 0

    def set_enabled(self, config_id: str, enabled: bool) -> ModelConfig | None:
        return self.update(config_id, {"enabled": enabled})

    def set_default(self, config_id: str) -> ModelConfig | None:
        """设为默认（同 kind 内互斥，事务保证）。"""
        config = self.get(config_id)
        if config is None:
            return None
        if not config.enabled:
            from app.llm.base import LLMError

            raise LLMError("不能把已禁用的模型设为默认", code="CONFIG_ERROR")
        with self._lock, self._session() as conn:
            conn.execute(
                "UPDATE model_configs SET is_default=0 WHERE kind = ?", (config.kind,)
            )
            conn.execute(
                "UPDATE model_configs SET is_default=1, updated_at=? WHERE id=?",
                (_now(), config_id),
            )
        return self.get(config_id)

    def touch_status(self, config_id: str, status: str) -> None:
        with self._lock, self._session() as conn:
            conn.execute(
                "UPDATE model_configs SET last_status=?, last_checked=? WHERE id=?",
                (status, _now(), config_id),
            )

    # ---------------------------- 任务绑定 ---------------------------- #

    def bindings(self) -> dict[str, str | None]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT task_type, config_id FROM task_bindings ORDER BY task_type"
            ).fetchall()
        return {row["task_type"]: row["config_id"] for row in rows}

    def bind(self, task_type: str, config_id: str | None) -> None:
        now = _now()
        with self._lock, self._session() as conn:
            if config_id is None:
                conn.execute("DELETE FROM task_bindings WHERE task_type=?", (task_type,))
            else:
                conn.execute(
                    """
                    INSERT INTO task_bindings(task_type, config_id, updated_at)
                    VALUES(?, ?, ?)
                    ON CONFLICT(task_type) DO UPDATE SET
                        config_id=excluded.config_id, updated_at=excluded.updated_at
                    """,
                    (task_type, config_id, now),
                )

    # ---------------------------- 诊断 ---------------------------- #

    def stats(self) -> dict[str, Any]:
        with self._session() as conn:
            total = conn.execute("SELECT COUNT(*) FROM model_configs").fetchone()[0]
            enabled = conn.execute(
                "SELECT COUNT(*) FROM model_configs WHERE enabled=1"
            ).fetchone()[0]
        return {
            "db_path": str(self.db_path),
            "schema_version": SCHEMA_VERSION,
            "crypto_backend": crypto.backend_name(),
            "total": total,
            "enabled": enabled,
        }


__all__ = [
    "DEFAULT_DB_PATH",
    "KIND_CHAT",
    "KIND_EMBEDDING",
    "KINDS",
    "ModelConfig",
    "ModelConfigStore",
    "SCHEMA_VERSION",
]
