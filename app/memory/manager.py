import json
import logging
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

logger = logging.getLogger(__name__)

#: 送进记忆抽取提示词的现有记忆条数上限（按 updated_at 倒序取最近 N 条）。
PROMPT_MEMORY_LIMIT = 5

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

    # 只把最近 N 条送进提示词：全部塞进去会让 prompt 随记忆数线性膨胀
    # （100 条 ≈ 5,000 token），挤占 8192 上下文并拖慢推理。
    # 判断"是新增还是修正"只需要最近的记忆；更早的 ID 即使被模型引用，
    # 下面的 current_memories 仍会读全量做存在性校验，不会误写。
    recent = existing_memories[:PROMPT_MEMORY_LIMIT]
    existing_text = "\n".join(
        (
            f"ID={item['id']} | "
            f"类别={item['category']} | "
            f"内容={item['memory']}"
        )
        for item in recent
    )
    if len(existing_memories) > PROMPT_MEMORY_LIMIT:
        existing_text += (
            f"\n（另有 {len(existing_memories) - PROMPT_MEMORY_LIMIT} 条较早记忆未列出）"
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

    try:
        response = llm.invoke(prompt)
    except Exception as exc:  # noqa: BLE001 - 记忆抽取失败不应中断调用方
        logger.warning("记忆抽取的模型调用失败，未修改数据库：%s: %s", type(exc).__name__, exc)
        return

    try:
        result = json.loads(response.content)
    except (json.JSONDecodeError, TypeError):
        logger.warning("记忆决策解析失败，未修改数据库。")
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
            try:
                vector = embed_text(memory)

                add_memory(
                    category=category,
                    memory=memory,
                    keywords=keywords,
                    source="user_message",
                    embedding=vector,
                )
            except Exception as exc:  # noqa: BLE001 - 单条失败不中断其余动作
                logger.warning("新增记忆失败（跳过）：%s: %s", type(exc).__name__, exc)
                continue

            logger.info("新增记忆：%s", memory)

        elif action == "update":

            target_id = item.get("target_id")

            # 不允许模型更新不存在的记录
            if target_id not in current_memories:
                logger.warning("更新目标不存在，跳过：%s", target_id)
                continue

            try:
                vector = embed_text(memory)

                update_memory(
                    memory_id=target_id,
                    category=category,
                    memory=memory,
                    keywords=keywords,
                    embedding=vector,
                )
            except Exception as exc:  # noqa: BLE001 - 单条失败不中断其余动作
                logger.warning("更新记忆失败（跳过）：%s: %s", type(exc).__name__, exc)
                continue

            logger.info("更新记忆 ID=%s：%s", target_id, memory)


def initialize_memory():
    init_memory_db()