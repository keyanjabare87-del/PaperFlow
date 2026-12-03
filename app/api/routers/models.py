"""模型管理 API（``/api/v1/models``）。

职责：参数校验 + 调用 :class:`ModelConfigService` + 统一信封。
**不实现**任何加密、路由或 Provider 逻辑——那些在 ``app/models`` 与
``app/llm`` 中，Router 只做 HTTP 边界。

路由顺序：所有静态路径（``/providers``、``/effective``、``/tasks`` …）
必须声明在 ``/{config_id}`` 之前，否则会被动态段吞掉。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query

from app.api.dependencies import get_model_service, require_api_key
from app.api.errors import ApiError, ErrorCode, map_llm_error
from app.api.schemas_models import (
    DefaultModelRequest,
    ModelConfigCreate,
    ModelConfigUpdate,
    TaskBindingRequest,
)
from app.llm.base import LLMError
from app.models.service import ModelConfigError, ModelConfigService

router = APIRouter(
    prefix="/api/v1/models", tags=["models"], dependencies=[Depends(require_api_key)]
)


def _ok(data: Any, message: str = "") -> dict:
    return {"success": True, "data": data, "message": message}


def _raise(exc: LLMError) -> None:
    """把模型层错误转成统一 API 错误（配置类错误不伪装成 502）。"""
    if isinstance(exc, ModelConfigError):
        code = (
            ErrorCode.MODEL_CONFIG_NOT_FOUND
            if exc.code == "NOT_FOUND"
            else ErrorCode.MODEL_CONFIG_INVALID
        )
        raise ApiError(code, exc.message)
    raise map_llm_error(exc)


# ---------------------------- 静态路径（必须在 /{config_id} 之前） ---------------------------- #


@router.get("")
def list_models(
    kind: str | None = Query(default=None, pattern="^(chat|embedding)$"),
    enabled_only: bool = Query(default=False),
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    """列出模型配置（**只返回掩码提示，不返回密钥**）。"""
    try:
        return _ok(service.list_configs(kind=kind, enabled_only=enabled_only))
    except LLMError as exc:
        _raise(exc)


@router.get("/providers")
def list_providers() -> dict:
    """可选供应商目录（静态能力声明，不含任何凭证）。"""
    from app.llm.providers import list_providers as _catalog

    return _ok({"providers": _catalog()})


@router.get("/capabilities")
def capabilities(service: ModelConfigService = Depends(get_model_service)) -> dict:
    """供应商能力 + 任务类型目录。"""
    return _ok(service.capabilities())


@router.get("/effective")
def effective(service: ModelConfigService = Depends(get_model_service)) -> dict:
    """当前实际生效的模型（默认 + 任务绑定 + embedding）。"""
    try:
        return _ok(service.effective())
    except LLMError as exc:
        _raise(exc)


@router.get("/embedding")
def embedding_status() -> dict:
    """向量集合的 embedding 模型/维度状态（只读，不重建、不清库）。"""
    from app.rag.embedding_guard import describe

    try:
        return _ok(describe())
    except Exception as exc:  # noqa: BLE001 - 向量库不可用时给出可读原因
        raise ApiError(
            ErrorCode.SERVICE_UNAVAILABLE, f"无法读取向量集合状态：{type(exc).__name__}: {exc}"
        )


@router.post("/embedding/ensure-metadata")
def embedding_ensure_metadata() -> dict:
    """补齐集合元数据（模型名/维度）。幂等、非破坏，不清空向量。"""
    from app.rag.embedding_guard import describe, ensure_metadata

    try:
        metadata = ensure_metadata()
        return _ok({"metadata": metadata, "status": describe()}, "集合元数据已补齐")
    except Exception as exc:  # noqa: BLE001
        raise ApiError(
            ErrorCode.SERVICE_UNAVAILABLE, f"补齐集合元数据失败：{type(exc).__name__}: {exc}"
        )


@router.get("/usage")
def usage(limit: int = Query(default=50, ge=1, le=500)) -> dict:
    """模型调用概览（进程内账本 + 最近调用；拿不到 usage 的字段为 null）。"""
    from app.llm.usage import tracker

    summary = tracker.summary()
    return _ok({"totals": summary["totals"], "recent": tracker.recent(limit=limit)})


@router.get("/default")
def get_default(service: ModelConfigService = Depends(get_model_service)) -> dict:
    """当前默认模型。"""
    effective_view = service.effective()
    if effective_view["default"] is None:
        raise ApiError(ErrorCode.MODEL_CONFIG_NOT_FOUND, "尚未设置默认模型")
    return _ok(effective_view["default"])


@router.put("/default")
def set_default(
    request: DefaultModelRequest,
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    """设置默认模型（显式操作；不会自动切换到云端）。"""
    try:
        return _ok(service.set_default(request.config_id), "默认模型已更新")
    except LLMError as exc:
        _raise(exc)


@router.get("/tasks")
def get_task_bindings(service: ModelConfigService = Depends(get_model_service)) -> dict:
    """任务级模型绑定（含每个任务实际解析到的配置）。"""
    try:
        return _ok(service.get_bindings())
    except LLMError as exc:
        _raise(exc)


@router.put("/tasks/{task_type}")
def bind_task(
    task_type: str,
    request: TaskBindingRequest = Body(...),
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    """绑定/解绑任务模型；``config_id=null`` 表示回退到全局默认。"""
    try:
        return _ok(service.bind_task(task_type, request.config_id), "任务模型绑定已更新")
    except LLMError as exc:
        _raise(exc)


# ---------------------------- 创建 ---------------------------- #


@router.post("", status_code=201)
def create_model(
    request: ModelConfigCreate,
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    """新增模型配置。API Key 只在此请求体中出现一次，落库即加密。"""
    try:
        return _ok(service.create(request.to_payload()), "模型配置已创建")
    except LLMError as exc:
        _raise(exc)


# ---------------------------- 动态路径 ---------------------------- #


@router.get("/{config_id}")
def get_model(
    config_id: str,
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    try:
        return _ok(service.get_config(config_id))
    except LLMError as exc:
        _raise(exc)


@router.put("/{config_id}")
def update_model(
    config_id: str,
    request: ModelConfigUpdate,
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    """部分更新；不传 api_key 则保留旧凭证，传空串则清除。"""
    try:
        payload = request.to_payload()
        make_default = bool(payload.pop("make_default", False))
        data = service.update(config_id, payload)
        if make_default:
            data = service.set_default(config_id)
        return _ok(data, "模型配置已更新")
    except LLMError as exc:
        _raise(exc)


@router.delete("/{config_id}")
def delete_model(
    config_id: str,
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    """删除配置（连带清除密文）；默认模型与最后一个对话模型不可删除。"""
    try:
        return _ok(service.delete(config_id), "模型配置已删除")
    except LLMError as exc:
        _raise(exc)


@router.post("/{config_id}/test")
def test_model(
    config_id: str,
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    """连接测试：优先无生成额度的探测，必要时 1-token 兜底。"""
    try:
        return _ok(service.test_connection(config_id))
    except LLMError as exc:
        _raise(exc)


@router.post("/{config_id}/enable")
def enable_model(
    config_id: str,
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    try:
        return _ok(service.set_enabled(config_id, True), "模型已启用")
    except LLMError as exc:
        _raise(exc)


@router.post("/{config_id}/disable")
def disable_model(
    config_id: str,
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    try:
        return _ok(service.set_enabled(config_id, False), "模型已禁用")
    except LLMError as exc:
        _raise(exc)


@router.get("/{config_id}/usage")
def model_usage(
    config_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    service: ModelConfigService = Depends(get_model_service),
) -> dict:
    """单个配置的调用历史与 Token 用量（不含提示词/论文内容）。"""
    from app.llm.usage import tracker

    try:
        config = service.get_config(config_id)
    except LLMError as exc:
        _raise(exc)
    return _ok({"config_id": config_id, "model": config["model_name"], **tracker.config_usage(config_id, limit)})
