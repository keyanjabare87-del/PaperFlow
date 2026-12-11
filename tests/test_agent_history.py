"""GAP-17：Agent 会话历史预算测试。

背景
----
LangGraph checkpoint 会永久累积 messages，而 ``agent_node`` 每轮把**全部**
历史发给模型。Qwen3:4B 服务端上下文约 8192 token，超出后 Ollama 静默截断
输入，模型基于残缺上下文作答；``ChatOllama`` 又不受 BUG-16 的长度守卫保护。

本文件钉住 4 条契约：
1. 最近的消息优先保留，最旧的消息先丢；
2. 绝不产生"没有对应 tool_calls 的 ToolMessage"（Ollama 会 400）；
3. 单条超长消息折叠而不是整条丢弃，且**不修改**原对象；
4. 裁剪事实要写进系统提示（不静默丢），裁完仍超预算则明确报错。
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.graph import agent_nodes
from app.graph.agent_nodes import (
    AgentContextOverflowError,
    history_budget_chars,
    trim_history,
)


def _tool_turn(call_id: str, payload: str) -> list:
    """构造一轮"模型调工具 + 工具返回"。"""
    return [
        AIMessage(
            content="",
            tool_calls=[{"name": "list_papers", "args": {"limit": 5}, "id": call_id}],
        ),
        ToolMessage(content=payload, tool_call_id=call_id, name="list_papers"),
    ]


class TestHistoryBudget(unittest.TestCase):
    def test_budget_follows_context_window(self) -> None:
        with patch.dict(os.environ, {"PAPERFLOW_OLLAMA_NUM_CTX": "8192"}, clear=False):
            os.environ.pop("PAPERFLOW_AGENT_HISTORY_CHARS", None)
            budget = history_budget_chars()
        # 8192 - 3072 输出预留 = 5120 输入 token ≈ 17.4k 字符，再扣系统提示
        self.assertGreater(budget, 8000)
        self.assertLess(budget, 18000)

    def test_explicit_override_wins(self) -> None:
        with patch.dict(os.environ, {"PAPERFLOW_AGENT_HISTORY_CHARS": "2000"}, clear=False):
            self.assertEqual(history_budget_chars(), 2000)

    def test_larger_window_yields_larger_budget(self) -> None:
        with patch.dict(os.environ, {"PAPERFLOW_OLLAMA_NUM_CTX": "4096"}, clear=False):
            os.environ.pop("PAPERFLOW_AGENT_HISTORY_CHARS", None)
            small = history_budget_chars()
        with patch.dict(os.environ, {"PAPERFLOW_OLLAMA_NUM_CTX": "16384"}, clear=False):
            os.environ.pop("PAPERFLOW_AGENT_HISTORY_CHARS", None)
            large = history_budget_chars()
        self.assertGreater(large, small)


class TestTrimHistory(unittest.TestCase):
    def test_keeps_recent_messages_and_drops_oldest(self) -> None:
        messages = [HumanMessage(content=f"第 {i} 轮：" + "内容" * 100) for i in range(10)]
        kept, dropped, shrunk = trim_history(messages, budget_chars=800)

        self.assertGreater(dropped, 0)
        self.assertEqual(shrunk, 0)
        # 最后一条（本轮问题）必须保留
        self.assertEqual(kept[-1].content, messages[-1].content)
        # 保留的是连续后缀
        self.assertEqual(kept, messages[-len(kept):])

    def test_never_starts_with_orphan_tool_message(self) -> None:
        messages = [HumanMessage(content="旧问题" + "x" * 400)]
        messages += _tool_turn("call_1", "旧工具结果" + "y" * 400)
        messages += [HumanMessage(content="新问题" + "z" * 400)]

        kept, dropped, _ = trim_history(messages, budget_chars=450)

        self.assertGreater(dropped, 0)
        self.assertNotEqual(getattr(kept[0], "type", ""), "tool")
        # 每条 ToolMessage 都必须能找到带对应 tool_call_id 的前置 AIMessage
        for index, message in enumerate(kept):
            if getattr(message, "type", "") != "tool":
                continue
            call_id = getattr(message, "tool_call_id", "")
            declared = {
                call.get("id")
                for prev in kept[:index]
                for call in (getattr(prev, "tool_calls", None) or [])
            }
            self.assertIn(call_id, declared, "保留了没有前置 tool_calls 的 ToolMessage")

    def test_tool_pair_is_kept_together_when_it_fits(self) -> None:
        messages = [HumanMessage(content="问题" + "q" * 100)]
        messages += _tool_turn("call_1", "工具结果" + "r" * 100)

        kept, dropped, _ = trim_history(messages, budget_chars=10000)

        self.assertEqual(dropped, 0)
        self.assertEqual([m.type for m in kept], ["human", "ai", "tool"])

    def test_single_oversized_latest_message_is_folded_not_dropped(self) -> None:
        huge = "开头" + "中" * 20000 + "结尾"
        messages = [HumanMessage(content="旧"), HumanMessage(content=huge)]

        kept, dropped, shrunk = trim_history(messages, budget_chars=7000)

        self.assertEqual(dropped, 0)
        self.assertEqual(shrunk, 1)
        self.assertEqual(len(kept), 2)
        text = kept[-1].content
        self.assertTrue(text.startswith("开头"))
        self.assertTrue(text.endswith("结尾"))
        self.assertIn("此处省略", text)
        self.assertLess(len(text), 7000)

    def test_folding_does_not_mutate_original_message(self) -> None:
        huge = "a" * 10000
        original = HumanMessage(content=huge)

        trim_history([original], budget_chars=1000)

        self.assertEqual(original.content, huge)

    def test_latest_question_survives_even_when_budget_is_tiny(self) -> None:
        """预算极紧时，至少要把本轮问题送给模型（否则模型无从作答）。"""
        messages = [HumanMessage(content="很久以前的问题")]
        messages += _tool_turn("call_1", "很长的工具结果" + "y" * 6000)

        kept, dropped, _ = trim_history(messages, budget_chars=10)

        self.assertGreater(dropped, 0)
        self.assertEqual([item.type for item in kept], ["human"])
        self.assertEqual(kept[0].content, "很久以前的问题")

    def test_empty_history(self) -> None:
        self.assertEqual(trim_history([], budget_chars=1000), ([], 0, 0))


class _FakeClient:
    """记录实际送给模型的消息，不发起任何网络调用。"""

    def __init__(self) -> None:
        self.seen: list = []

    def bind_tools(self, tools):  # noqa: ANN001, ANN201
        return self

    def invoke(self, messages):  # noqa: ANN001, ANN201
        self.seen = list(messages)
        return AIMessage(content="好的")


class TestAgentNodeTrimming(unittest.TestCase):
    def test_truncation_is_announced_in_system_prompt(self) -> None:
        client = _FakeClient()
        messages = [HumanMessage(content=f"第 {i} 轮：" + "很长的历史" * 200) for i in range(8)]
        messages.append(HumanMessage(content="最新问题"))

        with patch.object(agent_nodes, "_resolve_client", return_value=client), patch.dict(
            os.environ, {"PAPERFLOW_AGENT_HISTORY_CHARS": "1200"}, clear=False
        ):
            result = agent_nodes.agent_node({"messages": messages, "memory_context": ""})

        self.assertEqual(result["messages"][0].content, "好的")
        system = client.seen[0]
        self.assertIsInstance(system, SystemMessage)
        self.assertIn("上下文说明", system.content)
        self.assertIn("已省略", system.content)
        # 最后一条一定是本轮问题
        self.assertEqual(client.seen[-1].content, "最新问题")

    def test_overflow_raises_instead_of_silent_truncation(self) -> None:
        client = _FakeClient()
        messages = [HumanMessage(content="问题" + "x" * 500)]

        with patch.object(agent_nodes, "_resolve_client", return_value=client), patch.dict(
            os.environ,
            {"PAPERFLOW_OLLAMA_NUM_CTX": "512", "PAPERFLOW_AGENT_HISTORY_CHARS": "1000"},
            clear=False,
        ):
            with self.assertRaises(AgentContextOverflowError):
                agent_nodes.agent_node({"messages": messages, "memory_context": ""})

        self.assertEqual(client.seen, [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
