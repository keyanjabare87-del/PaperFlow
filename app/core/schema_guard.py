"""进程级 schema 初始化去重。

背景
----
``build_services`` 每个 pipeline 任务都会构造 4 个 store（registry / download
manager / analysis store / classification store），每个都在 ``__init__`` 里执行一组
``CREATE TABLE IF NOT EXISTS``。两个并发任务因此会竞争写锁（而非 POT-02）。

实测结论（用生产库副本逐项验证）：``CREATE TABLE/INDEX IF NOT EXISTS`` 在表已存在时
**不会修改文件**，``PRAGMA journal_mode=WAL``（已是 WAL）也不会。所以这里的收益是
**省掉无谓的写锁获取**，不是防止数据写入。

用法
----
只用于**幂等 DDL**。真正需要迁移（新增列、改结构）的路径不要用它——
那些必须每次都执行。

    def initialize(self) -> None:
        if already_initialized(self.db_path, "paper_analysis"):
            return
        with self._connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS paper_analysis (...)")
        mark_initialized(self.db_path, "paper_analysis")
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_LOCK = threading.Lock()
_DONE: set[tuple[str, str]] = set()
#: 每个库一把初始化锁：首次建库时 4 个 store 的 DDL 会并发执行，
#: 而 ``PRAGMA journal_mode=WAL`` 需要短暂的排他锁，并发下会直接返回
#: "attempt to write a readonly database"（SQLITE_BUSY 的变体）。
_INIT_LOCKS: dict[str, threading.Lock] = {}


def _key(db_path: str | Path, table: str) -> tuple[str, str]:
    return (str(Path(db_path).resolve()), table)


def init_lock(db_path: str | Path) -> threading.Lock:
    """返回该库的进程级初始化锁（同一路径共享一把）。

    用 ``RLock`` 而不是 ``Lock``：初始化链路若将来出现同线程嵌套调用
    （例如某个 store 的 initialize 顺带初始化另一个 store），``Lock`` 会自锁死。
    """
    path_key = str(Path(db_path).resolve())
    with _LOCK:
        lock = _INIT_LOCKS.get(path_key)
        if lock is None:
            lock = threading.RLock()
            _INIT_LOCKS[path_key] = lock
        return lock


@contextmanager
def serialized_init(db_path: str | Path) -> Iterator[None]:
    """串行化同一库的首次初始化（进程内）。

    只保护**建表/切日志模式**这段临界区，不覆盖正常读写；不同库之间互不影响。
    """
    with init_lock(db_path):
        yield


def already_initialized(db_path: str | Path, tables: str | tuple[str, ...]) -> bool:
    """该库的这些表是否**全部**就绪（只读检查，不产生写事务）。

    必须检查全部表：只查第一张表的话，``initialize`` 中途崩溃留下的"部分建表"
    状态会被误判为已就绪，导致后续缺表。
    """
    names = (tables,) if isinstance(tables, str) else tuple(tables)
    key = _key(db_path, "|".join(names))
    with _LOCK:
        if key in _DONE:
            return True

    try:
        connection = sqlite3.connect(str(db_path))
        try:
            existing = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            connection.close()
    except sqlite3.DatabaseError:
        return False

    if not set(names) <= existing:
        return False
    with _LOCK:
        _DONE.add(key)
    return True


def mark_initialized(db_path: str | Path, tables: str | tuple[str, ...]) -> None:
    """记录该库的这些表已由本进程初始化过。"""
    names = (tables,) if isinstance(tables, str) else tuple(tables)
    with _LOCK:
        _DONE.add(_key(db_path, "|".join(names)))


def reset() -> None:
    """测试用：清空进程级记录。"""
    with _LOCK:
        _DONE.clear()


__all__ = ["already_initialized", "mark_initialized", "reset"]
