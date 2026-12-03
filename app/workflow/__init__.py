"""PaperFlow 自动化工作流（阶段 5）。

对外入口按用途分三层：

- :func:`app.workflow.graph.build_workflow_graph` —— 编译好的 LangGraph 图；
- :mod:`app.workflow.run_workflow` —— 命令行驱动（含人工确认与断点续跑）；
- :func:`app.workflow.tools.build_workflow_tools` —— 供 Tool Calling Agent 调用的封装。

设计原则：**只编排，不重写**。搜索/下载/解析/分类各自的业务逻辑仍由
``app.discovery`` / ``app.download`` / ``app.analysis`` / ``app.classification``
中的服务承担，本包只负责把它们串起来、管状态、管失败隔离。
"""

from .config import (
    MODE_DOWNLOAD,
    MODE_FULL,
    MODE_LABELS,
    MODE_SEARCH,
    WorkflowConfig,
    WorkflowOptions,
)
from .state import STAGES, WorkflowState, initial_state

__all__ = [
    "STAGES",
    "MODE_DOWNLOAD",
    "MODE_FULL",
    "MODE_LABELS",
    "MODE_SEARCH",
    "WorkflowConfig",
    "WorkflowOptions",
    "WorkflowState",
    "initial_state",
]
