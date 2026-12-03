"""统一任务管理器：提交 / 进度 / 取消 / 查询 / 恢复。

状态机（对齐需求）::

    pending ──▶ running ──▶ completed
                  │   └──▶ failed
                  └──────▶ cancelled（仅 pending 可直接取消；
                            download 任务在论文间隙支持协作式取消）

中断恢复设计
------------
- ``pipeline`` 任务把 LangGraph ``thread_id`` 设为 task_id，并启用 ``SqliteSaver``
  checkpoint。进程崩溃/重启后任务被标为 failed（``resumable=True``），
  ``POST /tasks/{id}/resume`` 会用**同一个 thread_id** 以 ``initial=None`` 继续
  invoke，LangGraph 从上一个 checkpoint 接着跑——这是既有断点机制的直接复用。
- ``download`` / ``analyze`` 任务代价低（≤3 分钟），不做断点恢复，失败重提交即可。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

from app.api.errors import ApiError, ErrorCode
from app.api.observability import log_event, summarize_result
from app.api.task_store import TaskStore, _stable_params

logger = logging.getLogger("paperflow.api.tasks")


class TaskCancelled(RuntimeError):
    """协作式取消：在阶段边界主动中止（不是执行失败）。"""


class TaskContext:
    """传给任务执行函数的句柄：更新进度 + 查询取消标志。"""

    def __init__(self, task_id: str, kind: str, params: dict[str, Any], store: TaskStore, cancel_event: threading.Event) -> None:
        self.task_id = task_id
        self.kind = kind
        self.params = params
        self._store = store
        self._cancel_event = cancel_event

    def emit(self, message: str, *, stage: str | None = None) -> None:
        """记录一行进度；``stage`` 同时更新 current_stage。"""
        self._store.update(
            self.task_id,
            stage=stage,
            message=message,
            append_progress=message,
        )
        logger.info("task=%s [%s] %s", self.task_id, stage or "-", message)

    def cancel_requested(self) -> bool:
        return self._cancel_event.is_set()


class TaskManager:
    """任务注册与执行（进程内线程池 + SQLite 持久化）。"""

    def __init__(self, store: TaskStore, *, max_workers: int = 2, queue_max: int = 20) -> None:
        self.store = store
        self.max_workers = max_workers
        self.queue_max = queue_max
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="paperflow-task")
        self._futures: dict[str, Future] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    # ---------------------------- 提交 ---------------------------- #

    def submit(
        self,
        kind: str,
        params: dict[str, Any],
        runner: Callable[[TaskContext], dict[str, Any]],
        *,
        task_id: str | None = None,
        thread_id: str | None = None,
        resume_of: str | None = None,
        idempotency_key: str | None = None,
        dedupe_window_s: int = 60,
    ) -> dict[str, Any]:
        """创建任务并投入执行。队列已满时抛 TASK_QUEUE_FULL（429）。

        Phase 6（防重复提交）：
        - 显式 ``Idempotency-Key``：同键直接返回原任务（`duplicate=true`）；
        - 未带键时：同类型+同参数且仍在时间窗（默认 60s）内的 pending/running
          任务视为双击重复，返回原任务。
        """
        if idempotency_key:
            existing_id = self.store.idem_get(idempotency_key)
            if existing_id:
                row = self.store.get(existing_id)
                if row is not None:
                    row = {**row, "duplicate": True}
                    logger.info("idempotency hit: key=%s -> %s", idempotency_key, existing_id)
                    return row
        with self._lock:
            # 幂等键二次检查：并发提交时两个线程可能都在锁外查到"不存在"，
            # 只在锁内再查一次才能保证同一个 Key 只创建一个任务。
            if idempotency_key:
                existing_id = self.store.idem_get(idempotency_key)
                if existing_id:
                    row = self.store.get(existing_id)
                    if row is not None:
                        logger.info(
                            "idempotency hit (in-lock): key=%s -> %s", idempotency_key, existing_id
                        )
                        return {**row, "duplicate": True}
            counts = self.store.counts()
            inflight = int(counts.get("pending", 0)) + int(counts.get("running", 0))
            if inflight >= self.queue_max:
                raise ApiError(
                    ErrorCode.TASK_QUEUE_FULL,
                    f"等待中的任务已达上限（{self.queue_max}），请稍后重试",
                    details={"inflight": inflight},
                )
            task_id = task_id or f"task-{uuid.uuid4().hex[:12]}"
            # pipeline 任务把 LangGraph thread_id 固定为 task_id，
            # 崩溃/中断后凭它从 checkpoint 恢复
            if kind == "pipeline" and not thread_id:
                thread_id = task_id
            if not resume_of and not idempotency_key:
                duplicate_id = self.store.find_recent_duplicate(
                    kind, _stable_params(params), dedupe_window_s
                )
                if duplicate_id:
                    row = {**self.store.get(duplicate_id), "duplicate": True}
                    logger.info("duplicate submit merged: kind=%s -> %s", kind, duplicate_id)
                    return row
            row = self.store.create(
                task_id,
                kind,
                params,
                thread_id=thread_id,
                resume_of=resume_of,
                resumable=(kind == "pipeline"),
            )
            if idempotency_key:
                self.store.idem_put(idempotency_key, task_id)
            cancel_event = threading.Event()
            self._cancel_events[task_id] = cancel_event
            self._futures[task_id] = self._executor.submit(self._run, task_id, kind, params, runner, cancel_event)
        logger.info("task submitted: %s kind=%s", task_id, kind)
        return row

    def _run(
        self,
        task_id: str,
        kind: str,
        params: dict[str, Any],
        runner: Callable[[TaskContext], dict[str, Any]],
        cancel_event: threading.Event,
    ) -> None:
        from app.core.resources import snapshot
        from app.llm.usage import current_task_id, tracker

        ctx = TaskContext(task_id, kind, params, self.store, cancel_event)
        # 用量归集：本线程内所有 Ollama 调用记到该 task 名下
        task_token = current_task_id.set(task_id)
        resources_start = snapshot()
        run_started = time.time()
        self.store.mark_started(task_id)
        log_event(
            "task.started",
            task_id=task_id,
            task_type=kind,
            status="running",
            module="TaskManager",
            operation="run",
            params_keys=sorted(params.keys()),
        )
        try:
            result = runner(ctx)
            usage = tracker.task_usage(task_id)
            usage["resources_start"] = resources_start
            usage["resources_end"] = snapshot()
            if cancel_event.is_set():
                # 协作式取消：结果保留供排查，但状态标记为 cancelled
                result["usage"] = usage
                self.store.mark_finished(
                    task_id,
                    status="cancelled",
                    message="任务已被取消（部分结果保留在 result 中）",
                    result=result,
                    result_summary=summarize_result(kind, result),
                )
            else:
                result["usage"] = usage
                self.store.mark_finished(
                    task_id,
                    status="completed",
                    message="任务完成",
                    result=result,
                    result_summary=summarize_result(kind, result),
                )
            log_event(
                "task.cancelled" if cancel_event.is_set() else "task.completed",
                task_id=task_id,
                task_type=kind,
                status="cancelled" if cancel_event.is_set() else "completed",
                module="TaskManager",
                operation="run",
                duration_s=round(time.time() - run_started, 3),
            )
        except TaskCancelled as exc:
            # 协作式取消：明确标记 cancelled，绝不伪装成 completed 或 failed
            self.store.mark_finished(
                task_id,
                status="cancelled",
                message=str(exc) or "任务已取消",
                result={"usage": tracker.task_usage(task_id)},
                result_summary={"cancelled": True},
            )
            log_event(
                "task.cancelled",
                task_id=task_id,
                task_type=kind,
                status="cancelled",
                module="TaskManager",
                operation="run",
                duration_s=round(time.time() - run_started, 3),
            )
        except ApiError as exc:
            self.store.mark_finished(
                task_id,
                status="failed",
                message=exc.message,
                result={"usage": tracker.task_usage(task_id)},
                errors=[{"code": exc.code, "message": exc.message, **exc.details}],
                result_summary={"error_code": exc.code},
            )
            log_event(
                "task.failed",
                task_id=task_id,
                task_type=kind,
                status="failed",
                module="TaskManager",
                operation="run",
                error=exc.code,
                error_message=exc.message[:200],
                duration_s=round(time.time() - run_started, 3),
            )
        except Exception as exc:  # 未预期异常：完整记录，不让线程静默死亡
            logger.exception("task=%s 执行异常", task_id)
            self.store.mark_finished(
                task_id,
                status="failed",
                message=f"{type(exc).__name__}: {exc}"[:500],
                result={"usage": tracker.task_usage(task_id)},
                errors=[{"code": ErrorCode.INTERNAL_ERROR, "message": str(exc)[:500]}],
                result_summary={"error_code": ErrorCode.INTERNAL_ERROR},
            )
            log_event(
                "task.failed",
                task_id=task_id,
                task_type=kind,
                status="failed",
                module="TaskManager",
                operation="run",
                error=type(exc).__name__,
                error_message=str(exc)[:200],
                duration_s=round(time.time() - run_started, 3),
            )
        finally:
            current_task_id.reset(task_token)
            with self._lock:
                self._futures.pop(task_id, None)
                self._cancel_events.pop(task_id, None)

    # ---------------------------- 查询 / 取消 / 恢复 ---------------------------- #

    def get(self, task_id: str) -> dict[str, Any]:
        row = self.store.get(task_id)
        if row is None:
            raise ApiError(ErrorCode.TASK_NOT_FOUND, f"任务不存在：{task_id}")
        return row

    def list(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list(status=status, limit=limit)

    def counts(self) -> dict[str, int]:
        return self.store.counts()

    def cancel(self, task_id: str) -> dict[str, Any]:
        row = self.get(task_id)
        status = row["status"]
        if status in ("completed", "failed", "cancelled"):
            raise ApiError(ErrorCode.TASK_NOT_CANCELLABLE, f"任务已结束（{status}），无需取消")
        if status == "pending":
            future = self._futures.get(task_id)
            if future is not None and future.cancel():
                self.store.update(
                    task_id,
                    status="cancelled",
                    message="任务在开始执行前被取消",
                )
                return self.get(task_id)
            # future 已开始 → 走运行中分支
        kind = row["kind"]
        cancel_event = self._cancel_events.get(task_id)
        if kind in ("download", "pipeline") and cancel_event is not None:
            cancel_event.set()
            message = (
                "已发出取消请求：当前论文完成后停止，剩余论文不再下载"
                if kind == "download"
                else "已发出取消请求：当前阶段结束后停止；已完成的阶段保留在 checkpoint，可 resume"
            )
            self.store.update(task_id, message=message)
            return self.get(task_id)
        raise ApiError(
            ErrorCode.TASK_NOT_CANCELLABLE,
            "该任务类型暂不支持运行中取消"
            + ("（pipeline 可在失败/中断后调用 resume 恢复）" if row.get("resumable") else ""),
        )

    def resume(self, task_id: str, runner_factory: Callable[[dict[str, Any]], Callable[[TaskContext], dict[str, Any]]]) -> dict[str, Any]:
        """从 checkpoint 恢复 pipeline 任务。

        Args:
            runner_factory: 接收原任务行，返回新的执行函数（由 API 层提供，
                因为恢复需要重建 services/graph，任务管理器不依赖业务）。
        """
        row = self.get(task_id)
        if row["kind"] != "pipeline" or not row.get("thread_id"):
            raise ApiError(ErrorCode.TASK_NOT_RESUMABLE, "只有 pipeline 任务支持断点恢复")
        if row["status"] not in ("failed", "cancelled"):
            raise ApiError(ErrorCode.TASK_NOT_RESUMABLE, f"任务当前状态为 {row['status']}，无需恢复")
        return self.submit(
            kind="pipeline",
            params={**row["params"], "resume_of": task_id},
            runner=runner_factory(row),
            thread_id=row["thread_id"],
            resume_of=task_id,
        )

    def recover_interrupted(self) -> int:
        """进程启动时调用：把上次遗留的 pending/running 标记为 failed。"""
        count = self.store.mark_interrupted_on_startup()
        if count:
            logger.warning("已把 %d 个中断任务标记为 failed（pipeline 可 resume）", count)
        return count

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
