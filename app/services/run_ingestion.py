import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import argparse

from app.services.paper_ingestion_service import (
    PaperIngestionService,
)


def main():
    parser = argparse.ArgumentParser(
        description="PaperFlow PDF Ingestion"
    )

    parser.add_argument(
        "path",
        type=str,
        help="PDF文件路径或论文文件夹路径",
    )

    parser.add_argument(
        "--category",
        default="",
        help="论文领域分类",
    )

    parser.add_argument(
        "--keywords",
        default="",
        help="论文关键词，逗号分隔",
    )

    parser.add_argument(
        "--db",
        default=None,
        help="论文登记库路径（默认 data/database/paper_registry_v2.sqlite）",
    )

    parser.add_argument(
        "--chroma-dir",
        default=None,
        help="Chroma 向量库目录（默认 data/chroma，可指向副本做隔离验证）",
    )

    args = parser.parse_args()

    path = Path(args.path)

    service = PaperIngestionService(
        db_path=args.db,
        chroma_dir=args.chroma_dir,
    )

    if path.is_file():
        pdf_files = [path]
    elif path.is_dir():
        pdf_files = sorted(path.rglob("*.pdf"))
    else:
        print("路径不存在")
        return

    if not pdf_files:
        print("没有发现 PDF 文件")
        return

    print(f"发现 {len(pdf_files)} 篇 PDF\n")

    for pdf_file in pdf_files:
        print("=" * 60)
        print(f"导入: {pdf_file.name}")

        result = service.ingest_pdf(
            pdf_path=pdf_file,
            category=args.category,
            keywords=args.keywords,
        )

        for key, value in result.items():
            print(f"{key}: {value}")

    print("\n导入任务结束")


if __name__ == "__main__":
    main()
