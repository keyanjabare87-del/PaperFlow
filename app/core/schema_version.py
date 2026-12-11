"""业务库 schema 版本记录（GAP-31）。

适用范围（重要）
----------------
版本号只在**存在真实迁移**（``ALTER TABLE`` / 数据回填 / 索引重建）时才有意义。
本项目多数 store 全部是 ``CREATE TABLE IF NOT EXISTS`` 幂等 DDL——它们的结构
完全由代码决定，给它们记版本号只会制造"已升级"的假象。因此本模块只被
``TaskStore`` 这类**确实需要增量迁移**的库使用。

设计
----
- ``schema_meta(component, version, updated_at)`` 记录每个组件已应用到哪一版；
- 迁移函数按版本号升序执行，**每个迁移与版本号写入在同一事务**：
  迁移抛异常则版本不前进，下次启动会重试（幂等迁移可以安全重试）；
- 迁移本身必须幂等（先检查列是否存在再 ALTER），因为老库可能已经手工加过列。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from datetime import datetime, timezone

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    component  TEXT PRIMARY KEY,
    version    INTEGER NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def current_version(conn: sqlite3.Connection, component: str) -> int:
    """读取组件已应用的 schema 版本；未记录返回 0。"""
    conn.execute(_SCHEMA)
    row = conn.execute(
        "SELECT version FROM schema_meta WHERE component = ?", (component,)
    ).fetchone()
    return int(row[0]) if row else 0


def _write_version(conn: sqlite3.Connection, component: str, version: int) -> None:
    conn.execute(
        """
        INSERT INTO schema_meta (component, version, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(component) DO UPDATE SET
            version = excluded.version,
            updated_at = excluded.updated_at
        """,
        (component, version, _now()),
    )


def apply_migrations(
    conn: sqlite3.Connection,
    component: str,
    migrations: Mapping[int, Callable[[sqlite3.Connection], None]],
) -> int:
    """按版本号顺序执行未应用的迁移，返回最终版本。

    Args:
        conn: 已打开的连接（调用方负责提交/回滚）。
        component: 组件名（如 ``"api_tasks"``）。
        migrations: ``{版本号: 迁移函数}``；版本号必须为正整数。

    Raises:
        ValueError: 版本号不是正整数。
        Exception: 迁移函数抛出的任何异常（版本号不会前进）。
    """
    for version in migrations:
        if not isinstance(version, int) or version <= 0:
            raise ValueError(f"迁移版本号必须是正整数：{version!r}")

    version = current_version(conn, component)
    for target in sorted(migrations):
        if target <= version:
            continue
        migrations[target](conn)
        _write_version(conn, component, target)
        version = target
    return version


__all__ = ["apply_migrations", "current_version"]
