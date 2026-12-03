"""FastAPI 依赖：配置、服务单例、鉴权。"""

from __future__ import annotations

from fastapi import Header

from app.api.config import ApiSettings
from app.api.errors import ApiError, ErrorCode
from app.api.services.api_service import PaperFlowApi

#: 进程级单例（main.py 的 lifespan 赋值），全部请求共享
_api: PaperFlowApi | None = None
_settings: ApiSettings | None = None


def init_state(settings: ApiSettings) -> PaperFlowApi:
    """lifespan 启动时调用：构建单例并缓存。"""
    global _api, _settings
    _settings = settings
    _api = PaperFlowApi(settings)
    _api.initialize()
    return _api


def get_state() -> PaperFlowApi:
    if _api is None:
        raise RuntimeError("API 尚未初始化（lifespan 未执行）")
    return _api


def get_settings() -> ApiSettings:
    if _settings is None:
        raise RuntimeError("API 尚未初始化（lifespan 未执行）")
    return _settings


def get_model_service():
    """模型配置服务（与 API 单例同生命周期）。"""
    return get_state().model_configs


def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """可选鉴权：仅当配置了 PAPERFLOW_API_KEY 时校验。"""
    settings = get_settings()
    if settings.api_key and x_api_key != settings.api_key:
        raise ApiError(ErrorCode.AUTH_FAILED, "API Key 缺失或不正确（请求头 X-API-Key）")
