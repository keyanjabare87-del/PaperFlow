"""供应商注册表与工厂。

原则
----
1. **不为每家厂商复制一套代码**：OpenAI 兼容协议用同一个适配器，
   差异只体现在 ``ProviderSpec``（默认 Base URL / 是否需要 Key / 是否支持 JSON 模式）。
2. **能力以官方文档为准**：``supports_json_mode`` 等标记必须能对应到厂商文档，
   不确定的标记为 False，宁可让调用方显式感知能力缺失。
3. **不引入厂商 SDK**：统一用 ``httpx``，避免版本耦合与隐式重试。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ProviderSpec:
    """一个供应商的静态描述（不含凭证）。"""

    name: str
    label: str
    api_style: str  # ollama | openai | anthropic | gemini
    default_base_url: str
    requires_key: bool
    docs_url: str = ""
    supports_json_mode: bool = True
    local: bool = False
    default_api_version: str = ""


#: 供应商单一事实来源。新增厂商只需在此登记 + （必要时）一个适配器子类。
PROVIDER_SPECS: dict[str, ProviderSpec] = {
    "ollama": ProviderSpec(
        name="ollama",
        label="Ollama（本地）",
        api_style="ollama",
        default_base_url="http://localhost:11434",
        requires_key=False,
        docs_url="https://github.com/ollama/ollama/blob/main/docs/api.md",
        supports_json_mode=True,
        local=True,
    ),
    "openai": ProviderSpec(
        name="openai",
        label="OpenAI",
        api_style="openai",
        default_base_url="https://api.openai.com/v1",
        requires_key=True,
        docs_url="https://platform.openai.com/docs/api-reference/chat",
    ),
    "deepseek": ProviderSpec(
        name="deepseek",
        label="DeepSeek",
        api_style="openai",
        default_base_url="https://api.deepseek.com/v1",
        requires_key=True,
        docs_url="https://api-docs.deepseek.com/",
    ),
    "qwen": ProviderSpec(
        name="qwen",
        label="阿里云百炼 / Qwen",
        api_style="openai",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        requires_key=True,
        docs_url="https://help.aliyun.com/zh/model-studio/compatibility-of-openai-with-dashscope",
    ),
    "zhipu": ProviderSpec(
        name="zhipu",
        label="智谱 GLM",
        api_style="openai",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        requires_key=True,
        docs_url="https://open.bigmodel.cn/dev/api",
    ),
    "moonshot": ProviderSpec(
        name="moonshot",
        label="Moonshot / Kimi",
        api_style="openai",
        default_base_url="https://api.moonshot.cn/v1",
        requires_key=True,
        docs_url="https://platform.moonshot.cn/docs/api/chat",
    ),
    "doubao": ProviderSpec(
        name="doubao",
        label="火山方舟 / 豆包",
        api_style="openai",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        requires_key=True,
        docs_url="https://www.volcengine.com/docs/82379/1298454",
    ),
    "openai_compatible": ProviderSpec(
        name="openai_compatible",
        label="OpenAI 兼容（自定义）",
        api_style="openai",
        default_base_url="",
        requires_key=True,
        docs_url="",
    ),
    "anthropic": ProviderSpec(
        name="anthropic",
        label="Anthropic Claude",
        api_style="anthropic",
        default_base_url="https://api.anthropic.com",
        requires_key=True,
        docs_url="https://docs.anthropic.com/en/api/messages",
        supports_json_mode=False,
        default_api_version="2023-06-01",
    ),
    "gemini": ProviderSpec(
        name="gemini",
        label="Google Gemini",
        api_style="gemini",
        default_base_url="https://generativelanguage.googleapis.com",
        requires_key=True,
        docs_url="https://ai.google.dev/api/generate-content",
    ),
}

#: 任务类型 → 中文标签（API/文档/前端共用）
TASK_TYPE_LABELS: dict[str, str] = {
    "analysis": "论文结构化分析",
    "classification": "论文分类",
    "qa": "文献库问答",
    "deep_reading": "深度阅读",
    "comparison": "多论文比较",
    "research": "科研辅助",
    "intent": "意图解析",
    "embedding": "向量嵌入",
}


def spec_for(provider: str) -> ProviderSpec:
    """取供应商描述；未知供应商抛 ``CONFIG_ERROR``。"""
    from app.llm.base import LLMError

    spec = PROVIDER_SPECS.get((provider or "").strip().lower())
    if spec is None:
        raise LLMError(
            f"未知供应商：{provider!r}（可选：{', '.join(sorted(PROVIDER_SPECS))}）",
            code="CONFIG_ERROR",
        )
    return spec


_CAPABILITY_CACHE: dict[str, dict[str, Any]] = {}


def provider_capabilities(provider: str) -> dict[str, Any]:
    """供应商能力声明（流式 / 结构化输出 / Tool Calling / usage）。

    单一事实来源是各 Provider 类的 ``capabilities`` 属性——这里用"探针实例"
    读出来，**不复制一份声明**（复制迟早会和实现漂移）。构造不发起网络请求，
    也不需要真实 Key。
    """
    key = str(provider)
    cached = _CAPABILITY_CACHE.get(key)
    if cached is not None:
        return dict(cached)
    spec = spec_for(key)
    try:
        # 自定义供应商没有默认 Base URL，探针给一个占位地址（不会发请求）
        probe = build_provider(
            provider=key,
            model="__capability_probe__",
            base_url=spec.default_base_url or "http://127.0.0.1:1/v1",
            api_key="",
        )
        payload = probe.capabilities.to_dict()
    except Exception as exc:  # noqa: BLE001 - 能力未知时明确降级，不猜测
        payload = {
            "chat": True,
            "streaming": False,
            "structured_output": "prompt_json" if spec.supports_json_mode else "none",
            "tool_calling": False,
            "token_usage": True,
            "vision": False,
            "max_context": None,
            "notes": [f"能力声明不可用：{type(exc).__name__}"],
        }
    _CAPABILITY_CACHE[key] = payload
    return dict(payload)


def list_providers() -> list[dict[str, Any]]:
    """给 API/前端用的供应商目录（不含任何凭证，但含能力差异）。"""
    return [
        {
            "provider": spec.name,
            "label": spec.label,
            "api_style": spec.api_style,
            "default_base_url": spec.default_base_url,
            "requires_key": spec.requires_key,
            "supports_json_mode": spec.supports_json_mode,
            "local": spec.local,
            "default_api_version": spec.default_api_version,
            "docs_url": spec.docs_url,
            "capabilities": provider_capabilities(spec.name),
        }
        for spec in PROVIDER_SPECS.values()
    ]


def build_provider(
    *,
    provider: str,
    model: str,
    base_url: str = "",
    api_key: str = "",
    api_version: str = "",
    config_id: str | None = None,
    timeout: float = 120.0,
    temperature: float = 0.2,
    max_tokens: int | None = None,
    supports_json_mode: bool | None = None,
) -> Any:
    """按供应商类型构造统一 Provider 实例。

    延迟导入避免 ``client → router → model_router → providers → client`` 的模块环。
    """
    spec = spec_for(provider)

    if spec.api_style == "ollama":
        from app.llm.providers.ollama_provider import OllamaProvider

        return OllamaProvider(
            model=model,
            base_url=base_url or spec.default_base_url,
            config_id=config_id,
            timeout=timeout,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    if spec.api_style == "openai":
        from app.llm.providers.openai_compatible import OpenAICompatibleProvider

        return OpenAICompatibleProvider(
            model=model,
            base_url=base_url or spec.default_base_url,
            api_key=api_key,
            config_id=config_id,
            timeout=timeout,
            temperature=temperature,
            max_tokens=max_tokens,
            provider_name=spec.name,
            supports_json_mode=(
                spec.supports_json_mode if supports_json_mode is None else supports_json_mode
            ),
        )

    if spec.api_style == "anthropic":
        from app.llm.providers.anthropic_provider import AnthropicProvider

        return AnthropicProvider(
            model=model,
            base_url=base_url or spec.default_base_url,
            api_key=api_key,
            api_version=api_version or spec.default_api_version,
            config_id=config_id,
            timeout=timeout,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    if spec.api_style == "gemini":
        from app.llm.providers.gemini_provider import GeminiProvider

        return GeminiProvider(
            model=model,
            base_url=base_url or spec.default_base_url,
            api_key=api_key,
            api_version=api_version,
            config_id=config_id,
            timeout=timeout,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    from app.llm.base import LLMError

    raise LLMError(f"供应商 {provider!r} 的 API 风格未实现", code="CONFIG_ERROR")


__all__ = [
    "PROVIDER_SPECS",
    "ProviderSpec",
    "TASK_TYPE_LABELS",
    "build_provider",
    "list_providers",
    "provider_capabilities",
    "spec_for",
]
