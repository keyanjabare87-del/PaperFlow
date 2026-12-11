"""统一错误模型与响应封装。

所有响应都是同一个信封（前端/调用方只需要看 ``success``）::

    成功: {"success": true,  "data": {...}, "message": "..."}
    失败: {"success": false, "error_code": "...", "message": "...", "details": {...}}
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


class ErrorCode:
    """稳定的错误码（前端按 code 分支，不要按 message 文本）。"""

    INVALID_PARAM = "INVALID_PARAM"
    CONFIRM_REQUIRED = "CONFIRM_REQUIRED"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    NOT_FOUND = "NOT_FOUND"
    PAPER_NOT_FOUND = "PAPER_NOT_FOUND"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    MODEL_LOAD_FAILED = "MODEL_LOAD_FAILED"
    MODEL_INFERENCE_FAILED = "MODEL_INFERENCE_FAILED"
    MODEL_CONFIG_INVALID = "MODEL_CONFIG_INVALID"
    MODEL_CONFIG_NOT_FOUND = "MODEL_CONFIG_NOT_FOUND"
    MODEL_AUTH_FAILED = "MODEL_AUTH_FAILED"
    MODEL_RATE_LIMITED = "MODEL_RATE_LIMITED"
    MODEL_TIMEOUT = "MODEL_TIMEOUT"
    MODEL_CAPABILITY_UNSUPPORTED = "MODEL_CAPABILITY_UNSUPPORTED"
    EMBEDDING_MISMATCH = "EMBEDDING_MISMATCH"
    SEARCH_SOURCE_FAILED = "SEARCH_SOURCE_FAILED"
    SEARCH_TIMEOUT = "SEARCH_TIMEOUT"
    DOWNLOAD_FAILED = "DOWNLOAD_FAILED"
    PDF_PARSE_FAILED = "PDF_PARSE_FAILED"
    ANALYSIS_FAILED = "ANALYSIS_FAILED"
    INDEX_FAILED = "INDEX_FAILED"
    VECTOR_STORE_ERROR = "VECTOR_STORE_ERROR"
    CCF_FILTER_REJECTED = "CCF_FILTER_REJECTED"
    TASK_NOT_CANCELLABLE = "TASK_NOT_CANCELLABLE"
    TASK_NOT_RESUMABLE = "TASK_NOT_RESUMABLE"
    TASK_QUEUE_FULL = "TASK_QUEUE_FULL"
    AUTH_FAILED = "AUTH_FAILED"
    AGENT_FAILED = "AGENT_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


#: 错误码 → 默认 HTTP 状态码
STATUS_BY_CODE: dict[str, int] = {
    ErrorCode.INVALID_PARAM: 422,
    ErrorCode.CONFIRM_REQUIRED: 422,
    ErrorCode.PAYLOAD_TOO_LARGE: 413,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.PAPER_NOT_FOUND: 404,
    ErrorCode.TASK_NOT_FOUND: 404,
    ErrorCode.SERVICE_UNAVAILABLE: 503,
    ErrorCode.MODEL_LOAD_FAILED: 503,
    ErrorCode.MODEL_INFERENCE_FAILED: 502,
    ErrorCode.MODEL_CONFIG_INVALID: 422,
    ErrorCode.MODEL_CONFIG_NOT_FOUND: 404,
    ErrorCode.MODEL_AUTH_FAILED: 502,
    ErrorCode.MODEL_RATE_LIMITED: 429,
    ErrorCode.MODEL_TIMEOUT: 504,
    ErrorCode.MODEL_CAPABILITY_UNSUPPORTED: 422,
    ErrorCode.EMBEDDING_MISMATCH: 409,
    ErrorCode.SEARCH_SOURCE_FAILED: 502,
    ErrorCode.SEARCH_TIMEOUT: 504,
    ErrorCode.DOWNLOAD_FAILED: 502,
    ErrorCode.PDF_PARSE_FAILED: 502,
    ErrorCode.ANALYSIS_FAILED: 502,
    ErrorCode.INDEX_FAILED: 502,
    ErrorCode.VECTOR_STORE_ERROR: 502,
    ErrorCode.CCF_FILTER_REJECTED: 422,
    ErrorCode.TASK_NOT_CANCELLABLE: 409,
    ErrorCode.TASK_NOT_RESUMABLE: 409,
    ErrorCode.TASK_QUEUE_FULL: 429,
    ErrorCode.AUTH_FAILED: 401,
    ErrorCode.AGENT_FAILED: 500,
    ErrorCode.INTERNAL_ERROR: 500,
}


class ApiError(Exception):
    """业务异常：Router/Service 抛出，由全局 handler 转成统一信封。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.status = status or STATUS_BY_CODE.get(code, 500)


def ok(data: Any = None, message: str = "") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


def fail(code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"success": False, "error_code": code, "message": message, "details": details or {}}


def error_response(error: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status,
        content=fail(error.code, error.message, error.details),
    )


def map_ollama_error(exc: Any) -> ApiError:
    """把 ``app.llm.client.OllamaError`` 映射为语义化错误。

    Ollama 服务端的语义：
    - 连接失败/超时   → 服务不可用（503）
    - HTTP 404        → 模型不存在（加载失败，503）
    - HTTP 5xx        → 推理失败（502）
    """
    status = getattr(exc, "status", None)
    message = str(getattr(exc, "message", None) or exc)
    if status is None:
        return ApiError(ErrorCode.SERVICE_UNAVAILABLE, f"无法连接 Ollama：{message}")
    if status == 404:
        return ApiError(ErrorCode.MODEL_LOAD_FAILED, f"模型不可用（可能未拉取）：{message}")
    if status >= 500:
        return ApiError(ErrorCode.MODEL_INFERENCE_FAILED, f"模型推理失败：{message}")
    return ApiError(ErrorCode.MODEL_INFERENCE_FAILED, f"模型调用失败：{message}")


def map_llm_error(exc: Any) -> ApiError:
    """统一模型层错误 → 语义化 API 错误。

    ``LLMError.code`` 已经归一化，这里只做"错误码 → API 错误码/HTTP 状态"映射，
    不再解析错误文本。details 只包含 provider/model/config_id 等定位信息，
    **不包含提示词、论文内容或密钥**。
    """
    code = str(getattr(exc, "code", "") or "UPSTREAM_ERROR")
    message = str(getattr(exc, "message", None) or exc)
    mapping = {
        "AUTH_FAILED": (ErrorCode.MODEL_AUTH_FAILED, "模型认证失败（请检查 API Key）"),
        "RATE_LIMITED": (ErrorCode.MODEL_RATE_LIMITED, "模型服务限流，请稍后重试"),
        "MODEL_NOT_FOUND": (ErrorCode.MODEL_LOAD_FAILED, "模型不存在或未加载"),
        "TIMEOUT": (ErrorCode.MODEL_TIMEOUT, "模型调用超时"),
        "CONFIG_ERROR": (ErrorCode.MODEL_CONFIG_INVALID, "模型配置不合法"),
        "CAPABILITY_UNSUPPORTED": (
            ErrorCode.MODEL_CAPABILITY_UNSUPPORTED,
            "当前模型不支持该能力",
        ),
        "BAD_REQUEST": (ErrorCode.MODEL_INFERENCE_FAILED, "模型请求参数被上游拒绝"),
        "BAD_RESPONSE": (ErrorCode.MODEL_INFERENCE_FAILED, "模型返回内容无法解析"),
        "NETWORK_ERROR": (ErrorCode.SERVICE_UNAVAILABLE, "无法连接模型服务"),
        "CANCELLED": (ErrorCode.MODEL_INFERENCE_FAILED, "模型调用已取消"),
    }
    error_code, prefix = mapping.get(code, (ErrorCode.MODEL_INFERENCE_FAILED, "模型调用失败"))
    return ApiError(
        error_code,
        f"{prefix}：{message}",
        details={
            "llm_code": code,
            "provider": getattr(exc, "provider", ""),
            "model": getattr(exc, "model", ""),
            "config_id": getattr(exc, "config_id", None),
            "upstream_status": getattr(exc, "status", None),
            "retryable": bool(getattr(exc, "retryable", False)),
        },
    )


#: 这些字段出现在校验错误里时，必须抹掉 input（防止 API Key 回显到前端/日志）
_SENSITIVE_FIELDS = {"api_key", "secret", "password", "token", "authorization", "x-api-key"}


def redact_validation_errors(errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """移除校验错误中的敏感输入值。

    Pydantic 的 ``errors()`` 默认带 ``input`` 字段。如果请求体里的 ``api_key``
    类型不合法，原始值会被原样回显——这是真实的密钥泄漏路径，必须拦截。
    """
    cleaned: list[dict[str, Any]] = []
    for item in errors:
        entry = dict(item)
        loc = [str(part).lower() for part in (entry.get("loc") or ())]
        if any(part in _SENSITIVE_FIELDS for part in loc):
            entry["input"] = "***"
            entry.pop("ctx", None)
        cleaned.append(entry)
    return cleaned


def install_exception_handlers(app: Any) -> None:
    """注册全局异常 → 统一信封。"""

    @app.exception_handler(ApiError)
    async def _api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=fail(
                ErrorCode.INVALID_PARAM,
                "请求参数校验失败",
                {"errors": redact_validation_errors(exc.errors())[:20]},
            ),
        )

    @app.exception_handler(Exception)
    async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        # 未预期异常：记录日志，但对外只暴露内部错误码（不泄漏堆栈）
        import logging

        logging.getLogger("paperflow.api").exception(
            "未处理异常 %s %s: %s", request.method, request.url.path, exc
        )
        return JSONResponse(
            status_code=500,
            content=fail(ErrorCode.INTERNAL_ERROR, f"内部错误：{type(exc).__name__}"),
        )
