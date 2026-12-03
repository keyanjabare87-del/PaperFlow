import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from langgraph.checkpoint.sqlite import SqliteSaver

from app.graph.workflow import build_paper_graph


DB_PATH = (
    Path(__file__).resolve().parents[2]
    / "data"
    / "database"
    / "paperflow_checkpoints.sqlite"
)


def main():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    # SQLite Checkpointer 生命周期
    with SqliteSaver.from_conn_string(str(DB_PATH)) as checkpointer:

        # 编译带持久化能力的 Graph
        graph = build_paper_graph(checkpointer=checkpointer)

        # 任务 ID：同一个任务使用同一个 thread_id
        config = {
            "configurable": {
                "thread_id": "paper-transformer-001"
            }
        }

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

        # 执行 Graph
        result = graph.invoke(initial_state, config=config)

        print("\n========== FINAL REPORT ==========\n")
        print(result["final_report"])

        # 查询当前线程最新 State
        snapshot = graph.get_state(config)

        print("\n========== CURRENT STATE ==========")
        print("Thread ID:", config["configurable"]["thread_id"])
        print("Next Nodes:", snapshot.next)
        print("State Values:")
        print(snapshot.values)

        # 查看历史 Checkpoints
        print("\n========== CHECKPOINT HISTORY ==========")

        for item in graph.get_state_history(config):
            print(
                "Checkpoint ID:",
                item.config["configurable"].get("checkpoint_id"),
            )
            print("Next:", item.next)
            print("Metadata:", item.metadata)
            print("-" * 60)


if __name__ == "__main__":
    main()