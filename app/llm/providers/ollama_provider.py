"""Ollama 供应商适配器（包装既有 :class:`OllamaClient`，行为零变化）。

为什么要包一层而不是重写
------------------------
``OllamaClient`` 已经沉淀了三件在真机上验证过的经验：
``format="json"`` 约束解码、重复循环自动重试、``keep_alive`` 驻留。
重写等于丢掉这些经验。适配器只做两件事：

1. 把 ``OllamaResponse`` 转成统一的 :class:`ModelResponse`；
2. 把 ``OllamaError`` 的默认字段补上 provider（已由父类完成）。
"""

from __future__ import annotations

from typing import Any, Iterator

from app.llm.base import BaseProvider, LLMError, ModelResponse, ProviderCapabilities
from app.llm.client import OllamaClient


class OllamaProvider(BaseProvider):
    """本地 Ollama 的统一 Provider 实现。"""

    provider = "ollama"

    def __init__(
        self,
        model: str,
        *,
        base_url: str = "http://localhost:11434",
        config_id: str | None = None,
        timeout: float = 300.0,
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
        self.base_url = (base_url or "http://localhost:11434").rstrip("/")
        self._client = OllamaClient(
            model=model, base_url=self.base_url, timeout=timeout, config_id=config_id
        )

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            chat=True,
            streaming=True,
            # Ollama 的 format="json" 是约束解码，属于 json_object 级别
            structured_output="json_object",
            # 本项目业务链路未使用 Tool Calling；Ollama 是否支持取决于具体模型，
            # 未逐模型验证前不声明为 True（避免"看起来支持"）。
            tool_calling=False,
            token_usage=True,
            max_context=None,
            notes=(
                "format=json 使用约束解码；不保证 Schema 级约束",
                "Tool Calling 取决于模型，本项目未使用",
                "重复循环自动重试仅对 generate 生效",
            ),
        )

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
        response = self._client.chat_detail(
            messages,
            format="json" if json_mode else None,
            think=think,
            num_predict=max_tokens or self.max_tokens,
            temperature=self.temperature if temperature is None else temperature,
            timeout=timeout,
        )
        return ModelResponse(
            text=response.text,
            model=response.model or self.model,
            provider=self.provider,
            config_id=self.config_id,
            done_reason=response.done_reason,
            prompt_tokens=response.prompt_tokens,
            output_tokens=response.output_tokens,
            total_duration_ns=response.total_duration_ns,
        )

    def generate_detail(
        self,
        prompt: str,
        *,
        format: str | None = None,
        think: bool | None = None,
        num_predict: int | None = None,
        temperature: float | None = None,
        timeout: float | None = None,
        repeat_penalty: float | None = None,
    ) -> ModelResponse:
        """覆盖基类：走 ``/api/generate``，保留重复循环防护。"""
        response = self._client.generate_detail(
            prompt,
            format=format,
            think=think,
            num_predict=num_predict or self.max_tokens,
            temperature=self.temperature if temperature is None else temperature,
            timeout=timeout,
            repeat_penalty=repeat_penalty,
        )
        return ModelResponse(
            text=response.text,
            model=response.model or self.model,
            provider=self.provider,
            config_id=self.config_id,
            done_reason=response.done_reason,
            prompt_tokens=response.prompt_tokens,
            output_tokens=response.output_tokens,
            total_duration_ns=response.total_duration_ns,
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
            [{"role": "user", "content": messages}]
            if isinstance(messages, str)
            else messages
        )
        yield from self._client.stream_chat(
            normalized,
            num_predict=max_tokens or self.max_tokens,
            temperature=self.temperature if temperature is None else temperature,
            timeout=timeout,
        )

    def health_check(self, timeout: float = 3.0) -> bool:
        return self._client.is_available(timeout=timeout)

    def close(self) -> None:
        try:
            self._client._session.close()  # noqa: SLF001 - 复用既有会话
        except Exception:
            pass


__all__ = ["OllamaProvider", "LLMError"]
