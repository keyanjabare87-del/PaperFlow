import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.graph.workflow import build_paper_graph


def main():
    graph = build_paper_graph()

    initial_state = {
        "title": "Attention Is All You Need",
        "abstract": """
        The dominant sequence transduction models are based on
        complex recurrent or convolutional neural networks.
        We propose a new simple network architecture, the Transformer,
        based solely on attention mechanisms.
        """,
        "analysis": "",
        "quality_check": "",
        "research_field": "",
        "keywords": "",
        "final_report": "",
        "retry_count": 0,
        "max_retries": 2,
    }

    print("========== STREAMING ==========")

    for event in graph.stream(
        initial_state,
        stream_mode="updates",
    ):
        for node_name, update in event.items():
            print(f"\n[Node completed] {node_name}")
            print("-" * 50)

            for key, value in update.items():
                preview = str(value)

                if len(preview) > 300:
                    preview = preview[:300] + "..."

                print(f"{key}: {preview}")

    print("\n========== GRAPH ==========")

    mermaid = graph.get_graph().draw_mermaid()
    print(mermaid)


if __name__ == "__main__":
    main()