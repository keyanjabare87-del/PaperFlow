"""Provider 共用的 HTTP 工具（错误归一化 / 超时构造）。

三个 REST 适配器（OpenAI 兼容、Anthropic、Gemini）共用同一套错误映射，
避免"同一个 429 在三个文件里被解释成三种东西"。
"""

from __future__ import annotations

from typing import Any

import httpx

from app.llm.base import LLMError

#: 连接超时（秒）：建连阶段不该等太久
CONNECT_TIMEOUT = 10.0


def build_timeout(read_timeout: float) -> httpx.Timeout:
    """读超时按模型配置，连接/写入用固定上限。"""
    return httpx.Timeout(
        connect=min(CONNECT_TIMEOUT, read_timeout),
        read=read_timeout,
        write=min(30.0, read_timeout),
        pool=min(CONNECT_TIMEOUT, read_timeout),
    )


def build_client(read_timeout: float) -> httpx.Client:
    return httpx.Client(timeout=build_timeout(read_timeout), follow_redirects=False)


def _snippet(text: str, limit: int = 300) -> str:
    """截断上游响应体；上游错误信息可能很长，但**不含我方密钥**。"""
    return " ".join((text or "").split())[:limit]


def map_http_status(
    status: int,
    body: str,
    *,
    provider: str,
    model: str,
    config_id: str | None = None,
) -> LLMError:
    """HTTP 状态码 → 统一错误。"""
    if status in (401, 403):
        code, retryable = "AUTH_FAILED", False
    elif status == 404:
        code, retryable = "MODEL_NOT_FOUND", False
    elif status == 429:
        code, retryable = "RATE_LIMITED", True
    elif status in (408, 504):
        code, retryable = "TIMEOUT", True
    elif 400 <= status < 500:
        code, retryable = "BAD_REQUEST", False
    else:
        code, retryable = "UPSTREAM_ERROR", True
    return LLMError(
        f"{provider} 返回 HTTP {status}：{_snippet(body)}",
        code=code,  # type: ignore[arg-type]
        retryable=retryable,
        status=status,
        provider=provider,
        model=model,
        config_id=config_id,
    )


def map_transport_error(
    exc: Exception,
    *,
    provider: str,
    model: str,
    timeout_s: float,
    config_id: str | None = None,
) -> LLMError:
    """网络层异常 → 统一错误。"""
    if isinstance(exc, httpx.TimeoutException):
        return LLMError(
            f"{provider} 请求超时（{timeout_s:.0f}s）",
            code="TIMEOUT",
            retryable=True,
            provider=provider,
            model=model,
            config_id=config_id,
        )
    return LLMError(
        f"无法连接 {provider}：{type(exc).__name__}: {exc}",
        code="NETWORK_ERROR",
        retryable=True,
        provider=provider,
        model=model,
        config_id=config_id,
    )


def auth_headers(api_key: str) -> dict[str, str]:
    """仅用于请求头构造；**不得**写入日志或异常信息。"""
    return {"Authorization": f"Bearer {api_key}"}


def safe_json(response: httpx.Response) -> dict[str, Any]:
    """解析 JSON；失败抛 ``BAD_RESPONSE``，不把整个响应体塞进异常。"""
    try:
        payload = response.json()
    except ValueError as exc:
        raise LLMError(
            f"上游响应不是合法 JSON：{_snippet(response.text, 200)}", code="BAD_RESPONSE"
        ) from exc
    if not isinstance(payload, dict):
        raise LLMError("上游响应顶层不是 JSON 对象", code="BAD_RESPONSE")
    return payload


__all__ = [
    "auth_headers",
    "build_client",
    "build_timeout",
    "map_http_status",
    "map_transport_error",
    "safe_json",
]
