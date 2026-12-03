import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.rag.retriever import (
    search_papers,
    format_retrieval_results,
)


def main():

    while True:

        query = input("\n请输入论文问题：").strip()

        if query.lower() in {"exit", "quit"}:
            break

        if not query:
            continue

        results = search_papers(
            query=query,
            top_k=5,
            score_threshold=0.35,
        )

        print("\n========== 检索结果 ==========")

        print(
            format_retrieval_results(results)
        )


if __name__ == "__main__":
    main()