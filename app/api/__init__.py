"""PaperFlow HTTP API（Phase 2）。

设计约束（见 PERFORMANCE_AUDIT.md / API_DESIGN.md）：

1. **本包不实现业务逻辑**：所有业务能力来自既有 Service
   （discovery/download/analysis/classification/library/assist/workflow），
   这里只做参数校验、任务编排与结果序列化。
2. **单进程常驻**：模型客户端与向量库句柄在进程启动时构建一次
   （冷启动 import 约 4–5.5s [实测]，子进程模式每请求都会重付）。
3. **长任务走 Job**：pipeline/analyze/download 提交后立即返回 task_id，
   状态持久化在独立 SQLite（``data/api/api_tasks.sqlite``，不改既有库结构）。

入口::

    python -m uvicorn app.api.main:app --host 127.0.0.1 --port 8600
    # 或
    python -m app.api.main
"""
