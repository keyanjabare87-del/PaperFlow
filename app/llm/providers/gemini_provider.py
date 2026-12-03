"""Google Gemini 适配器（Generative Language API v1beta）。

协议要点（按官方文档）
----------------------
- 端点：``POST {base}/{version}/models/{model}:generateContent?key=<API_KEY>``
- 鉴权：API Key 走 query 参数（本实现同时支持 ``x-goog-api-key`` 头，优先用头，
  避免 Key 出现在代理访问日志的 URL 中）
- 角色：``user`` / ``model``（assistant → model）
- 系统提示：``systemInstruction``
- 结构化：``generationConfig.responseMimeType = "application/json"``
- 用量：``usageMetadata.promptTokenCount`` / ``candidatesTokenCount``
- 流式：``:streamGenerateContent?alt=sse``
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


class GeminiProvider(BaseProvider):
    """Gemini generateContent 实现。"""

    provider = "gemini"

    def __init__(
        self,
        model: str,
        *,
        base_url: str = "https://generativelanguage.googleapis.com",
        api_key: str = "",
        api_version: str = "",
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
        self.base_url = (base_url or "https://generativelanguage.googleapis.com").rstrip("/")
        self.api_version = (api_version or "v1beta").strip("/")
        self._api_key = api_key
        self._client = build_client(timeout)
        self.last_health_note = ""

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            chat=True,
            streaming=True,
            structured_output="json_mime",
            tool_calling=True,  # 原生 functionDeclarations（本项目未使用）
            token_usage=True,
            notes=(
                "结构化输出通过 responseMimeType=application/json（非 Schema 级）",
                "API Key 优先走 x-goog-api-key 头",
            ),
        )

    # ---------------------------- 请求构造 ---------------------------- #

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["x-goog-api-key"] = self._api_key
        return headers

    @staticmethod
    def _convert(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
        contents: list[dict[str, Any]] = []
        system_parts: list[str] = []
        for item in messages:
            role = str(item.get("role") or "user")
            content = item.get("content")
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            if role == "system":
                system_parts.append(text)
                continue
            contents.append(
                {
                    "role": "model" if role == "assistant" else "user",
                    "parts": [{"text": text}],
                }
            )
        return contents, "\n\n".join(system_parts)

    def _payload(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool,
        max_tokens: int | None,
        temperature: float | None,
    ) -> dict[str, Any]:
        contents, system = self._convert(messages)
        generation: dict[str, Any] = {
            "temperature": self.temperature if temperature is None else temperature
        }
        limit = max_tokens or self.max_tokens
        if limit:
            generation["maxOutputTokens"] = int(limit)
        if json_mode:
            generation["responseMimeType"] = "application/json"
        payload: dict[str, Any] = {"contents": contents, "generationConfig": generation}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        return payload

    def _url(self, action: str) -> str:
        return (
            f"{self.base_url}/{self.api_version}/models/"
            f"{self.model}:{action}"
        )

    @staticmethod
    def _extract_text(data: dict[str, Any]) -> str:
        candidates = data.get("candidates") or []
        if not candidates:
            feedback = data.get("promptFeedback") or {}
            raise LLMError(
                f"gemini 未返回候选结果：{str(feedback)[:200]}", code="BAD_RESPONSE"
            )
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        return "".join(part.get("text") or "" for part in parts if isinstance(part, dict))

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
                self._url("generateContent"),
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
        usage = data.get("usageMetadata") or {}
        candidates = data.get("candidates") or [{}]
        return ModelResponse(
            text=self._extract_text(data),
            model=self.model,
            provider=self.provider,
            config_id=self.config_id,
            done_reason=candidates[0].get("finishReason") if candidates else None,
            prompt_tokens=usage.get("promptTokenCount"),
            output_tokens=usage.get("candidatesTokenCount"),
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
            normalized, json_mode=False, max_tokens=max_tokens, temperature=temperature
        )
        read_timeout = timeout or self.timeout

        def _iter() -> Iterator[str]:
            try:
                with self._client.stream(
                    "POST",
                    self._url("streamGenerateContent"),
                    params={"alt": "sse"},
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
                            chunk = json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        try:
                            piece = self._extract_text(chunk)
                        except LLMError:
                            continue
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
                f"{self.base_url}/{self.api_version}/models",
                headers=self._headers(),
                timeout=timeout,
            )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            self.last_health_note = f"连接失败：{type(exc).__name__}"
            return False
        if response.status_code == 200:
            self.last_health_note = "ok"
            return True
        if response.status_code in (400, 401, 403):
            self.last_health_note = "认证失败（API Key 无效或无权限）"
            return False
        self.last_health_note = f"HTTP {response.status_code}"
        return False

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass


__all__ = ["GeminiProvider"]
