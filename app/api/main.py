"""FastAPI 应用入口。

启动::

    python -m uvicorn app.api.main:app --host 127.0.0.1 --port 8600
    # 等价：python -m app.api.main

文档：http://127.0.0.1:8600/docs
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.config import ApiSettings
from app.api.dependencies import get_settings, get_state, init_state, require_api_key
from app.api.errors import ErrorCode, install_exception_handlers, map_ollama_error
from app.api.logging_setup import configure_logging, get_logger
from app.api.routers import (
    agent,
    analysis,
    ccf,
    imports,
    memory,
    models,
    papers,
    qa,
    reports,
    research,
    runtime,
    sci,
    search,
    tasks,
)

logger = get_logger()


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = ApiSettings.from_env()
    configure_logging(settings.log_level)
    logger.info("PaperFlow API 启动：%s", settings.describe())
    if not settings.api_key and settings.host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "安全提示：API 绑定在非回环地址 %s 且未设置 PAPERFLOW_API_KEY——"
            "任何能访问该端口的人都可调用全部接口。请设置 API Key 或改绑 127.0.0.1。",
            settings.host,
        )
    state = init_state(settings)
    logger.info(
        "服务单例就绪：registry=%s papers, task_db=%s",
        len(state.registry.list_papers()),
        settings.task_db,
    )
    # 研究 Agent：进程重启后 running 会话的执行线程已消失，统一降级为 paused，
    # 等用户确认后再续跑（不自动执行副作用）。
    try:
        from app.api.routers import research as research_router

        recovery = research_router.get_research_service().recover_interrupted(auto_resume=False)
        if recovery["paused"]:
            logger.info("研究 Agent：%s 个中断会话已标记为 paused，等待用户恢复", recovery["paused"])
    except Exception as exc:  # noqa: BLE001 - 恢复失败不能阻止服务启动
        logger.warning("研究 Agent 中断恢复失败：%s", exc)
    try:
        yield
    finally:
        state.shutdown()
        logger.info("PaperFlow API 已关闭")


def create_app() -> FastAPI:
    app = FastAPI(
        title="PaperFlow API",
        version="0.1.0",
        description=(
            "PaperFlow 学术论文流水线的统一业务接口（Phase 2）。\n\n"
            "- 检索/文献库/问答为同步接口；下载/流水线/分析为异步任务（task_id 轮询）。\n"
            "- 所有业务能力复用既有 Service（搜索/下载/解析/分类/LangGraph 工作流/RAG）。\n"
            "- 鉴权：配置 `PAPERFLOW_API_KEY` 后，除 /healthz 外均需请求头 `X-API-Key`。"
        ),
        lifespan=lifespan,
    )
    install_exception_handlers(app)

    @app.middleware("http")
    async def _task_id_middleware(request, call_next):  # noqa: ANN001, ANN201
        import time as _time

        from app.api.observability import log_event
        from app.llm.usage import new_request_id, current_task_id

        # 安全（Phase 8）：限制 JSON 请求体大小（2MB），防止超大 payload 打爆内存
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > 2 * 1024 * 1024:
            from fastapi.responses import JSONResponse

            from app.api.errors import fail

            return JSONResponse(status_code=413, content=fail("PAYLOAD_TOO_LARGE", "请求体超过 2MB 限制"))

        request_id = new_request_id()
        token = current_task_id.set(request_id)
        started = _time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:
            log_event(
                "http.request",
                request_id=request_id,
                module="FastAPI",
                operation=f"{request.method} {request.url.path}",
                status="error",
                error=type(exc).__name__,
                duration_s=round(_time.perf_counter() - started, 3),
            )
            current_task_id.reset(token)
            raise
        duration = round(_time.perf_counter() - started, 3)
        # 只记路径/方法/状态/耗时；不记查询串与请求体（避免用户内容进日志）
        log_event(
            "http.request",
            request_id=request_id,
            module="FastAPI",
            operation=f"{request.method} {request.url.path}",
            status=str(response.status_code),
            duration_s=duration,
        )
        response.headers["X-Request-ID"] = request_id
        current_task_id.reset(token)
        return response

    app.include_router(search.router)
    app.include_router(papers.router)
    app.include_router(tasks.router)
    app.include_router(analysis.router)
    app.include_router(reports.router)
    app.include_router(qa.router)
    app.include_router(models.router)
    app.include_router(ccf.router)
    app.include_router(sci.router)
    app.include_router(imports.router)
    app.include_router(agent.router)
    app.include_router(research.router)
    app.include_router(runtime.router)
    app.include_router(memory.router)

    @app.get("/api/v1/health", tags=["system"])
    def health() -> dict:
        """健康检查（无需鉴权）：Ollama 可用性 + 默认模型 + 任务统计。"""
        state = get_state()
        settings = get_settings()
        from app.llm.client import OllamaClient
        from app.llm.model_router import get_model_router

        ollama_ok = OllamaClient().is_available(timeout=3.0)
        running = [t for t in state.task_manager.list() if t["status"] == "running"]
        try:
            model_view = get_model_router().describe()
        except Exception:
            model_view = {"default": None, "tasks": {}}
        default = model_view.get("default") or {}
        default_provider = default.get("provider") or "ollama"
        # 默认模型是云端时，Ollama 离线不影响服务可用性判断
        healthy = ollama_ok or default_provider != "ollama"

        # 向量库探活：index_status 只是 SQLite 里的乐观标记，向量库打不开时
        # 它仍然显示 "indexed"，问答/语义检索却全部失败。必须真读一次。
        vector_state: dict[str, Any] = {"status": "unknown", "count": None, "path": ""}
        try:
            from app.core.paths import CHROMA_DIR
            from app.rag.vector_store import get_vector_store

            store = get_vector_store(ensure_metadata=False)
            vector_state = {
                "status": "ok",
                "count": int(store._collection.count()),
                "path": str(CHROMA_DIR),
            }
        except Exception as exc:  # noqa: BLE001 - 健康检查不能自己抛异常
            vector_state = {
                "status": "error",
                "count": None,
                "path": "",
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            }
            healthy = False

        data = {
            "status": "ok" if healthy else "degraded",
            "ollama": "up" if ollama_ok else "down",
            "ollama_hint": None if ollama_ok else "Ollama 未响应；本地模型相关功能将失败",
            "vector_store": vector_state,
            "vector_hint": (
                None
                if vector_state.get("status") == "ok"
                else "向量库不可用：问答与语义检索会失败；检查路径/重建索引"
            ),
            "models": {
                "local_first": True,
                "cloud_auto_switch": False,
                "default": {
                    "config_id": default.get("id"),
                    "provider": default_provider,
                    "model": default.get("model_name"),
                },
            },
            "tasks": {"running": len(running)},
            "config": settings.describe(),
        }
        return {"success": True, "data": data, "message": ""}

    @app.get("/api/v1/dashboard", tags=["system"], dependencies=[Depends(require_api_key)])
    def dashboard() -> dict:
        """Dashboard 聚合数据（论文/索引/任务/模型/用量），全部来自真实存储。"""
        return {"success": True, "data": get_state().dashboard(), "message": ""}

    @app.get("/api/v1/usage/summary", tags=["system"], dependencies=[Depends(require_api_key)])
    def usage_summary(
        task_id: str | None = None,
        limit: int = 20,
    ) -> dict:
        """推理用量统计（本地模型不伪造货币成本，estimated_cost 恒为 null）。

        - 不带 task_id：全进程汇总（模型维度拆分 + 最近任务分布）；
        - 带 task_id：单个任务的聚合（调用次数 / token / 秒数 / 缓存命中）。
        """
        from app.llm.usage import tracker

        state = get_state()
        data = {
            "task": state.task_manager.store.get(task_id) and tracker.task_usage(task_id) or None,
            "totals": tracker.summary(limit=limit),
            "router": __import__("app.llm.router", fromlist=["get_router"]).get_router().describe(),
        }
        return {"success": True, "data": data, "message": ""}

    @app.get("/api/v1/llm/preflight", tags=["system"], dependencies=[Depends(require_api_key)])
    def llm_preflight() -> dict:
        """预检一次真实的小请求（num_predict=1），验证默认模型可推理。

        用于排查『模型未拉取/显存不足/云端 Key 失效』类问题：
        - 404 → MODEL_LOAD_FAILED（模型未拉取）
        - 401/403 → MODEL_AUTH_FAILED
        - 5xx → MODEL_INFERENCE_FAILED
        - 连接失败 → SERVICE_UNAVAILABLE
        """
        from app.api.errors import map_llm_error
        from app.llm.base import LLMError
        from app.llm.model_router import get_model_router

        try:
            client = get_model_router().client_for("qa")
            client.generate(
                "ping", num_predict=1, think=False, temperature=0.0, timeout=30
            )
        except LLMError as exc:
            raise map_llm_error(exc) from exc
        except Exception as exc:  # noqa: BLE001 - 统一映射
            raise map_llm_error(exc) from exc
        return {"success": True, "data": {"llm": "ok"}, "message": ""}

    # 本地管理台（静态单页，直接调本 API）。
    # 放在最后挂载，避免与 /api/v1/* 路由前缀冲突。
    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.is_dir():
        app.mount(
            "/admin",
            StaticFiles(directory=str(static_dir), html=True),
            name="admin",
        )

    # React 生产构建（frontend/dist）由 FastAPI 同源提供：
    # 部署时只需一个进程，不需要额外的 Nginx；/api 前缀仍由上面的路由处理。
    dist_dir = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    assets_dir = dist_dir / "assets"
    if dist_dir.is_dir():
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        from fastapi.responses import FileResponse
        from fastapi import HTTPException

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa_fallback(full_path: str):  # noqa: ANN202
            """SPA 路由兜底：静态文件存在就返回文件，否则回 index.html。

            - `/api/*`、`/admin/*`、`/docs`、`/openapi.json` 已有路由，不会走到这里；
              仍显式拒绝 `/api` 前缀，避免把拼错的接口返回成 HTML（那会让调试更痛苦）。
            - 目录穿越（`..`）直接 404，不做任何文件系统猜测。
            """
            if full_path.startswith(("api/", "admin/")) or full_path in ("api", "admin"):
                raise HTTPException(status_code=404, detail="Not Found")
            if ".." in Path(full_path).parts:
                raise HTTPException(status_code=404, detail="Not Found")
            target = (dist_dir / full_path).resolve()
            if full_path and target.is_file() and dist_dir.resolve() in target.parents:
                return FileResponse(target)
            return FileResponse(dist_dir / "index.html")

    return app


app = create_app()

if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    settings = ApiSettings.from_env()
    configure_logging(settings.log_level)
    uvicorn.run(
        "app.api.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )
