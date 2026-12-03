from langgraph.graph import (
    StateGraph,
    MessagesState,
    START,
    END,
)

from langgraph.prebuilt import (
    ToolNode,
    tools_condition,
)

from app.graph.agent_nodes import (
    agent_node,
    memory_retrieve_node,
    memory_save_node,
)

from app.tools.paper_tools import TOOLS


class AgentState(MessagesState):
    memory_context: str
    current_user_input: str


def build_agent_graph(checkpointer=None):

    builder = StateGraph(AgentState)

    builder.add_node(
        "memory_retrieve",
        memory_retrieve_node,
    )

    builder.add_node(
        "agent",
        agent_node,
    )

    builder.add_node(
        "tools",
        ToolNode(TOOLS),
    )

    builder.add_node(
        "memory_save",
        memory_save_node,
    )

    # 开始先检索长期记忆
    builder.add_edge(
        START,
        "memory_retrieve",
    )

    builder.add_edge(
        "memory_retrieve",
        "agent",
    )

    # Agent 判断调用工具还是完成回答
    builder.add_conditional_edges(
        "agent",
        tools_condition,
        {
            "tools": "tools",
            END: "memory_save",
        },
    )

    # 工具执行后返回 Agent
    builder.add_edge(
        "tools",
        "agent",
    )

    # 对话完成后提取长期记忆
    builder.add_edge(
        "memory_save",
        END,
    )

    return builder.compile(
        checkpointer=checkpointer,
    )