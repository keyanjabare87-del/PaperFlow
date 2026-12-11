"""Agent Runtime 预算控制。

所有计数来自**真实执行事件**：模型调用与工具调用由 Runtime 主动记账；
token 用量来自 app.llm.usage 的真实记录，拿不到就记 None，**绝不估算**。

预算耗尽时不是错误，而是一种明确的终止状态：调用方拿得到已有部分结果和停止原因。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


class BudgetExhausted(RuntimeError):
    """预算耗尽；不是异常失败，而是可预期的终止原因。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class RuntimeBudget:
    max_agent_iterations: int = 8
    max_model_calls: int = 24
    max_tool_calls: int = 24
    max_retries: int = 2
    token_budget: int | None = None
    task_timeout_s: float = 300.0

    iterations: int = 0
    model_calls: int = 0
    tool_calls: int = 0
    retries: int = 0
    tokens: int = 0
    _started: float = field(default_factory=time.monotonic)

    # ---------------- 记账 ---------------- #

    def on_iteration(self) -> None:
        self.iterations += 1

    def on_model_call(self, tokens: int | None = None) -> None:
        self.model_calls += 1
        if tokens is not None and tokens >= 0:
            self.tokens += tokens

    def on_tool_call(self, *, retried: bool = False) -> None:
        self.tool_calls += 1
        if retried:
            self.retries += 1

    # ---------------- 检查 ---------------- #

    def check(self) -> None:
        """任一预算耗尽即抛 BudgetExhausted（带具体原因）。"""
        if self.iterations >= self.max_agent_iterations:
            raise BudgetExhausted(f"迭代次数耗尽（{self.iterations}/{self.max_agent_iterations}）")
        if self.model_calls >= self.max_model_calls:
            raise BudgetExhausted(f"模型调用次数耗尽（{self.model_calls}/{self.max_model_calls}）")
        if self.tool_calls >= self.max_tool_calls:
            raise BudgetExhausted(f"工具调用次数耗尽（{self.tool_calls}/{self.max_tool_calls}）")
        if self.retries >= self.max_retries:
            raise BudgetExhausted(f"重试次数耗尽（{self.retries}/{self.max_retries}）")
        if self.token_budget is not None and self.tokens >= self.token_budget:
            raise BudgetExhausted(f"token 预算耗尽（{self.tokens}/{self.token_budget}）")
        elapsed = time.monotonic() - self._started
        if elapsed >= self.task_timeout_s:
            raise BudgetExhausted(f"任务超时（{elapsed:.1f}s/{self.task_timeout_s:.0f}s）")

    def snapshot(self) -> dict[str, Any]:
        return {
            "iterations": self.iterations,
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "retries": self.retries,
            "tokens": self.tokens,
            "elapsed_s": round(time.monotonic() - self._started, 2),
            "limits": {
                "max_agent_iterations": self.max_agent_iterations,
                "max_model_calls": self.max_model_calls,
                "max_tool_calls": self.max_tool_calls,
                "max_retries": self.max_retries,
                "token_budget": self.token_budget,
                "task_timeout_s": self.task_timeout_s,
            },
        }


__all__ = ["RuntimeBudget", "BudgetExhausted"]
