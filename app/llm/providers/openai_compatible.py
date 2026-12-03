"""OpenAI 兼容协议适配器（覆盖 OpenAI / DeepSeek / Qwen / 智谱 / Moonshot / 豆包 / 自定义）。

协议事实（以各家官方文档为准）
------------------------------
- 端点：``POST {base_url}/chat/completions``
- 鉴权：``Authorization: Bearer <key>``
- 消息：``messages=[{"role":"system|user|assistant","content":str}]``
- 用量：``usage.prompt_tokens`` / ``usage.completion_tokens``
- JSON 模式：``response_format={"type":"json_object"}``（**并非所有厂商都支持**，
  由 ``ProviderSpec.supports_json_mode`` 或配置显式声明；不支持时不发送该字段，
  能力声明也会如实反映为 ``prompt_json``）
- 流式：SSE，``data: {...}``，以 ``data: [DONE]`` 结束

不支持的参数不会被偷偷忽略：``json_mode=True`` 但能力不足时，
仍会在提示词层要求 JSON，并在 capabilities 中标注 ``prompt_json``，
让调用方知道"约束来自提示词，不是解码"。
"""

from __future__ import annotations

import json
from typing import Any, Iterator

import httpx

from app.llm.base import BaseProvider, CapabilityError, LLMError, ModelResponse, ProviderCapabilities
from app.llm.providers._http import (
    auth_headers,
    build_client,
    map_http_status,
    map_transport_error,
    safe_json,
)

#: 需要 JSON 输出时的提示词兜底（能力不足的厂商使用）
_JSON_INSTRUCTION = (
    "\n\n只输出一个合法的 JSON 对象，不要输出解释、不要使用 Markdown 代码块。"
)


class OpenAICompatibleProvider(BaseProvider):
    """OpenAI Chat Completions 协议实现。"""

    provider = "openai_compatible"
    #: 子类/工厂可覆盖；决定是否发送 response_format
    supports_json_mode = True

    def __init__(
        self,
        model: str,
        *,
        base_url: str,
        api_key: str = "",
        config_id: str | None = None,
        timeout: float = 120.0,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        provider_name: str | None = None,
        supports_json_mode: bool | None = None,
    ) -> None:
        super().__init__(
            model,
            config_id=config_id,
            timeout=timeout,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if provider_name:
            self.provider = provider_name
        if supports_json_mode is not None:
            self.supports_json_mode = bool(supports_json_mode)
        if not base_url:
            raise LLMError(
                f"{self.provider} 未配置 Base URL", code="CONFIG_ERROR", provider=self.provider
            )
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._client = build_client(timeout)
        self.last_health_note = ""

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            chat=True,
            streaming=True,
            structured_output="json_object" if self.supports_json_mode else "prompt_json",
            # OpenAI 兼容协议普遍支持 tools，但本项目未使用；声明 True 会让
            # 上层误以为已验证。这里按"协议存在、未验证"记为 False。
            tool_calling=False,
            token_usage=True,
            notes=(
                "JSON 模式为 response_format=json_object"
                if self.supports_json_mode
                else "该厂商未声明 response_format 支持，JSON 仅靠提示词约束",
                "流式响应默认不返回 usage",
            ),
        )

    # ---------------------------- 请求构造 ---------------------------- #

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers.update(auth_headers(self._api_key))
        return headers

    def _payload(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool,
        max_tokens: int | None,
        temperature: float | None,
        stream: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature if temperature is None else temperature,
            "stream": stream,
        }
        limit = max_tokens or self.max_tokens
        if limit:
            payload["max_tokens"] = int(limit)
        if json_mode:
            if self.supports_json_mode:
                payload["response_format"] = {"type": "json_object"}
            else:
                payload["messages"] = _with_json_instruction(messages)
        return payload

    # ---------------------------- 调用 ---------------------------- #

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
        # ``think`` 是 Ollama/Qwen3 的概念；OpenAI 协议无此字段，忽略而不报错。
        payload = self._payload(
            messages,
            json_mode=json_mode,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        read_timeout = timeout or self.timeout
        try:
            response = self._client.post(
                f"{self.base_url}/chat/completions",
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
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(
                f"{self.provider} 响应缺少 choices", code="BAD_RESPONSE", provider=self.provider
            )
        message = choices[0].get("message") or {}
        usage = data.get("usage") or {}

        return ModelResponse(
            text=message.get("content") or "",
            model=data.get("model") or self.model,
            provider=self.provider,
            config_id=self.config_id,
            done_reason=choices[0].get("finish_reason"),
            prompt_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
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
        if not self.capabilities.streaming:
            raise CapabilityError(
                f"{self.provider} 未声明流式能力", provider=self.provider, model=self.model
            )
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
                    f"{self.base_url}/chat/completions",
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
                        chunk_text = line[5:].strip()
                        if chunk_text in ("", "[DONE]"):
                            if chunk_text == "[DONE]":
                                break
                            continue
                        try:
                            chunk = json.loads(chunk_text)
                        except ValueError:
                            continue
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        piece = delta.get("content") or ""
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

    # ---------------------------- 健康检查 ---------------------------- #

    def health_check(self, timeout: float = 3.0) -> bool:
        """``GET /models`` 轻量探测（不消耗生成额度）。

        部分兼容厂商未实现该端点（404/405），此时返回 False 并记录原因，
        由上层决定是否用 1-token 生成做二次验证。
        """
        try:
            response = self._client.get(
                f"{self.base_url}/models", headers=self._headers(), timeout=timeout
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
        if response.status_code in (404, 405):
            self.last_health_note = "该厂商未提供 /models 端点，需用最小生成请求验证"
            return False
        self.last_health_note = f"HTTP {response.status_code}"
        return False

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass


def _with_json_instruction(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """在不支持 response_format 的厂商上，把 JSON 要求并入最后一条用户消息。"""
    normalized = [dict(item) for item in messages]
    if not normalized:
        return [{"role": "user", "content": _JSON_INSTRUCTION.strip()}]
    last = normalized[-1]
    content = last.get("content")
    if isinstance(content, str):
        last["content"] = content + _JSON_INSTRUCTION
    else:
        last["content"] = _JSON_INSTRUCTION.strip()
    return normalized


__all__ = ["OpenAICompatibleProvider"]
