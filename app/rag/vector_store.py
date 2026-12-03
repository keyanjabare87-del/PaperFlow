from pathlib import Path

from langchain_chroma import Chroma
from langchain_ollama import OllamaEmbeddings
from langchain_core.documents import Document


PROJECT_ROOT = Path(__file__).resolve().parents[2]

CHROMA_DIR = PROJECT_ROOT / "data" / "chroma"

COLLECTION_NAME = "paperflow_papers"


class _CachedEmbeddings:
    """查询嵌入缓存（Phase 5 O-C4）。

    嵌入是纯函数：同 (model, text) 恒等向量，缓存不存在过期问题。
    实测单次 embed_query 15–20ms（GPU 预热后），重复问题（Dify 重试/多轮）
    直接命中省去一次 HTTP 往返。容量 2048 条，超限清空（防膨胀）。
    """

    def __init__(self, inner) -> None:
        self._inner = inner
        self._model = getattr(inner, "model", "nomic-embed-text")
        self._query_cache: dict[str, list[float]] = {}
        self._doc_cache: dict[str, list[float]] = {}

    def _key(self, text: str) -> str:
        return hashlib.sha256(f"{self._model}::{text}".encode("utf-8")).hexdigest()[:24]

    def embed_query(self, text: str) -> list[float]:
        key = self._key(text)
        hit = self._query_cache.get(key)
        if hit is not None:
            return hit
        vector = self._inner.embed_query(text)
        if len(self._query_cache) >= 2048:
            self._query_cache.clear()
        self._query_cache[key] = vector
        return vector

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        misses: dict[str, list[int]] = {}
        for index, text in enumerate(texts):
            key = self._key(text)
            hit = self._doc_cache.get(key)
            if hit is not None:
                vectors.append(hit)
            else:
                vectors.append([])  # 占位，批量补齐
                misses.setdefault(key, []).append(index)
        if misses:
            unique_texts: list[str] = []
            for indices in misses.values():
                first_index = indices[0]
                unique_texts.append(texts[first_index])
            computed = self._inner.embed_documents(unique_texts)
            for key, vector in zip(misses.keys(), computed):
                if len(self._doc_cache) >= 4096:
                    self._doc_cache.clear()
                self._doc_cache[key] = vector
                for index in misses[key]:
                    vectors[index] = vector
        return vectors

    # 异步接口直通（本项目同步路径为主，保留兼容）
    async def aembed_query(self, text: str):
        return await self._inner.aembed_query(text)

    async def aembed_documents(self, texts):
        return await self._inner.aembed_documents(texts)

    def __getattr__(self, name):  # 其余属性透传
        return getattr(self._inner, name)


import hashlib
import os as _os
import threading

#: Embedding 模型独立于 Chat 模型：换对话模型不会动向量库。
#: 切换 embedding 需显式重建索引（见 app/rag/embedding_guard.py）。
_EMBED_MODEL = (_os.environ.get("PAPERFLOW_EMBED_MODEL") or "nomic-embed-text").strip()

# keep_alive：与生成模型同理——nomic 仅 0.3GB，6GB 卡常驻无压力；
# 实测空闲 5 分钟后卸载，冷嵌入 1.9s（Phase 5 O-R1）。
_EMBED_KEEP_ALIVE = _os.environ.get("PAPERFLOW_EMBED_KEEP_ALIVE", "60m").strip() or None


def _keep_alive_seconds(value: str) -> int:
    """把 "60m"/"3600" 解析成秒（langchain_ollama 的 int keep_alive 单位是秒，
    实测：传 60 时 `ollama ps` 显示 UNTIL 59s）。"""
    value = value.strip().lower()
    if value.endswith("m"):
        value = value[:-1]
        try:
            return max(60, int(value) * 60)
        except ValueError:
            return 3600
    try:
        return max(60, int(value))
    except ValueError:
        return 3600

embeddings = _CachedEmbeddings(
    OllamaEmbeddings(
        model=_EMBED_MODEL,
        keep_alive=None if _EMBED_KEEP_ALIVE is None else _keep_alive_seconds(_EMBED_KEEP_ALIVE),
    )
)


_STORE_LOCK = threading.Lock()
_STORE: "Chroma | None" = None


def get_vector_store(ensure_metadata: bool = True):
    """返回进程级复用的 Chroma 客户端。

    实测每次构造约 9–10ms（冷启动 117ms）；RAG 检索与 paper_detail 都会调用，
    按请求重复构造等于把固定开销放大到每个查询上。Chroma 客户端本身持有
    sqlite 连接，低并发下复用是安全的；写入路径已有锁与幂等 ID。
    """
    global _STORE
    if _STORE is None:
        with _STORE_LOCK:
            if _STORE is None:
                CHROMA_DIR.mkdir(parents=True, exist_ok=True)
                _STORE = Chroma(
                    collection_name=COLLECTION_NAME,
                    embedding_function=embeddings,
                    persist_directory=str(CHROMA_DIR),
                )
    store = _STORE
    # 首次构造时补齐集合元数据（模型名/维度），失败不阻塞业务。
    # 只写元数据，不重建、不清空（见 embedding_guard 的约束）。
    # ``ensure_metadata=False`` 供只读诊断使用，避免"看一眼状态"就产生写入。
    if ensure_metadata:
        try:
            from app.rag.embedding_guard import ensure_once

            ensure_once(store)
        except Exception:
            pass
    return store


def make_chunk_id(document: Document) -> str:

    source = document.metadata["source"]
    page = document.metadata["page"]
    chunk_index = document.metadata["chunk_index"]

    raw_id = (
        f"{source}_{page}_{chunk_index}"
        f"_{document.page_content}"
    )

    return hashlib.sha256(
        raw_id.encode("utf-8")
    ).hexdigest()


def add_documents(
    documents: list[Document],
) -> int:

    if not documents:
        return 0

    vector_store = get_vector_store()

    # 写入守卫：模型/维度与集合记录不一致时拒绝写入（不自动清库）
    from app.rag.embedding_guard import guard_write

    guard_write(vector_store)

    ids = [
        make_chunk_id(document)
        for document in documents
    ]

    # 同一批次内部去重
    unique_documents = {}
    for doc_id, document in zip(ids, documents):
        unique_documents[doc_id] = document

    unique_ids = list(unique_documents.keys())
    unique_docs = list(unique_documents.values())

    # 已存在的 ID 不重复写入
    existing = vector_store.get(
        ids=unique_ids,
        include=[],
    )

    existing_ids = set(existing["ids"])

    new_pairs = [
        (doc_id, doc)
        for doc_id, doc in zip(unique_ids, unique_docs)
        if doc_id not in existing_ids
    ]

    if not new_pairs:
        return 0

    new_ids, new_docs = zip(*new_pairs)

    vector_store.add_documents(
        documents=list(new_docs),
        ids=list(new_ids),
    )
    try:
        from app.rag.embedding_guard import ensure_metadata

        ensure_metadata(vector_store)
    except Exception:
        pass

    return len(new_docs)