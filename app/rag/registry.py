from pathlib import Path
import sqlite3
import json

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "database" / "paper_registry.sqlite"


def get_connection():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    return conn


def initialize_registry():
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS papers (
                paper_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                authors TEXT DEFAULT '',
                year INTEGER,
                abstract TEXT DEFAULT '',
                source_path TEXT NOT NULL UNIQUE,
                file_hash TEXT NOT NULL UNIQUE,
                keywords TEXT DEFAULT '[]',
                tags TEXT DEFAULT '[]',
                category TEXT DEFAULT '',
                status TEXT DEFAULT 'indexed',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_papers_title
            ON papers(title)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_papers_year
            ON papers(year)
        """)


def add_paper(paper: dict):
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO papers (
                paper_id, title, authors, year,
                abstract, source_path, file_hash,
                keywords, tags, category, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            paper["paper_id"],
            paper["title"],
            paper.get("authors", ""),
            paper.get("year"),
            paper.get("abstract", ""),
            paper["source_path"],
            paper["file_hash"],
            json.dumps(paper.get("keywords", []), ensure_ascii=False),
            json.dumps(paper.get("tags", []), ensure_ascii=False),
            paper.get("category", ""),
            paper.get("status", "indexed"),
        ))


def get_paper(paper_id: str):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM papers WHERE paper_id = ?",
            (paper_id,)
        ).fetchone()

    return dict(row) if row else None


def get_paper_by_hash(file_hash: str):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM papers WHERE file_hash = ?",
            (file_hash,)
        ).fetchone()

    return dict(row) if row else None


def get_paper_by_path(source_path: str):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM papers WHERE source_path = ?",
            (source_path,)
        ).fetchone()

    return dict(row) if row else None


def list_papers(keyword: str = "", category: str = ""):
    sql = "SELECT * FROM papers WHERE 1=1"
    params = []

    if keyword:
        sql += " AND (title LIKE ? OR authors LIKE ?)"
        params.extend([f"%{keyword}%", f"%{keyword}%"])

    if category:
        sql += " AND category = ?"
        params.append(category)

    sql += " ORDER BY created_at DESC"

    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()

    return [dict(row) for row in rows]


def delete_paper_record(paper_id: str):
    with get_connection() as conn:
        conn.execute(
            "DELETE FROM papers WHERE paper_id = ?",
            (paper_id,)
        )


def update_paper_metadata(
    paper_id: str,
    category: str = None,
    tags: list = None,
    keywords: list = None,
):
    with get_connection() as conn:
        paper = conn.execute(
            "SELECT * FROM papers WHERE paper_id = ?",
            (paper_id,)
        ).fetchone()

        if not paper:
            return False

        conn.execute("""
            UPDATE papers
            SET category = ?,
                tags = ?,
                keywords = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE paper_id = ?
        """, (
            category if category is not None else paper["category"],
            json.dumps(
                tags if tags is not None else json.loads(paper["tags"]),
                ensure_ascii=False
            ),
            json.dumps(
                keywords if keywords is not None else json.loads(paper["keywords"]),
                ensure_ascii=False
            ),
            paper_id
        ))

    return True