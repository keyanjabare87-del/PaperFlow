"""Execution Guard：预算、超时、取消与安全终止。

不重复实现取消机制——复用 TaskManager 传进来的 cancel_check。
预算耗尽抛 BudgetExhausted，由 Runtime 转成明确的终止状态，不伪装成功。
"""

from __future__ import annotations

from typing import Callable

from app.runtime.budget import BudgetExhausted, RuntimeBudget

CancelCheck = Callable[[], bool]


class ExecutionGuard:
    def __init__(self, budget: RuntimeBudget, cancel_check: CancelCheck | None = None) -> None:
        self.budget = budget
        self.cancel_check = cancel_check

    def before_iteration(self) -> None:
        if self.cancel_check and self.cancel_check():
            raise BudgetExhausted("用户取消")
        self.budget.check()
        self.budget.on_iteration()

    def before_model_call(self) -> None:
        if self.cancel_check and self.cancel_check():
            raise BudgetExhausted("用户取消")
        self.budget.check()

    def after_model_call(self, tokens: int | None = None) -> None:
        self.budget.on_model_call(tokens)

    def before_tool_call(self, *, retried: bool = False) -> None:
        if self.cancel_check and self.cancel_check():
            raise BudgetExhausted("用户取消")
        self.budget.check()
        self.budget.on_tool_call(retried=retried)


__all__ = ["ExecutionGuard", "CancelCheck"]
