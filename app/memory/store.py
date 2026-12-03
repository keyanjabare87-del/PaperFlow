import json
import sqlite3
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]

DB_PATH = (
    PROJECT_ROOT
    / "data"
    / "database"
    / "agent_memory.sqlite"
)


def get_connection():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    return conn


def init_memory_db():
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS long_term_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                memory TEXT NOT NULL,
                keywords TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                embedding TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 兼容上一阶段已经创建的数据库
        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(long_term_memory)"
            )
        }

        if "embedding" not in columns:
            conn.execute("""
                ALTER TABLE long_term_memory
                ADD COLUMN embedding TEXT
            """)


def add_memory(
    category: str,
    memory: str,
    keywords: str = "",
    source: str = "",
    embedding: list[float] | None = None,
):
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO long_term_memory
            (category, memory, keywords, source, embedding)
            VALUES (?, ?, ?, ?, ?)
        """, (
            category,
            memory,
            keywords,
            source,
            json.dumps(embedding) if embedding else None,
        ))


def update_memory(
    memory_id: int,
    category: str,
    memory: str,
    keywords: str,
    embedding: list[float],
):
    with get_connection() as conn:
        conn.execute("""
            UPDATE long_term_memory
            SET category = ?,
                memory = ?,
                keywords = ?,
                embedding = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (
            category,
            memory,
            keywords,
            json.dumps(embedding),
            memory_id,
        ))


def get_all_memories():
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT *
            FROM long_term_memory
            ORDER BY updated_at DESC
        """).fetchall()

    return [dict(row) for row in rows]


def delete_memory(memory_id: int):
    with get_connection() as conn:
        conn.execute(
            "DELETE FROM long_term_memory WHERE id = ?",
            (memory_id,),
        )