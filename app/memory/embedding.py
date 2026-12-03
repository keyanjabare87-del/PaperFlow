import os

import numpy as np
from langchain_ollama import OllamaEmbeddings

# 与 RAG 共用同一 embedding 模型名（PAPERFLOW_EMBED_MODEL 可覆盖），
# 避免"对话换模型把记忆向量也换掉"这类隐式变化。
embeddings = OllamaEmbeddings(
    model=(os.environ.get("PAPERFLOW_EMBED_MODEL") or "nomic-embed-text").strip(),
)


def embed_text(text: str) -> list[float]:
    return embeddings.embed_query(text)


def cosine_similarity(
    vector_a: list[float],
    vector_b: list[float],
) -> float:

    a = np.asarray(vector_a, dtype=np.float32)
    b = np.asarray(vector_b, dtype=np.float32)

    denominator = np.linalg.norm(a) * np.linalg.norm(b)

    if denominator == 0:
        return 0.0

    return float(np.dot(a, b) / denominator)