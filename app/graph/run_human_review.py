import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from app.graph.workflow import build_paper_graph

DB_PATH = (
    Path(__file__).resolve().parents[2]
    / "data"
    / "database"
    / "paperflow_checkpoints.sqlite"
)


def main():

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    with SqliteSaver.from_conn_string(str(DB_PATH)) as checkpointer:

        graph = build_paper_graph(checkpointer=checkpointer)

        config = {
            "configurable": {
                "thread_id": "paper-human-review-001"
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
            "human_decision": "",
            "human_feedback": "",
            "approved": False,
        }

        # 第一次执行：运行到人工审核节点时暂停
        result = graph.invoke(initial_state, config=config)

        while True:

            snapshot = graph.get_state(config)

            if not snapshot.next:
                print("\n工作流已经结束。")
                break

            # 获取 interrupt 返回的审核信息
            interrupts = snapshot.tasks[0].interrupts

            if not interrupts:
                print("当前存在待执行节点：", snapshot.next)
                result = graph.invoke(None, config=config)
                continue

            review_data = interrupts[0].value

            print("\n========== HUMAN REVIEW ==========")
            print("论文：", review_data["title"])
            print("\n分析结果：")
            print(review_data["analysis"])

            print("\n质量检查：")
            print(review_data["quality_check"])

            print("\n研究领域：")
            print(review_data["research_field"])

            print("\n关键词：")
            print(review_data["keywords"])

            print("\n1. approve")
            print("2. revise")
            print("3. reject")

            choice = input("\n请选择：").strip()

            if choice == "1":
                decision = "approve"
                feedback = ""

            elif choice == "2":
                decision = "revise"
                feedback = input("请输入修改意见：")

            elif choice == "3":
                decision = "reject"
                feedback = ""

            else:
                print("无效选择，请重新输入。")
                continue

            # 恢复工作流
            result = graph.invoke(
                Command(
                    resume={
                        "decision": decision,
                        "feedback": feedback,
                    }
                ),
                config=config,
            )

        final_state = graph.get_state(config)

        print("\n========== FINAL RESULT ==========")
        print("Approved:", final_state.values.get("approved"))
        print(final_state.values.get("final_report", ""))


if __name__ == "__main__":
    main()