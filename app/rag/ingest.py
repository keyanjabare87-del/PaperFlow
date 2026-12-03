import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.rag.pdf_loader import load_pdf
from app.rag.splitter import split_documents
from app.rag.vector_store import add_documents

PROJECT_ROOT = Path(__file__).resolve().parents[2]

PAPERS_DIR = PROJECT_ROOT / "data" / "papers"

def ingest_pdf(pdf_path: Path):

    print(f"\n开始解析：{pdf_path.name}")

    pages = load_pdf(str(pdf_path))

    print(f"解析页数：{len(pages)}")

    chunks = split_documents(pages)

    print(f"生成分块：{len(chunks)}")

    inserted = add_documents(chunks)

    print(f"新增向量：{inserted}")

    return inserted


def main():

    PAPERS_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    pdf_files = list(PAPERS_DIR.glob("*.pdf"))

    if not pdf_files:
        print("请先将 PDF 放入 data/papers 目录。")
        return

    for pdf_path in pdf_files:
        ingest_pdf(pdf_path)


if __name__ == "__main__":
    main()