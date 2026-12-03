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
        "keywords": "",
        "analysis": "",
        "quality_check": "",
        "research_field": "",
        "final_report": "",
        "retry_count": 0,
        "max_retries": 2,
    }

    result = graph.invoke(initial_state)

    print("\n========== FINAL REPORT ==========\n")
    print(result["final_report"])

    print("\n========== EXECUTION INFO ==========")
    print("Retry count:", result["retry_count"])
    print("Quality check:", result["quality_check"])


if __name__ == "__main__":
    main()