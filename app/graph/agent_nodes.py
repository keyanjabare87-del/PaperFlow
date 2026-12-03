import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.tools.paper_tools import TOOLS

from app.memory.manager import (
    retrieve_memories,
    format_memories,
    extract_and_update_memories,
)

# 旧链路兼容：模型名统一来自本地路由配置（不使用云端配置）
from app.llm.legacy import build_legacy_chat_model

llm = build_legacy_chat_model(temperature=0)

# 让模型具备工具调用能力
llm_with_tools = llm.bind_tools(TOOLS)

def memory_retrieve_node(state):
    user_message = next(
        (
            message.content
            for message in reversed(state["messages"])
            if message.type == "human"
        ),
        "",
    )

    memories = retrieve_memories(
        query=user_message,
        top_k=5,
    )

    memory_context = format_memories(memories)

    print(
        f"\n[Memory] 检索到 {len(memories)} 条长期记忆"
    )

    return {
        "memory_context": memory_context,
        "current_user_input": user_message,
    }


def agent_node(state):
    response = llm_with_tools.invoke(
        state["messages"]
    )

    return {
        "messages": [response]
    }

def memory_save_node(state):

    user_message = state.get(
        "current_user_input",
        "",
    )

    if user_message:
        extract_and_update_memories(
            user_message=user_message,
        )

    return {}