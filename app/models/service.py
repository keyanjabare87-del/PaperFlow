"""模型配置业务门面：校验、CRUD、连接测试、任务绑定、生效视图。

职责边界
--------
- **只做配置管理**，不执行论文业务；
- 所有返回值都是脱敏结构（:meth:`ModelConfig.public_dict`），
  明文密钥只在 :meth:`build_provider_for_config` 内部短暂存在；
- 参数校验集中在此，Router 只做 HTTP 绑定。

安全说明
--------
Base URL 做了基础 SSRF 防护：非本地供应商禁止回环/私网/链路本地地址。
这**不是**完整的 DNS rebinding 防护（未做解析后二次校验），
因此自定义供应商仍应只填写可信域名。
"""

from __future__ import annotations

import ipaddress
import socket
import time
from typing import Any
from urllib.parse import urlparse

from app.llm.base import LLMError, retry_call
from app.llm.providers import PROVIDER_SPECS, TASK_TYPE_LABELS, build_provider, spec_for
from app.models import crypto
from app.models.store import KIND_CHAT, KIND_EMBEDDING, KINDS, ModelConfig, ModelConfigStore

#: 允许绑定模型的任务类型（embedding 单独管理，不走任务绑定）
BINDABLE_TASKS: tuple[str, ...] = tuple(
    task for task in TASK_TYPE_LABELS if task != "embedding"
)

_LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"}

MAX_TIMEOUT_S = 600.0
MAX_TOKENS_LIMIT = 200_000
MAX_BASE_URL_LEN = 500


class ModelConfigError(LLMError):
    """配置层错误（参数非法/不可删除/不可禁用）。"""

    def __init__(self, message: str, *, code: str = "CONFIG_ERROR") -> None:
        super().__init__(message, code=code, retryable=False)  # type: ignore[arg-type]


def _is_private_host(host: str) -> bool:
    """判断主机是否为本机/私网/链路本地（字面 IP 与常见本机名）。"""
    name = (host or "").strip().lower().strip("[]")
    if not name:
        return True
    if name in _LOCAL_HOSTNAMES:
        return True
    if name.endswith(".local") or name.endswith(".internal"):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        # 域名不解析：避免在配置阶段引入不可控的 DNS 等待。
        # 明确记录为"未做 DNS 级校验"，不声称已完全防护。
        return False
    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
    )


def validate_base_url(base_url: str, provider: str) -> str:
    """校验并规范化 Base URL；本地 Ollama 允许回环，云端禁止私网。"""
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return ""
    if len(url) > MAX_BASE_URL_LEN:
        raise ModelConfigError(f"Base URL 过长（>{MAX_BASE_URL_LEN} 字符）")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ModelConfigError("Base URL 只支持 http / https")
    if not parsed.hostname:
        raise ModelConfigError("Base URL 缺少主机名")
    if provider != "ollama" and _is_private_host(parsed.hostname):
        raise ModelConfigError(
            "云端供应商的 Base URL 不能指向本机或私网地址（SSRF 防护）；"
            "如需访问本地服务，请使用 ollama 供应商"
        )
    return url


class ModelConfigService:
    """配置管理的唯一入口（Router 与内部路由都调用它）。"""

    def __init__(self, store: ModelConfigStore | None = None) -> None:
        self.store = store or ModelConfigStore()

    # ---------------------------- 查询 ---------------------------- #

    def list_configs(self, *, kind: str | None = None, enabled_only: bool = False) -> dict[str, Any]:
        items = [item.public_dict() for item in self.store.list(kind=kind, enabled_only=enabled_only)]
        return {
            "items": items,
            "total": len(items),
            "stats": self.store.stats(),
            "providers": self._provider_catalog(),
        }

    def get_config(self, config_id: str) -> dict[str, Any]:
        config = self.store.get(config_id)
        if config is None:
            raise ModelConfigError(f"模型配置不存在：{config_id}", code="NOT_FOUND")
        return config.public_dict()

    def capabilities(self) -> dict[str, Any]:
        """供应商能力目录（静态声明 + 本地默认模型的实际能力）。"""
        return {
            "providers": self._provider_catalog(),
            "task_types": [
                {"task_type": task, "label": label} for task, label in TASK_TYPE_LABELS.items()
            ],
            "bindable_tasks": list(BINDABLE_TASKS),
        }

    @staticmethod
    def _provider_catalog() -> list[dict[str, Any]]:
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
            }
            for spec in PROVIDER_SPECS.values()
        ]

    # ---------------------------- 写入 ---------------------------- #

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = self._validate_payload(payload, partial=False)
        config = self.store.create(**data)
        self._invalidate_router()
        return config.public_dict()

    def update(self, config_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        current = self.store.get(config_id)
        if current is None:
            raise ModelConfigError(f"模型配置不存在：{config_id}", code="NOT_FOUND")
        fields = self._validate_payload(payload, partial=True, current=current)

        # kind 不允许变更：chat / embedding 的用途与默认约束不同
        fields.pop("kind", None)

        config = self.store.update(config_id, fields)
        if config is None:
            raise ModelConfigError(f"模型配置不存在：{config_id}", code="NOT_FOUND")
        self._invalidate_router()
        return config.public_dict()

    def delete(self, config_id: str) -> dict[str, Any]:
        config = self.store.get(config_id)
        if config is None:
            raise ModelConfigError(f"模型配置不存在：{config_id}", code="NOT_FOUND")
        if config.is_default:
            raise ModelConfigError(
                "不能删除当前默认模型；请先把其他模型设为默认，再删除该配置"
            )
        siblings = [
            item
            for item in self.store.list(kind=config.kind, enabled_only=True)
            if item.id != config_id
        ]
        if config.kind == KIND_CHAT and not siblings:
            raise ModelConfigError("不能删除最后一个启用的对话模型，否则系统将无法推理")
        deleted = self.store.delete(config_id)
        self._invalidate_router()
        return {"deleted": deleted, "config_id": config_id}

    def set_enabled(self, config_id: str, enabled: bool) -> dict[str, Any]:
        config = self.store.get(config_id)
        if config is None:
            raise ModelConfigError(f"模型配置不存在：{config_id}", code="NOT_FOUND")
        if not enabled and config.is_default:
            raise ModelConfigError(
                "不能禁用当前默认模型；请先把其他模型设为默认，再禁用该配置"
            )
        updated = self.store.set_enabled(config_id, enabled)
        self._invalidate_router()
        assert updated is not None
        return updated.public_dict()

    def set_default(self, config_id: str, *, kind: str | None = None) -> dict[str, Any]:
        config = self.store.get(config_id)
        if config is None:
            raise ModelConfigError(f"模型配置不存在：{config_id}", code="NOT_FOUND")
        if kind and config.kind != kind:
            raise ModelConfigError(f"配置 {config_id} 的用途是 {config.kind}，与请求的 {kind} 不符")
        updated = self.store.set_default(config_id)
        self._invalidate_router()
        assert updated is not None
        return updated.public_dict()

    # ---------------------------- 任务绑定 ---------------------------- #

    def get_bindings(self) -> dict[str, Any]:
        raw = self.store.bindings()
        default_chat = self.store.get_default(KIND_CHAT)
        resolved: dict[str, Any] = {}
        for task in BINDABLE_TASKS:
            config_id = raw.get(task)
            config = self.store.get(config_id) if config_id else None
            if config is None or not config.enabled:
                config = default_chat
                source = "default"
            else:
                source = "binding"
            resolved[task] = {
                "task_type": task,
                "label": TASK_TYPE_LABELS.get(task, task),
                "config_id": raw.get(task),
                "source": source,
                "resolved": config.public_dict() if config else None,
            }
        return {"tasks": resolved, "bindings": raw}

    def bind_task(self, task_type: str, config_id: str | None) -> dict[str, Any]:
        if task_type not in BINDABLE_TASKS:
            raise ModelConfigError(
                f"不支持的任务类型：{task_type}（可选：{', '.join(BINDABLE_TASKS)}）"
            )
        if config_id:
            config = self.store.get(config_id)
            if config is None:
                raise ModelConfigError(f"模型配置不存在：{config_id}", code="NOT_FOUND")
            if config.kind != KIND_CHAT:
                raise ModelConfigError("任务只能绑定对话模型，不能绑定 embedding 配置")
            if not config.enabled:
                raise ModelConfigError("不能绑定已禁用的模型")
        self.store.bind(task_type, config_id)
        self._invalidate_router()
        return self.get_bindings()

    # ---------------------------- 生效视图 ---------------------------- #

    def effective(self) -> dict[str, Any]:
        default_chat = self.store.get_default(KIND_CHAT)
        default_embedding = self.store.get_default(KIND_EMBEDDING)
        return {
            "default": default_chat.public_dict() if default_chat else None,
            "embedding": default_embedding.public_dict() if default_embedding else None,
            "tasks": self.get_bindings()["tasks"],
            "crypto_backend": crypto.backend_name(),
            "local_first": True,
            "cloud_auto_switch": False,
        }

    # ---------------------------- 连接测试 ---------------------------- #

    def test_connection(self, config_id: str) -> dict[str, Any]:
        """轻量连接测试：优先无生成额度的探测，必要时用 1-token 请求兜底。"""
        config = self.store.get(config_id)
        if config is None:
            raise ModelConfigError(f"模型配置不存在：{config_id}", code="NOT_FOUND")

        provider = self.build_provider_for_config(config)
        started = time.perf_counter()
        ok = False
        note = ""
        status = "unreachable"
        try:
            ok = provider.health_check(timeout=min(8.0, config.timeout_s))
            note = getattr(provider, "last_health_note", "") or ("ok" if ok else "")
            if ok:
                status = "ok"
            elif "未提供" in note or "404" in note or "405" in note:
                # 该厂商没有 /models 端点：用最小生成请求验证（1 token）
                retry_call(
                    lambda: provider.generate_detail(
                        "ping",
                        num_predict=1,
                        temperature=0.0,
                        timeout=min(30.0, config.timeout_s),
                    ),
                    attempts=2,
                    base_delay=0.4,
                )
                ok, status = True, "ok"
                note = "轻量探测不可用，已用 1-token 生成请求验证连通性"
        except LLMError as exc:
            ok = False
            status = {
                "AUTH_FAILED": "auth_failed",
                "MODEL_NOT_FOUND": "model_not_found",
                "TIMEOUT": "timeout",
                "RATE_LIMITED": "rate_limited",
            }.get(exc.code, "unreachable")
            note = exc.message[:300]
        except Exception as exc:  # noqa: BLE001 - 测试接口不该 500
            ok = False
            status = "unreachable"
            note = f"{type(exc).__name__}: {exc}"[:300]
        finally:
            try:
                provider.close()
            except Exception:
                pass

        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        self.store.touch_status(config_id, status)
        return {
            "ok": ok,
            "status": status,
            "note": note,
            "latency_ms": latency_ms,
            "provider": config.provider,
            "model": config.model_name,
            "config_id": config_id,
        }

    # ---------------------------- Provider 工厂 ---------------------------- #

    def build_provider_for_config(
        self,
        config: ModelConfig,
        *,
        timeout: float | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Any:
        """按配置构造 Provider（解密只在此处发生，不落日志）。"""
        secret = self.store.get_secret(config.id) if config.has_key else ""
        if config.provider != "ollama" and not secret:
            raise ModelConfigError(
                f"{config.provider} 配置缺少 API Key；请在模型设置中重新填写"
            )
        capability_override = config.capabilities.get("supports_json_mode")
        return build_provider(
            provider=config.provider,
            model=config.model_name,
            base_url=config.base_url,
            api_key=secret,
            api_version=config.api_version,
            config_id=config.id,
            timeout=timeout if timeout is not None else config.timeout_s,
            temperature=temperature if temperature is not None else config.temperature,
            max_tokens=max_tokens if max_tokens is not None else (config.max_tokens or None),
            supports_json_mode=capability_override,
        )

    # ---------------------------- 校验 ---------------------------- #

    def _validate_payload(
        self,
        payload: dict[str, Any],
        *,
        partial: bool,
        current: ModelConfig | None = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {}

        provider = payload.get("provider", current.provider if current else None)
        if not provider:
            raise ModelConfigError("provider 必填")
        provider = str(provider).strip().lower()
        spec = spec_for(provider)
        if provider not in PROVIDER_SPECS:
            raise ModelConfigError(f"不支持的 provider：{provider}")
        data["provider"] = provider

        model_name = payload.get("model_name", current.model_name if current else None)
        if not model_name or not str(model_name).strip():
            raise ModelConfigError("model_name 必填")
        model_name = str(model_name).strip()
        if len(model_name) > 200:
            raise ModelConfigError("model_name 过长（>200 字符）")
        data["model_name"] = model_name

        kind = payload.get("kind", current.kind if current else KIND_CHAT)
        if kind not in KINDS:
            raise ModelConfigError(f"不支持的 kind：{kind}")
        data["kind"] = kind

        if "display_name" in payload or not partial:
            data["display_name"] = str(payload.get("display_name") or model_name)[:120]

        if "base_url" in payload or not partial:
            raw_base = payload.get("base_url") or (
                current.base_url if current else spec.default_base_url
            )
            data["base_url"] = validate_base_url(str(raw_base or ""), provider)

        if "api_version" in payload or not partial:
            data["api_version"] = str(payload.get("api_version") or "")[:50]

        if "timeout_s" in payload or not partial:
            timeout_s = float(payload.get("timeout_s") or (current.timeout_s if current else 120.0))
            if not (1.0 <= timeout_s <= MAX_TIMEOUT_S):
                raise ModelConfigError(f"timeout_s 必须在 1–{MAX_TIMEOUT_S:.0f} 秒之间")
            data["timeout_s"] = timeout_s

        if "temperature" in payload or not partial:
            temperature = float(
                payload.get("temperature")
                if payload.get("temperature") is not None
                else (current.temperature if current else 0.2)
            )
            if not (0.0 <= temperature <= 2.0):
                raise ModelConfigError("temperature 必须在 0–2 之间")
            data["temperature"] = temperature

        if "max_tokens" in payload or not partial:
            max_tokens = int(payload.get("max_tokens") or (current.max_tokens if current else 0) or 0)
            if not (0 <= max_tokens <= MAX_TOKENS_LIMIT):
                raise ModelConfigError(f"max_tokens 必须在 0–{MAX_TOKENS_LIMIT} 之间")
            data["max_tokens"] = max_tokens

        if "api_key" in payload:
            api_key = payload.get("api_key")
            if api_key is not None:
                api_key = str(api_key).strip()
                if len(api_key) > 4096:
                    raise ModelConfigError("api_key 过长")
                # 空串表示显式清除；None 表示保留
                data["api_key"] = api_key
        elif not partial:
            data["api_key"] = str(payload.get("api_key") or "").strip()

        if provider == "openai_compatible" and not (data.get("base_url") or (current.base_url if current else "")):
            raise ModelConfigError("openai_compatible 必须提供 Base URL")

        if spec.requires_key and provider != "ollama":
            supplied = bool(data.get("api_key"))
            existing = bool(current.has_key) if current is not None else False
            # 已有凭证时允许显式清空（配置会变为不可用，需重新填写）；
            # 从未有过凭证则拒绝创建/切换到需要 Key 的供应商。
            if not supplied and not existing:
                raise ModelConfigError(f"{spec.label} 需要 API Key")

        if "enabled" in payload or not partial:
            data["enabled"] = bool(payload.get("enabled", True))

        if payload.get("make_default"):
            data["make_default"] = True
            if payload.get("enabled") is False:
                raise ModelConfigError("默认模型不能被禁用")
        elif not partial:
            data["make_default"] = False

        if "capabilities" in payload:
            data["capabilities"] = dict(payload.get("capabilities") or {})
        if "extra" in payload:
            data["extra"] = dict(payload.get("extra") or {})

        # embedding 配置不允许设为默认聊天模型（由 kind 隔离，这里补一条明确约束）
        if data.get("kind") == KIND_EMBEDDING and data.get("make_default") and provider not in PROVIDER_SPECS:
            raise ModelConfigError("embedding 配置的默认标记必须与其 kind 一致")

        return data

    # ---------------------------- 内部 ---------------------------- #

    @staticmethod
    def _invalidate_router() -> None:
        """配置变更后清空 Provider 实例缓存，避免继续使用旧 Key/旧模型。"""
        try:
            from app.llm.model_router import get_model_router

            get_model_router().invalidate()
        except Exception:
            pass


def _resolve_hostname(host: str) -> str:
    """预留：如需 DNS 级 SSRF 校验可调用（当前未启用，避免配置阶段阻塞）。"""
    try:
        return socket.gethostbyname(host)
    except OSError:
        return ""


__all__ = [
    "BINDABLE_TASKS",
    "ModelConfigError",
    "ModelConfigService",
    "validate_base_url",
]
