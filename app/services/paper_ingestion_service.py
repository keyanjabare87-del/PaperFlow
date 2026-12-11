
from __future__ import annotations

import re
import hashlib
from pathlib import Path

import fitz

from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_chroma import Chroma

from data.database.paper_registry import PaperRegistry


from app.core.paths import CHROMA_DIR, PROJECT_ROOT
COLLECTION_NAME = "paperflow_papers"

#: 出版年份的显式线索。按可信度从高到低尝试，**不做"正文里第一个年份"这种猜测**：
#: 实测 Attention 的正文第一处年份是数据集名 "WMT 2014"，会把 2017 年的论文记成 2014。
_YEAR_ARXIV = re.compile(r"arXiv:\s*(\d{2})(\d{2})\.\d{4,5}", re.IGNORECASE)
#: 2007 年前的旧式编号：arXiv:hep-th/9711200（YY=97 → 1997）
_YEAR_ARXIV_OLD = re.compile(
    r"arXiv:\s*[a-z-]+(?:\.[A-Z]{2})?/(\d{2})(\d{2})\d{3}", re.IGNORECASE
)
_YEAR_VENUE = (
    re.compile(
        r"\b(?:NeurIPS|NIPS|ICML|ICLR|CVPR|ICCV|ECCV|ACL|EMNLP|NAACL|AAAI|IJCAI|"
        r"SIGIR|KDD|ICASSP|Interspeech|ACM\s*MM|TPAMI)\s*'?((?:19|20)\d{2})\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b((?:19|20)\d{2})\s+(?:IEEE\s*/?\s*(?:CVF\s+)?)?"
        r"(?:Conference|Proceedings|Workshop|Symposium)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(?:©|\(c\)|copyright)\s*((?:19|20)\d{2})\b", re.IGNORECASE),
)


def infer_publication_year(pdf_metadata: dict, first_page_text: str) -> int | None:
    """从 PDF 元信息与首页文本推断**出版年份**，无法确定时返回 None。

    规则（命中即返回）：

    1. ``creationDate`` 中的年份（PDF 生成时间，通常与投稿年一致）；
    2. 首页的 arXiv 编号（``arXiv:1706.03762`` → 2017）；
    3. 首页的"会议/期刊 + 年份"或"版权年份"（``NIPS 2017`` / ``© 2017``）。

    刻意不采用"正文中出现的第一个年份"：那是数据集的年份（WMT 2014），
    实测会把 Attention（2017）错记为 2014。宁可留空，也不写错误年份。
    """
    creation_date = str(pdf_metadata.get("creationDate") or "")
    match = re.search(r"(?:19|20)\d{2}", creation_date)
    if match:
        return int(match.group())

    head = first_page_text or ""

    arxiv = _YEAR_ARXIV.search(head) or _YEAR_ARXIV_OLD.search(head)
    if arxiv:
        yy = int(arxiv.group(1))
        return 1900 + yy if yy >= 91 else 2000 + yy

    for pattern in _YEAR_VENUE:
        match = pattern.search(head)
        if match:
            return int(match.group(1))

    return None


class PaperIngestionService:

    def __init__(self, db_path=None, chroma_dir=None):
        """允许注入数据库与向量库目录。

        默认行为与历史版本一致（生产库 + ``data/chroma``）；显式传参时用于
        隔离验证/评测副本，避免测试写入生产数据。
        """
        self.registry = PaperRegistry(db_path) if db_path else PaperRegistry()
        self.chroma_dir = Path(chroma_dir) if chroma_dir else CHROMA_DIR

        # Embedding 单一来源：复用 app.rag.vector_store 的配置（含缓存与
        # PAPERFLOW_EMBED_MODEL 覆盖），避免这里和检索侧用两个模型名。
        from app.rag.vector_store import embeddings as _shared_embeddings

        self.embeddings = _shared_embeddings

        # 向量库改为惰性构造：构造 Chroma 客户端会打开并初始化 chroma.sqlite3，
        # 即使调用方只用本类的切块能力（阶段 6 的 --reindex 就是如此），
        # 也会顺手改到向量库文件的 mtime，甚至在建库时创建空集合。
        self._vector_store = None

        self.splitter = RecursiveCharacterTextSplitter(
            chunk_size=800,
            chunk_overlap=150,
            separators=[
                "\n\n",
                "\n",
                "。", ".", "！", "？",
                "；", ";",
                " ",
                "",
            ],
        )

    @property
    def vector_store(self):
        """首次访问时才连接向量库。"""
        if self._vector_store is None:
            self._vector_store = Chroma(
                collection_name=COLLECTION_NAME,
                embedding_function=self.embeddings,
                persist_directory=str(self.chroma_dir),
            )
        return self._vector_store

    @staticmethod
    def _extract_metadata(pages: list[dict], pdf_path: Path) -> dict:
        """从 PDF 文本和 PDF metadata 中提取基础信息。"""

        full_text = "\n".join(
            page["text"] for page in pages
        )

        # PDF 内嵌元信息
        doc = fitz.open(pdf_path)
        pdf_metadata = doc.metadata or {}
        doc.close()

        title = (pdf_metadata.get("title") or "").strip()

        # 标题元信息缺失时，从第一页文本提取
        if not title or title.lower() == "untitled":
            first_page = pages[0]["text"] if pages else ""

            lines = [
                line.strip()
                for line in first_page.splitlines()
                if line.strip()
            ]

            candidates = []

            for line in lines[:15]:
                # 排除明显不是标题的内容
                if len(line) < 10 or len(line) > 300:
                    continue

                if re.search(
                    r"abstract|arxiv|doi:|copyright|"
                    r"university|email|https?://",
                    line,
                    re.IGNORECASE,
                ):
                    continue

                candidates.append(line)

            title = candidates[0] if candidates else pdf_path.stem

        # 摘要：匹配 Abstract 到 Introduction 之间
        abstract_match = re.search(
            r"\babstract\b\s*[:.]?\s*(.*?)"
            r"(?=\n\s*(?:1\s*\.?\s*)?"
            r"(?:introduction|1\s+introduction)\b)",
            full_text,
            flags=re.IGNORECASE | re.DOTALL,
        )

        abstract = (
            abstract_match.group(1).strip()
            if abstract_match
            else ""
        )

        # 年份：优先 PDF 元信息，其次首页的 arXiv/会议/版权线索。
        # 拿不准就留空（None），不猜。
        year = infer_publication_year(
            pdf_metadata,
            pages[0]["text"] if pages else "",
        )

        authors = pdf_metadata.get("author", "") or ""
        first_page = pages[0]["text"] if pages else ""
        if re.search(r"(?:19|20)\d{2}", str(pdf_metadata.get("creationDate") or "")):
            year_source = "pdf_creation_date"
        elif _YEAR_ARXIV.search(first_page) or _YEAR_ARXIV_OLD.search(first_page):
            year_source = "pdf_arxiv_id"
        elif any(pattern.search(first_page) for pattern in _YEAR_VENUE):
            year_source = "pdf_first_page"
        else:
            year_source = "unknown"

        return {
            "title": title[:500],
            "authors": authors,
            "year": year,
            "abstract": abstract[:10000],
            "metadata_sources": {
                "title": "pdf_metadata" if pdf_metadata.get("title") else "pdf_first_page",
                "authors": "pdf_metadata" if authors else "unknown",
                "year": year_source,
            },
        }

    @staticmethod
    def _read_pdf(pdf_path: Path) -> list[dict]:
        """逐页提取 PDF，保留页码。"""

        pages = []

        with fitz.open(pdf_path) as doc:
            for page_index, page in enumerate(doc):
                text = page.get_text("text")

                pages.append({
                    "page": page_index + 1,
                    "text": text,
                    "source": pdf_path.name,
                    "file_path": str(pdf_path.resolve()),
                    "total_pages": len(doc),
                })

        return pages

    def _build_chunks(
        self,
        pages: list[dict],
        paper_id: str,
    ) -> list[dict]:
        """切块并保留论文 ID、页码等元数据。"""

        chunks = []

        for page in pages:
            page_text = page["text"].strip()

            if not page_text:
                continue

            page_chunks = self.splitter.split_text(page_text)

            for chunk_index, text in enumerate(page_chunks):
                chunks.append({
                    "text": text,
                    "metadata": {
                        "paper_id": paper_id,
                        "source": page["source"],
                        "file_path": page["file_path"],
                        "page": page["page"],
                        "chunk_index": chunk_index,
                        "total_pages": page["total_pages"],
                    },
                })

        return chunks

    def _write_vectors(
        self,
        chunks: list[dict],
    ) -> int:
        """写入 Chroma，并使用稳定 ID 避免重复写入。

        委托 :meth:`ChromaVectorIndex.add_chunks` 而不是直接 ``add_texts``：
        后者**绕过了 ``guard_write``**——切换 embedding 模型后入库会把不同向量空间的块
        混进同一集合，检索结果错乱且**无任何报错**；而 ``reindex`` 路径走
        ``add_chunks`` 有守卫，导致两条入库路径行为不一致（BUG-13）。

        chunk ID 公式两处完全一致（``paper_id + page + chunk_index + text`` 的 sha256），
        因此委托不会改变既有 ID 语义，也不会产生重复向量；旧链路的另一套公式
        （``app.rag.vector_store.make_chunk_id``，用 ``source`` 作种子）只存在于
        已无外部引用的死代码里（BUG-14）。

        Returns:
            实际新增条数（已存在的重复 ID 不计）。embedding 模型/维度与集合记录
            不一致时抛 ``VectorIndexError``，由 ``ingest_pdf`` 捕获并清理半完成状态。
        """

        if not chunks:
            return 0

        from app.library.vector_index import ChromaVectorIndex

        # 注入同一个 Chroma 实例：保持集合与连接一致，只借用 add_chunks 的守卫与去重
        index = ChromaVectorIndex(store=self.vector_store)
        return index.add_chunks(chunks)

    def ingest_pdf(
        self,
        pdf_path: str | Path,
        category: str = "",
        keywords: str = "",
    ) -> dict:
        """完整导入一篇 PDF 论文。"""

        pdf_path = Path(pdf_path).resolve()

        if not pdf_path.exists():
            return {
                "success": False,
                "error": f"PDF 不存在: {pdf_path}",
            }

        if pdf_path.suffix.lower() != ".pdf":
            return {
                "success": False,
                "error": "只支持 PDF 文件",
            }

        # 1. 检查重复
        file_hash = self._calculate_hash(pdf_path)

        existing = self.registry.find_by_hash(file_hash)

        if existing:
            return {
                "success": False,
                "reason": "duplicate",
                "paper_id": existing["paper_id"],
                "title": existing["title"],
                "message": "该 PDF 已经导入过。",
            }

        try:
            # 2. PDF 解析
            pages = self._read_pdf(pdf_path)

            if not pages:
                raise ValueError("PDF 没有可读取的页面")

            if not any(page["text"].strip() for page in pages):
                raise ValueError(
                    "PDF 未提取到文本，可能是扫描版 PDF，需要 OCR。"
                )

            # 3. 提取元数据
            metadata = self._extract_metadata(
                pages,
                pdf_path,
            )

            # 4. 登记数据库
            registration = self.registry.register_paper(
                title=metadata["title"],
                file_path=str(pdf_path),
                authors=metadata["authors"],
                year=metadata["year"],
                abstract=metadata["abstract"],
                keywords=keywords,
                category=category,
                total_pages=len(pages),
                metadata_sources=metadata["metadata_sources"],
            )

            if not registration["success"]:
                return {
                    "success": False,
                    "reason": "duplicate",
                    "paper": registration["paper"],
                }

            paper_id = registration["paper"]["paper_id"]

            self.registry.update_index_status(
                paper_id,
                "processing",
            )

            # 5. 切块
            chunks = self._build_chunks(
                pages,
                paper_id,
            )

            if not chunks:
                raise ValueError("论文切块结果为空")

            # 6. 写入向量库
            inserted = self._write_vectors(chunks)

            # 7. 更新索引状态
            self.registry.update_index_status(
                paper_id,
                "indexed",
            )

            return {
                "success": True,
                "paper_id": paper_id,
                "title": metadata["title"],
                "pages": len(pages),
                "chunks": len(chunks),
                "vectors_inserted": inserted,
                "message": "论文导入成功",
            }

        except Exception as e:
            registered = self.registry.find_by_hash(file_hash)

            if registered:
                paper_id = registered["paper_id"]

                # 清除可能已经写入的部分向量
                try:
                    self.vector_store.delete(
                        where={"paper_id": paper_id}
                    )
                except Exception as cleanup_error:
                    print(
                        f"向量清理失败: {cleanup_error}"
                    )

                # 更新失败状态
                self.registry.update_index_status(
                    paper_id,
                    "failed",
                )

            return {
                "success": False,
                "error": str(e),
                "file": str(pdf_path),
            }


    @staticmethod
    def _calculate_hash(file_path: Path) -> str:
        sha256 = hashlib.sha256()

        with open(file_path, "rb") as f:
            for block in iter(
                lambda: f.read(1024 * 1024),
                b"",
            ):
                sha256.update(block)

        return sha256.hexdigest()
