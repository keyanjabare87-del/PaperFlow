
from pathlib import Path

from data.database.paper_registry import PaperRegistry
from app.services.paper_ingestion_service import PaperIngestionService


class PaperManagementService:

    def __init__(self):
        self.registry = PaperRegistry()
        self.ingestion = PaperIngestionService()
        self.vector_store = self.ingestion.vector_store

    def list_papers(
        self,
        keyword: str = "",
        category: str = "",
        year: int | None = None,
    ) -> list[dict]:
        return self.registry.list_papers(
            keyword=keyword,
            category=category,
            year=year,
        )

    def get_paper_details(self, paper_id: str) -> dict:
        paper = self.registry.get_paper(paper_id)

        if not paper:
            return {
                "success": False,
                "error": f"未找到论文：{paper_id}",
            }

        return {
            "success": True,
            "paper": paper,
        }

    def update_paper_metadata(
        self,
        paper_id: str,
        **fields,
    ) -> dict:
        paper = self.registry.get_paper(paper_id)

        if not paper:
            return {
                "success": False,
                "error": "论文不存在",
            }

        updated = self.registry.update_metadata(
            paper_id,
            **fields,
        )

        return {
            "success": updated,
            "paper_id": paper_id,
            "message": "元数据更新成功" if updated else "没有可更新字段",
        }

    def delete_paper(self, paper_id: str) -> dict:
        """先删除向量，再删除注册表记录。"""

        paper = self.registry.get_paper(paper_id)

        if not paper:
            return {
                "success": False,
                "error": "论文不存在",
            }

        try:
            self.vector_store.delete(
                where={"paper_id": paper_id}
            )
        except Exception as e:
            return {
                "success": False,
                "error": f"向量删除失败，未删除注册表记录：{e}",
            }

        deleted = self.registry.delete_paper_record(
            paper_id
        )

        return {
            "success": deleted,
            "paper_id": paper_id,
            "message": "论文及其向量已删除" if deleted else "注册表删除失败",
        }

    def reindex_paper(self, paper_id: str) -> dict:
        """删除旧向量后，重新导入原始 PDF。"""

        paper = self.registry.get_paper(paper_id)

        if not paper:
            return {
                "success": False,
                "error": "论文不存在",
            }

        pdf_path = Path(paper["file_path"])

        if not pdf_path.exists():
            return {
                "success": False,
                "error": f"原始 PDF 不存在：{pdf_path}",
            }

        # 先删除旧向量
        try:
            self.vector_store.delete(
                where={"paper_id": paper_id}
            )
        except Exception as e:
            return {
                "success": False,
                "error": f"旧向量删除失败：{e}",
            }

        # 保留旧记录，重新生成 chunks
        self.registry.update_index_status(
            paper_id,
            "processing",
        )

        try:
            pages = self.ingestion._read_pdf(pdf_path)

            chunks = self.ingestion._build_chunks(
                pages,
                paper_id,
            )

            if not chunks:
                raise ValueError("没有可索引的文本")

            inserted = self.ingestion._write_vectors(chunks)

            self.registry.update_index_status(
                paper_id,
                "indexed",
            )

            return {
                "success": True,
                "paper_id": paper_id,
                "chunks": len(chunks),
                "vectors_inserted": inserted,
                "message": "重新索引成功",
            }

        except Exception as e:
            self.registry.update_index_status(
                paper_id,
                "failed",
            )

            return {
                "success": False,
                "paper_id": paper_id,
                "error": str(e),
            }
