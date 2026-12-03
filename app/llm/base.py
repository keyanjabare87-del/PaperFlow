"""统一模型调用抽象（多供应商接入的基础层）。

设计目标
--------
1. **一处定义契约**：所有供应商实现同一组方法，业务模块只依赖本模块，
   不直接依赖任何厂商 SDK 或 HTTP 细节。
2. **能力显式声明**：``ProviderCapabilities`` 明确写出流式、结构化输出、
   Tool Calling、Token Usage 等差异，**不假设所有厂商能力相同**。
3. **错误归一化**：厂商错误统一映射为 :class:`LLMError`，带 ``code`` /
   ``retryable`` / ``status``，调用方按 code 分支，不解析错误文本。
4. **不伪造数据**：拿不到真实 usage 就返回 ``None``，绝不估算 token。
5. **向后兼容**：``ModelResponse`` 暴露 ``text`` / ``model`` / ``truncated`` /
   ``prompt_tokens`` / ``output_tokens``，与既有 ``OllamaResponse`` 字段一致，
   业务模块（PaperAnalyzer / Classifier / QA / Comparer）无需改动即可复用。

同步与异步
----------
本项目业务链路以同步为主（FastAPI 的阻塞接口跑在线程池/后台线程），
因此统一接口是**同步**的；异步场景由调用方用 ``run_in_threadpool`` 包装。
不在同一层混用 sync/async，避免"看起来支持异步、实际仍阻塞"的假象。
"""

from __future__ import annotations

import json
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Literal

#: 归一化错误码（API 层与 Dify 侧按此分支）
ErrorCode = Literal[
    "AUTH_FAILED",
    "RATE_LIMITED",
    "MODEL_NOT_FOUND",
    "TIMEOUT",
    "BAD_REQUEST",
    "UPSTREAM_ERROR",
    "NETWORK_ERROR",
    "CAPABILITY_UNSUPPORTED",
    "BAD_RESPONSE",
    "CONFIG_ERROR",
    "CANCELLED",
]

_THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.IGNORECASE | re.DOTALL)
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


class LLMError(RuntimeError):
    """所有供应商错误的统一父类。

    Attributes:
        code: 归一化错误码（见 :data:`ErrorCode`）。
        retryable: 是否值得重试（429/5xx/超时/网络错误为 True）。
        status: 上游 HTTP 状态码（若有）。
        provider / model / config_id: 便于日志定位，**不含任何密钥**。
    """

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = "UPSTREAM_ERROR",
        retryable: bool = False,
        status: int | None = None,
        provider: str = "",
        model: str = "",
        config_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable
        self.status = status
        self.provider = provider
        self.model = model
        self.config_id = config_id

    def to_dict(self) -> dict[str, Any]:
        """安全的结构化表示（不含提示词、不含密钥）。"""
        return {
            "code": self.code,
            "message": self.message[:500],
            "retryable": self.retryable,
            "status": self.status,
            "provider": self.provider,
            "model": self.model,
            "config_id": self.config_id,
        }


class CapabilityError(LLMError):
    """调用了当前供应商未声明的能力。"""

    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", "CAPABILITY_UNSUPPORTED")
        kwargs.setdefault("retryable", False)
        super().__init__(message, **kwargs)


@dataclass(frozen=True)
class ProviderCapabilities:
    """供应商能力声明（**以官方文档为准，不猜测**）。

    structured_output 取值：

    - ``json_schema``：原生支持 JSON Schema 约束（本层暂未使用）
    - ``json_object``：支持 ``response_format={"type":"json_object"}`` 或
      Ollama ``format="json"``
    - ``json_mime``：Gemini 的 ``responseMimeType=application/json``
    - ``prompt_json``：无原生约束，仅靠提示词要求 JSON
    """

    chat: bool = True
    streaming: bool = False
    structured_output: str = "none"
    tool_calling: bool = False
    token_usage: bool = True
    vision: bool = False
    max_context: int | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat": self.chat,
            "streaming": self.streaming,
            "structured_output": self.structured_output,
            "tool_calling": self.tool_calling,
            "token_usage": self.token_usage,
            "vision": self.vision,
            "max_context": self.max_context,
            "notes": list(self.notes),
        }


@dataclass
class ModelResponse:
    """一次模型调用的结果（字段与既有 ``OllamaResponse`` 兼容）。"""

    text: str
    model: str = ""
    provider: str = ""
    config_id: str | None = None
    done_reason: str | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    total_duration_ns: int | None = None
    raw_usage: dict[str, Any] | None = None
    elapsed_s: float = 0.0

    @property
    def truncated(self) -> bool:
        """输出是否因长度上限被截断（既有业务逻辑依赖该语义）。"""
        return (self.done_reason or "").lower() in ("length", "max_tokens", "max_output_tokens")

    @property
    def total_tokens(self) -> int | None:
        if self.prompt_tokens is None and self.output_tokens is None:
            return None
        return (self.prompt_tokens or 0) + (self.output_tokens or 0)


def clean_json_text(raw: str) -> str:
    """去掉思维链与代码围栏，截取最外层 JSON 对象。

    与 ``app/analysis/paper_analyzer.py`` 的清洗规则保持一致：
    供应商差异不该让业务层看到不同的脏输出。
    """
    text = _THINK_RE.sub("", raw or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    if text.startswith("{") and text.endswith("}"):
        return text
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text


def parse_json_object(raw: str) -> dict[str, Any]:
    """解析模型输出为 JSON 对象，失败抛 ``BAD_RESPONSE``。"""
    try:
        payload = json.loads(clean_json_text(raw))
    except (ValueError, TypeError) as exc:
        raise LLMError(
            f"模型输出不是合法 JSON：{type(exc).__name__}: {exc}", code="BAD_RESPONSE"
        ) from exc
    if not isinstance(payload, dict):
        raise LLMError(
            f"模型输出顶层不是对象，而是 {type(payload).__name__}", code="BAD_RESPONSE"
        )
    return payload


def retry_call(
    fn: Callable[[], Any],
    *,
    attempts: int = 3,
    base_delay: float = 0.6,
    max_delay: float = 8.0,
    cancel_check: Callable[[], bool] | None = None,
    on_retry: Callable[[int, LLMError], None] | None = None,
) -> Any:
    """对可重试错误做指数退避重试。

    只重试 ``retryable=True`` 的错误；``attempts`` 含首次调用。
    取消语义：每次尝试前检查 ``cancel_check``，命中即抛 ``CANCELLED``。
    """
    last: LLMError | None = None
    for attempt in range(max(1, attempts)):
        if cancel_check is not None and cancel_check():
            raise LLMError("调用已取消", code="CANCELLED", retryable=False)
        try:
            return fn()
        except LLMError as exc:
            last = exc
            if not exc.retryable or attempt >= attempts - 1:
                raise
            delay = min(max_delay, base_delay * (2**attempt))
            if on_retry is not None:
                try:
                    on_retry(attempt + 1, exc)
                except Exception:  # 回调失败不影响重试
                    pass
            time.sleep(delay)
    raise last or LLMError("调用失败", code="UPSTREAM_ERROR")


class BaseProvider(ABC):
    """供应商统一接口。

    子类至少实现 :meth:`chat_detail`、:meth:`health_check`、:attr:`capabilities`；
    ``generate`` / ``generate_detail`` / ``chat`` / ``structured_output``
    由基类提供，保证所有供应商行为一致。
    """

    provider: str = "base"

    def __init__(
        self,
        model: str,
        *,
        config_id: str | None = None,
        timeout: float = 120.0,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> None:
        self.model = model
        self.config_id = config_id
        self.timeout = float(timeout)
        self.temperature = float(temperature)
        self.max_tokens = max_tokens

    # ---------------------------- 能力 ---------------------------- #

    @property
    @abstractmethod
    def capabilities(self) -> ProviderCapabilities:
        """供应商能力声明。"""

    def get_capabilities(self) -> dict[str, Any]:
        return {"provider": self.provider, "model": self.model, **self.capabilities.to_dict()}

    # ---------------------------- 文本生成 ---------------------------- #

    def generate(self, prompt: str, **kwargs: Any) -> str:
        """生成文本（返回字符串，兼容既有调用）。"""
        return self.generate_detail(prompt, **kwargs).text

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
        """生成文本并返回诊断信息。

        ``format="json"`` 表示要求 JSON 输出；``repeat_penalty`` 仅 Ollama 使用，
        其他供应商忽略（不报错，因为它是采样层参数而非业务语义）。
        """
        return self.chat_detail(
            [{"role": "user", "content": prompt}],
            json_mode=(format or "").lower() == "json",
            think=think,
            max_tokens=num_predict,
            temperature=temperature,
            timeout=timeout,
        )

    def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        return self.chat_detail(messages, **kwargs).text

    @abstractmethod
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
        """消息形态调用（messages: ``[{"role","content"}]``）。"""

    # ---------------------------- 流式 ---------------------------- #

    def stream(
        self,
        messages: list[dict[str, Any]] | str,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> Iterator[str]:
        """流式生成，逐块返回文本增量。

        默认实现明确报"不支持"，避免调用方以为在流式、实际拿到整段。
        """
        raise CapabilityError(
            f"供应商 {self.provider} 未实现流式输出", provider=self.provider, model=self.model
        )

    # ---------------------------- 结构化输出 ---------------------------- #

    def structured_output(
        self,
        prompt: str,
        schema: dict[str, Any] | None = None,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """要求模型输出 JSON 对象并解析。

        注意：本方法只做**JSON 解析 + 必填字段存在性检查**，不做完整 JSON Schema
        校验（项目未依赖 jsonschema）。业务层仍需用 Pydantic 做最终校验，
        这是有意的分层：模型层保证"是 JSON"，业务层保证"是合法的业务对象"。
        """
        instruction = ""
        if schema:
            instruction = (
                "\n\n请严格按以下 JSON Schema 输出，只输出一个 JSON 对象，"
                "不要输出解释或 Markdown 代码块：\n"
                + json.dumps(schema, ensure_ascii=False)
            )
        response = self.generate_detail(
            prompt + instruction,
            format="json",
            num_predict=max_tokens,
            temperature=temperature,
            timeout=timeout,
        )
        payload = parse_json_object(response.text)
        if schema:
            missing = [
                key
                for key in (schema.get("required") or [])
                if key not in payload
            ]
            if missing:
                raise LLMError(
                    f"结构化输出缺少必填字段：{', '.join(missing)}", code="BAD_RESPONSE"
                )
        return payload

    # ---------------------------- 健康检查 ---------------------------- #

    @abstractmethod
    def health_check(self, timeout: float = 3.0) -> bool:
        """轻量探测服务可用性（尽量不消耗生成额度）。"""

    def close(self) -> None:
        """释放连接资源（默认无操作）。"""

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<{type(self).__name__} provider={self.provider} model={self.model}>"


__all__ = [
    "BaseProvider",
    "CapabilityError",
    "LLMError",
    "ModelResponse",
    "ProviderCapabilities",
    "clean_json_text",
    "parse_json_object",
    "retry_call",
]
