import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.rag.vector_store import get_vector_store

def search_papers(
    query: str,
    top_k: int = 5,
    score_threshold: float = 0.35,
) -> list[dict]:

    vector_store = get_vector_store()

    results = vector_store.similarity_search_with_relevance_scores(
        query,
        k=top_k,
    )

    output = []

    for document, score in results:

        if score < score_threshold:
            continue

        output.append({
            "content": document.page_content,
            "source": document.metadata["source"],
            "page": document.metadata["page"],
            "chunk_index": document.metadata["chunk_index"],
            "score": float(score),
        })

    return output


def format_retrieval_results(
    results: list[dict],
) -> str:

    if not results:
        return "没有检索到足够相关的论文原文。"

    formatted = []

    for index, item in enumerate(results, start=1):

        formatted.append(
            f"""
[证据 {index}]
论文：{item['source']}
页码：第 {item['page']} 页
分块：{item['chunk_index']}
相似度：{item['score']:.4f}

原文：
{item['content']}
"""
        )

    return "\n\n".join(formatted)

def assign_evidence_ids(results: list[dict])->list[dict]:
    """为本轮检索结果分配唯一证据 ID。"""
    evidence_list = []

    for index, item in enumerate(results, start=1):

        evidence = {
            **item,
            "evidence_id": f"E{index}",
        }

        evidence_list.append(evidence)

    return evidence_list


def build_evidence_context(
    evidence_list: list[dict],
) -> str:

    if not evidence_list:
        return "没有检索到证据。"

    blocks = []

    for item in evidence_list:

        # page 可能为 None（老向量 metadata 缺 page 字段）。直接格式化会输出
        # "页码：None"，模型可能据此编造页码——显式写"未知"更安全。
        page = item.get("page")
        page_text = str(page) if page is not None else "未知"

        blocks.append(
            f"""
[{item['evidence_id']}]
论文：{item['source']}
页码：{page_text}
原文：
{item['content']}
"""
        )

    return "\n\n".join(blocks)