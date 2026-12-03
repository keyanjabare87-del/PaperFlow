from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

splitter = RecursiveCharacterTextSplitter(
    chunk_size=1000,
    chunk_overlap=200,
    separators=[
        "\n\n",
        "\n",
        "。 ",
        "。",
        ". ",
        " ",
        "",
    ],
)

def split_documents(pages: list[dict]) -> list[Document]:

    documents = []

    for page_data in pages:
        page_document = Document(
            page_content = page_data["text"],
            metadata=page_data["metadata"],
        )

        chunks = splitter.split_documents([page_document])

        for index, chunk in enumerate(chunks):
            chunk.metadata["chunk_index"] = index
            documents.append(chunk)
    return documents