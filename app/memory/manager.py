import json
import re

import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from app.memory.store import (
    init_memory_db,
    add_memory,
    update_memory,
    get_all_memories,
)

from app.memory.embedding import (
    embed_text,
    cosine_similarity,
)


from app.llm.legacy import build_legacy_chat_model

llm = build_legacy_chat_model(temperature=0, json_mode=True)


def retrieve_memories(
    query: str,
    top_k: int = 5,
    threshold: float = 0.35,
) -> list[dict]:

    memories = get_all_memories()

    if not memories:
        return []

    query_vector = embed_text(query)

    scored = []

    for memory in memories:

        stored_vector = memory.get("embedding")

        # 兼容旧记忆：首次检索时补建向量
        if stored_vector:
            try:
                vector = json.loads(stored_vector)
            except (json.JSONDecodeError, TypeError):
                vector = embed_text(memory["memory"])
        else:
            vector = embed_text(memory["memory"])

        score = cosine_similarity(
            query_vector,
            vector,
        )

        # 为旧记忆补存向量
        if not stored_vector:
            update_memory(
                memory_id=memory["id"],
                category=memory["category"],
                memory=memory["memory"],
                keywords=memory["keywords"],
                embedding=vector,
            )

        if score >= threshold:
            scored.append((score, memory))

    scored.sort(
        key=lambda item: item[0],
        reverse=True,
    )

    return [
        {
            **memory,
            "similarity": score,
        }
        for score, memory in scored[:top_k]
    ]


def format_memories(memories: list[dict]) -> str:

    if not memories:
        return "没有检索到相关长期记忆。"

    return "\n".join(
        (
            f"- ID: {item['id']}; "
            f"类别: {item['category']}; "
            f"内容: {item['memory']}; "
            f"相似度: {item['similarity']:.3f}"
        )
        for item in memories
    )


def extract_and_update_memories(user_message: str):

    if not user_message.strip():
        return

    existing_memories = get_all_memories()

    existing_text = "\n".join(
        (
            f"ID={item['id']} | "
            f"类别={item['category']} | "
            f"内容={item['memory']}"
        )
        for item in existing_memories
    )

    prompt = f"""
你是一个长期记忆管理器。

只从用户本轮消息中提取明确、值得长期保留的信息。
不要从助手回答中推测用户事实。

现有记忆：
{existing_text or "暂无"}

用户本轮消息：
{user_message}

判断每条新信息应该如何处理：

1. add：新信息，现有记忆没有相同内容。
2. update：用户明确修正或替换了某条旧信息。
3. skip：临时问题、普通知识问答、无法确认的信息。

严格规则：
- 只有用户明确表达的事实才能写入。
- 不要把助手的建议当成用户已经作出的决定。
- update 必须指定现有记忆中真实存在的 ID。
- 不要仅因为两条记忆相关就更新；必须存在明确修正或替代关系。
- 不要删除任何记忆。
- 不要保存密码、密钥、账号等信息。
- 不要保存不必要的敏感个人信息。
- 不要将模型推测写成事实。

只输出 JSON，格式如下：
{{
  "actions": [
    {{
      "action": "add",
      "target_id": null,
      "category": "project",
      "memory": "用户正在开发PaperFlow论文Agent",
      "keywords": "PaperFlow, Agent, 论文"
    }}
  ]
}}

没有可保存信息时：
{{"actions": []}}
"""

    response = llm.invoke(prompt)

    try:
        result = json.loads(response.content)
    except (json.JSONDecodeError, TypeError):
        print("[Memory] 记忆决策解析失败，未修改数据库。")
        return

    # 重新读取，防止模型返回过期或不存在的 ID
    current_memories = {
        item["id"]: item
        for item in get_all_memories()
    }

    for item in result.get("actions", []):

        action = item.get("action")
        category = str(item.get("category", "")).strip()
        memory = str(item.get("memory", "")).strip()
        keywords = str(item.get("keywords", "")).strip()

        if action == "skip":
            continue

        if not category or not memory:
            continue

        if action == "add":
            vector = embed_text(memory)

            add_memory(
                category=category,
                memory=memory,
                keywords=keywords,
                source="user_message",
                embedding=vector,
            )

            print(f"[Memory] 新增：{memory}")

        elif action == "update":

            target_id = item.get("target_id")

            # 不允许模型更新不存在的记录
            if target_id not in current_memories:
                print("[Memory] 更新目标不存在，跳过。")
                continue

            vector = embed_text(memory)

            update_memory(
                memory_id=target_id,
                category=category,
                memory=memory,
                keywords=keywords,
                embedding=vector,
            )

            print(f"[Memory] 更新 ID={target_id}：{memory}")


def initialize_memory():
    init_memory_db()