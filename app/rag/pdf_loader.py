from pathlib import Path
import pymupdf

def load_pdf(pdf_path):
    """
    Load a PDF file and extract its text content.

    Args:
        file_path (str or Path): The path to the PDF file.
    """
    path = Path(pdf_path)

    if not path.exists():
        raise FileNotFoundError(f"The file {pdf_path} does not exist.")

    documents = []

    with pymupdf.open(path) as pdf:
        for page_index, page in enumerate(pdf):
            text = page.get_text()
            if not text.strip():
                continue  # Skip empty pages
            documents.append({
                "text": text,
                "metadata": {
                    "source": path.name,
                    "file_path": str(path.resolve()),
                    "page": page_index + 1,
                    "total_pages": len(pdf),
                }
            })
    return documents