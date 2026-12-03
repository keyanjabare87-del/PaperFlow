import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.rag.qa_chain import (
    generate_rag_answer,
    render_answer,
)


def main():

    print("PaperFlow Evidence-based RAG")
    print("输入 exit 退出\n")

    while True:

        question = input("问题：").strip()

        if question.lower() in {
            "exit",
            "quit",
        }:
            break

        if not question:
            continue

        result = generate_rag_answer(
            question=question,
            top_k=5,
        )

        render_answer(result)


if __name__ == "__main__":
    main()