import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
import hashlib
import uuid
from pathlib import Path

import fitz

from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.rag.registry import (
    initialize_registry,
    add_paper,
    get_paper,
    get_paper_by_hash,
    get_paper_by_path,
    list_papers,
    delete_paper_record,
    update_paper_metadata,
)

ROOT = Path(__file__).resolve().parents[2]

CHROMA_DIR = ROOT / "data" / "chroma"
PAPERS_DIR = ROOT / "data" / "papers"

COLLECTION_NAME = "paperflow_papers"

from app.rag.vector_store import embeddings, get_vector_store


class _LazyStore:
    """延迟代理：导入本模块不构造 Chroma（旧实现会在 import 时打开向量库）。

    调用点保持 ``vector_store.add_texts(...)`` 不变，避免大面积改动；
    真正连接发生在首次使用，且复用 ``app.rag.vector_store`` 的单一配置。
    """

    def __getattr__(self, name):  # noqa: ANN001
        return getattr(get_vector_store(), name)


vector_store = _LazyStore()


splitter = RecursiveCharacterTextSplitter(
    chunk_size=800,
    chunk_overlap=150,
    separators=[
        "\n\n",
        "\n",
        "。",
        "！",
        "？",
        ". ",
        " ",
        "",
    ],
)


def calculate_file_hash(file_path: Path) -> str:
    sha256 = hashlib.sha256()

    with open(file_path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            sha256.update(block)

    return sha256.hexdigest()


def generate_paper_id(file_hash: str) -> str:
    # 用文件 Hash 生成稳定的 ID
    return f"paper_{file_hash[:16]}"


def extract_pdf(file_path: Path):
    """提取 PDF 文本和基础元数据。"""

    doc = fitz.open(file_path)

    pages = []
    for page_num, page in enumerate(doc, start=1):
        text = page.get_text("text")

        if text.strip():
            pages.append({
                "page": page_num,
                "text": text,
            })

    metadata = doc.metadata or {}

    title = metadata.get("title") or file_path.stem
    authors = metadata.get("author") or ""

    return pages, title, authors, len(doc)


def build_documents(
    pages,
    paper_id,
    title,
    file_path,
    file_hash,
    year=None,
):
    """按页切块，保留来源信息。"""

    documents = []
    ids = []

    for page in pages:
        chunks = splitter.split_text(page["text"])

        for chunk_index, chunk in enumerate(chunks):
            chunk_id = (
                f"{paper_id}_{file_hash[:8]}"
                f"_p{page['page']}_c{chunk_index}"
            )

            metadata = {
                "paper_id": paper_id,
                "title": title,
                "source": str(file_path),
                "page": page["page"],
                "chunk_index": chunk_index,
                "file_hash": file_hash,
            }

            if year is not None:
                metadata["year"] = year

            documents.append({
                "page_content": chunk,
                "metadata": metadata,
            })

            ids.append(chunk_id)

    return documents, ids


def add_pdf(
    pdf_path: str,
    category: str = "",
    tags: list[str] = None,
):
    """导入 PDF 并建立向量索引。"""

    initialize_registry()

    file_path = Path(pdf_path).resolve()

    if not file_path.exists():
        return {
            "success": False,
            "message": f"文件不存在: {file_path}",
        }

    if file_path.suffix.lower() != ".pdf":
        return {
            "success": False,
            "message": "只支持 PDF 文件。",
        }

    file_hash = calculate_file_hash(file_path)

    # Hash 去重：文件内容相同，不重复导入
    existing = get_paper_by_hash(file_hash)

    if existing:
        return {
            "success": True,
            "duplicate": True,
            "paper_id": existing["paper_id"],
            "title": existing["title"],
            "message": "该文件已经存在于知识库。",
        }

    paper_id = generate_paper_id(file_hash)

    pages, title, authors, total_pages = extract_pdf(file_path)

    if not pages:
        return {
            "success": False,
            "message": "PDF 未提取到文本，可能是扫描版 PDF。",
        }

    documents, ids = build_documents(
        pages=pages,
        paper_id=paper_id,
        title=title,
        file_path=file_path,
        file_hash=file_hash,
    )

    # 建立向量索引
    vector_store.add_texts(
        texts=[doc["page_content"] for doc in documents],
        metadatas=[doc["metadata"] for doc in documents],
        ids=ids,
    )

    # 注册论文元数据
    try:
        add_paper({
            "paper_id": paper_id,
            "title": title,
            "authors": authors,
            "year": None,
            "abstract": "",
            "source_path": str(file_path),
            "file_hash": file_hash,
            "keywords": [],
            "tags": tags or [],
            "category": category,
            "status": "indexed",
        })

    except Exception as e:
        # Registry 注册失败，清理已创建的向量
        vector_store.delete(ids=ids)

        return {
            "success": False,
            "message": f"论文注册失败，已尝试回滚向量：{e}",
        }

    return {
        "success": True,
        "duplicate": False,
        "paper_id": paper_id,
        "title": title,
        "total_pages": total_pages,
        "chunk_count": len(documents),
        "message": "论文导入成功。",
    }


def remove_paper(paper_id: str):
    """删除论文及其所有向量。"""

    paper = get_paper(paper_id)

    if not paper:
        return {
            "success": False,
            "message": "未找到该论文。",
        }

    # 删除该论文对应的所有 Chroma 数据
    vector_store.delete(
        where={"paper_id": paper_id}
    )

    # 删除 Registry 记录
    delete_paper_record(paper_id)

    return {
        "success": True,
        "paper_id": paper_id,
        "title": paper["title"],
        "message": "论文及其向量数据已删除。",
    }


def update_pdf(
    paper_id: str,
    new_pdf_path: str = None,
):
    """重新索引论文，支持原文件或新文件。"""

    paper = get_paper(paper_id)

    if not paper:
        return {
            "success": False,
            "message": "论文不存在。",
        }

    file_path = Path(
        new_pdf_path or paper["source_path"]
    ).resolve()

    if not file_path.exists():
        return {
            "success": False,
            "message": "PDF 文件不存在。",
        }

    new_hash = calculate_file_hash(file_path)

    if new_hash == paper["file_hash"]:
        return {
            "success": True,
            "message": "文件内容没有变化，无需重新索引。",
        }

    pages, title, authors, total_pages = extract_pdf(file_path)

    if not pages:
        return {
            "success": False,
            "message": "新 PDF 未提取到文本，旧索引保持不变。",
        }

    documents, ids = build_documents(
        pages=pages,
        paper_id=paper_id,
        title=title,
        file_path=file_path,
        file_hash=new_hash,
    )

    # 新向量先写入，成功后再删除旧向量
    try:
        vector_store.add_texts(
            texts=[doc["page_content"] for doc in documents],
            metadatas=[doc["metadata"] for doc in documents],
            ids=ids,
        )

    except Exception as e:
        return {
            "success": False,
            "message": f"新索引创建失败，旧索引保留：{e}",
        }

    # 新索引成功后清理旧版本
    vector_store.delete(
        where={
            "$and": [
                {"paper_id": paper_id},
                {"file_hash": {"$ne": new_hash}},
            ]
        }
    )

    # 更新 Registry
    with __import__("sqlite3").connect(
        str(ROOT / "data" / "database" / "paper_registry.sqlite")
    ) as conn:
        conn.execute("""
            UPDATE papers
            SET title = ?,
                authors = ?,
                source_path = ?,
                file_hash = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE paper_id = ?
        """, (
            title,
            authors,
            str(file_path),
            new_hash,
            paper_id,
        ))

    return {
        "success": True,
        "paper_id": paper_id,
        "title": title,
        "total_pages": total_pages,
        "chunk_count": len(documents),
        "message": "论文更新成功。",
    }