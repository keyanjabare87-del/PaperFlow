import sys
from pathlib import Path
# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver

from app.graph.agent_workflow import build_agent_graph
from app.memory.manager import initialize_memory

PROJECT_ROOT = Path(__file__).resolve().parents[2]

DB_DIR = PROJECT_ROOT / "data" / "database"
DB_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DB_DIR / "agent_memory.sqlite"

def run_streaming_agent(graph, user_input, config):

    print("\n========== Agent ==========\n")

    # 同时监听模型消息和节点状态更新
    for mode, data in graph.stream(
        {"messages": [HumanMessage(content=user_input)]},
        config=config,
        stream_mode=["messages", "updates"],
    ):

        # 1. 实时输出模型文本
        if mode == "messages":

            message_chunk, metadata = data

            # 只输出 Agent 节点的文本
            if metadata.get("langgraph_node") == "agent":

                if isinstance(message_chunk.content, str):
                    print(
                        message_chunk.content,
                        end="",
                        flush=True,
                    )

        # 2. 监听节点更新
        elif mode == "updates":

            for node_name, update in data.items():

                # Agent 决定调用工具
                if node_name == "agent":

                    messages = update.get("messages", [])

                    for message in messages:

                        for tool_call in getattr(
                            message,
                            "tool_calls",
                            [],
                        ):

                            print(
                                f"\n\n[Tool Call] "
                                f"{tool_call['name']}"
                            )

                            print(
                                f"参数："
                                f"{tool_call['args']}"
                            )

                # 工具执行结果
                elif node_name == "tools":

                    messages = update.get("messages", [])

                    for message in messages:

                        print(
                            f"\n\n[Tool Result] "
                            f"{message.name}"
                        )

                        print(message.content)

    print("\n\n========== 完成 ==========\n")


def main():

    initialize_memory()

    # SQLite Checkpointer
    with SqliteSaver.from_conn_string(
        str(DB_PATH)
    ) as checkpointer:

        graph = build_agent_graph(
            checkpointer=checkpointer
        )

        # 用户可以输入一个稳定的 thread_id
        thread_id = input(
            "请输入会话 ID（例如 paper-research-001）："
        ).strip()

        if not thread_id:
            thread_id = "paper-research-001"

        config = {
            "configurable": {
                "thread_id": thread_id,
            },
            "recursion_limit": 20,
        }

        print(f"\n当前会话：{thread_id}")
        print("输入 exit 退出程序。")
        print("再次使用同一个会话 ID 可以恢复历史记忆。\n")

        while True:

            user_input = input("You: ").strip()

            if user_input.lower() in {
                "exit",
                "quit",
                "退出",
            }:
                break

            if not user_input:
                continue

            run_streaming_agent(
                graph=graph,
                user_input=user_input,
                config=config,
            )


if __name__ == "__main__":
    main()