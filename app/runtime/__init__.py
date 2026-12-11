"""PaperFlow Agent Runtime：统一预算、trace 与执行门面。

设计原则（见 reports/AGENT_RUNTIME_MIGRATION_PLAN.md）：
- 不重写 ResearchService，而是把它提升为执行内核；
- 本包只提供运行生命周期、预算守卫与真实 trace；
- 所有模型调用仍走 app.llm.model_router，默认本地模型。
"""

from app.runtime.budget import RuntimeBudget, BudgetExhausted
from app.runtime.guard import ExecutionGuard
from app.runtime.runtime import AgentRuntime
from app.runtime.trace import TraceManager

__all__ = ["RuntimeBudget", "BudgetExhausted", "ExecutionGuard", "TraceManager", "AgentRuntime"]
