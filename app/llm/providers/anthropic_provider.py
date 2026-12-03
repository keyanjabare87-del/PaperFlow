"""Anthropic Claude 适配器（Messages API）。

与 OpenAI 协议的关键差异（按官方文档）
--------------------------------------
- 端点：``POST {base_url}/v1/messages``
- 鉴权：``x-api-key`` + ``anthropic-version``（不是 Bearer）
- ``max_tokens`` **必填**
- 系统提示是顶层 ``system`` 字段，不能放在 ``messages`` 里
- 响应：``content`` 是内容块数组，需要拼接 text 块
- 无 ``response_format``：JSON 输出只能靠提示词约束（能力声明为 ``prompt_json``）
- 用量：``usage.input_tokens`` / ``usage.output_tokens``
"""

from __future__ import annotations

import json
from typing import Any, Iterator

import httpx

from app.llm.base import BaseProvider, LLMError, ModelResponse, ProviderCapabilities
from app.llm.providers._http import (
    build_client,
    map_http_status,
    map_transport_error,
    safe_json,
)

_JSON_INSTRUCTION = (
    "\n\n只输出一个合法的 JSON 对象，不要输出解释、不要使用 Markdown 代码块。"
)


class AnthropicProvider(BaseProvider):
    """Claude Messages API 实现。"""

    provider = "anthropic"
    #: Messages API 要求 max_tokens，缺省给一个保守值
    DEFAULT_MAX_TOKENS = 2560

    def __init__(
        self,
        model: str,
        *,
        base_url: str = "https://api.anthropic.com",
        api_key: str = "",
        api_version: str = "2023-06-01",
        config_id: str | None = None,
        timeout: float = 120.0,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> None:
        super().__init__(
            model,
            config_id=config_id,
            timeout=timeout,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        self.base_url = (base_url or "https://api.anthropic.com").rstrip("/")
        self.api_version = api_version or "2023-06-01"
        self._api_key = api_key
        self._client = build_client(timeout)
        self.last_health_note = ""

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            chat=True,
            streaming=True,
            structured_output="prompt_json",
            tool_calling=True,  # Messages API 原生支持 tools（本项目未使用）
            token_usage=True,
            notes=(
                "无 response_format，JSON 仅靠提示词约束",
                "max_tokens 必填",
            ),
        )

    def _headers(self) -> dict[str, str]:
        return {
            "content-type": "application/json",
            "x-api-key": self._api_key,
            "anthropic-version": self.api_version,
        }

    @staticmethod
    def _split_system(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        """把 system 消息抽到顶层字段，其余保持 user/assistant 顺序。"""
        system_parts: list[str] = []
        rest: list[dict[str, Any]] = []
        for item in messages:
            role = str(item.get("role") or "user")
            content = item.get("content")
            if role == "system":
                if isinstance(content, str) and content.strip():
                    system_parts.append(content)
                continue
            rest.append({"role": "assistant" if role == "assistant" else "user", "content": content})
        return "\n\n".join(system_parts), rest

    def _payload(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool,
        max_tokens: int | None,
        temperature: float | None,
        stream: bool = False,
    ) -> dict[str, Any]:
        system, rest = self._split_system(messages)
        if json_mode:
            system = (system + _JSON_INSTRUCTION).strip()
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": int(max_tokens or self.max_tokens or self.DEFAULT_MAX_TOKENS),
            "messages": rest or [{"role": "user", "content": " "}],
            "temperature": self.temperature if temperature is None else temperature,
            "stream": stream,
        }
        if system:
            payload["system"] = system
        return payload

    def chat_detail(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool = False,
        think: bool | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout: float | None = None,
    ) -> ModelResponse:
        payload = self._payload(
            messages, json_mode=json_mode, max_tokens=max_tokens, temperature=temperature
        )
        read_timeout = timeout or self.timeout
        try:
            response = self._client.post(
                f"{self.base_url}/v1/messages",
                headers=self._headers(),
                json=payload,
                timeout=read_timeout,
            )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            raise map_transport_error(
                exc,
                provider=self.provider,
                model=self.model,
                timeout_s=read_timeout,
                config_id=self.config_id,
            ) from exc

        if response.status_code != 200:
            raise map_http_status(
                response.status_code,
                response.text,
                provider=self.provider,
                model=self.model,
                config_id=self.config_id,
            )

        data = safe_json(response)
        blocks = data.get("content") or []
        text = "".join(
            block.get("text") or ""
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        )
        usage = data.get("usage") or {}
        return ModelResponse(
            text=text,
            model=data.get("model") or self.model,
            provider=self.provider,
            config_id=self.config_id,
            done_reason=data.get("stop_reason"),
            prompt_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            raw_usage=usage or None,
        )

    def stream(
        self,
        messages: list[dict[str, Any]] | str,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> Iterator[str]:
        normalized = (
            [{"role": "user", "content": messages}] if isinstance(messages, str) else messages
        )
        payload = self._payload(
            normalized, json_mode=False, max_tokens=max_tokens, temperature=temperature, stream=True
        )
        read_timeout = timeout or self.timeout

        def _iter() -> Iterator[str]:
            try:
                with self._client.stream(
                    "POST",
                    f"{self.base_url}/v1/messages",
                    headers=self._headers(),
                    json=payload,
                    timeout=read_timeout,
                ) as response:
                    if response.status_code != 200:
                        body = response.read().decode("utf-8", errors="replace")
                        raise map_http_status(
                            response.status_code,
                            body,
                            provider=self.provider,
                            model=self.model,
                            config_id=self.config_id,
                        )
                    for line in response.iter_lines():
                        if not line:
                            continue
                        if isinstance(line, bytes):
                            line = line.decode("utf-8", errors="replace")
                        if not line.startswith("data:"):
                            continue
                        try:
                            event = json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        if event.get("type") == "error":
                            raise LLMError(
                                f"anthropic 流式错误：{event.get('error')}", code="UPSTREAM_ERROR"
                            )
                        if event.get("type") == "content_block_delta":
                            piece = (event.get("delta") or {}).get("text") or ""
                            if piece:
                                yield piece
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                raise map_transport_error(
                    exc,
                    provider=self.provider,
                    model=self.model,
                    timeout_s=read_timeout,
                    config_id=self.config_id,
                ) from exc

        return _iter()

    def health_check(self, timeout: float = 3.0) -> bool:
        try:
            response = self._client.get(
                f"{self.base_url}/v1/models", headers=self._headers(), timeout=timeout
            )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            self.last_health_note = f"连接失败：{type(exc).__name__}"
            return False
        if response.status_code == 200:
            self.last_health_note = "ok"
            return True
        if response.status_code in (401, 403):
            self.last_health_note = "认证失败（API Key 无效或无权限）"
            return False
        self.last_health_note = f"HTTP {response.status_code}"
        return False

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass


__all__ = ["AnthropicProvider"]
