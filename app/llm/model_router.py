"""任务级模型路由（多模型接入的核心）。

解析优先级（严格按此顺序，**不允许隐式反转为云端**）::

    本次请求显式 config_id  >  任务绑定  >  全局默认模型  >  环境变量本地回退

关键行为
--------
1. **本地优先**：数据库首次初始化写入的默认模型是 ``ollama/qwen3:4b``。
   只要用户没有显式"设为默认"或"绑定任务"，任何请求都不会离开本机。
2. **不自动降级到云端**：本地模型失败就是失败，不偷偷换云端（成本与隐私红线）。
3. **配置快照**：任务开始时解析出的 ``config_id`` 会随客户端实例固定下来，
   即使中途有人改默认模型，正在跑的任务也不会换模型。
4. **实例缓存**：同配置同参数复用 Provider（含 HTTP 连接池）；
   配置变更由 :class:`~app.models.service.ModelConfigService` 调 :meth:`invalidate` 失效。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from app.llm.base import BaseProvider, LLMError
from app.llm.providers import TASK_TYPE_LABELS, build_provider
from app.models.store import KIND_CHAT, ModelConfig, ModelConfigStore

logger = logging.getLogger(__name__)


class ModelRouter:
    """配置驱动的任务级路由器（进程级单例）。"""

    def __init__(self, store: ModelConfigStore | None = None) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._cache: dict[tuple[Any, ...], BaseProvider] = {}
        self._service = None

    # ---------------------------- 基础设施 ---------------------------- #

    @property
    def store(self) -> ModelConfigStore:
        if self._store is None:
            self._store = ModelConfigStore()
        return self._store

    @property
    def service(self):  # noqa: ANN201 - 延迟导入避免环
        if self._service is None:
            from app.models.service import ModelConfigService

            self._service = ModelConfigService(self.store)
        return self._service

    def invalidate(self) -> None:
        """清空实例缓存并关闭连接（配置变更后调用）。"""
        with self._lock:
            cache, self._cache = self._cache, {}
        for provider in cache.values():
            try:
                provider.close()
            except Exception:
                pass

    # ---------------------------- 解析 ---------------------------- #

    def resolve_config(
        self,
        task_type: str | None = None,
        *,
        config_id: str | None = None,
    ) -> ModelConfig:
        """解析出本次调用应使用的配置。

        Raises:
            LLMError: 显式指定的配置不存在/已禁用/用途不符。
        """
        if config_id:
            config = self.store.get(config_id)
            if config is None:
                raise LLMError(
                    f"模型配置不存在：{config_id}", code="CONFIG_ERROR", config_id=config_id
                )
            if config.kind != KIND_CHAT:
                raise LLMError(
                    f"配置 {config_id} 的用途是 {config.kind}，不能用于对话任务",
                    code="CONFIG_ERROR",
                    config_id=config_id,
                )
            if not config.enabled:
                raise LLMError(
                    f"模型配置 {config_id} 已被禁用", code="CONFIG_ERROR", config_id=config_id
                )
            return config

        if task_type:
            binding = self.store.bindings().get(task_type)
            if binding:
                config = self.store.get(binding)
                if config is not None and config.enabled and config.kind == KIND_CHAT:
                    return config
                logger.warning(
                    "任务 %s 绑定的配置 %s 不可用（不存在/禁用/用途不符），回退到默认模型",
                    task_type,
                    binding,
                )

        default = self.store.get_default(KIND_CHAT)
        if default is None:
            raise LLMError(
                "没有可用的默认对话模型（model_configs 表为空）；"
                "请通过 /api/v1/models 创建配置",
                code="CONFIG_ERROR",
            )
        if not default.enabled:
            raise LLMError(
                f"默认模型 {default.id} 已被禁用；请先在模型设置中启用或更换默认模型",
                code="CONFIG_ERROR",
                config_id=default.id,
            )
        return default

    # ---------------------------- 客户端 ---------------------------- #

    def client_for(
        self,
        task_type: str | None = None,
        *,
        config_id: str | None = None,
        timeout: float | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> BaseProvider:
        """取任务对应的 Provider 实例（带缓存）。

        只有**配置库整体不可用**时才回退到环境变量指定的本地 Ollama；
        已解析出的配置若因缺 Key/参数错误而无法构造，错误必须暴露给调用方，
        不能悄悄换成本地模型（否则用户会以为云端配置生效了）。
        """
        try:
            config = self.resolve_config(task_type, config_id=config_id)
        except LLMError:
            if config_id:
                # 显式指定失败必须让调用方看到，不能悄悄换模型
                raise
            return self._fallback_local(task_type, timeout=timeout)
        except Exception as exc:  # 配置库损坏（sqlite 异常等）
            logger.warning("模型配置库读取失败：%s", exc)
            if config_id:
                raise
            return self._fallback_local(task_type, timeout=timeout)

        key = (config.id, timeout, temperature, max_tokens)
        with self._lock:
            cached = self._cache.get(key)
        if cached is not None:
            setattr(cached, "task_type", task_type or "default")
            return cached

        provider = self.service.build_provider_for_config(
            config, timeout=timeout, temperature=temperature, max_tokens=max_tokens
        )
        setattr(provider, "task_type", task_type or "default")
        setattr(provider, "config_snapshot", config.public_dict())

        with self._lock:
            existing = self._cache.setdefault(key, provider)
        if existing is not provider:
            # 并发下另一个线程先入池：保留已有实例，关闭本次多余连接
            try:
                provider.close()
            except Exception:
                pass
            return existing
        return provider

    def _fallback_local(
        self, task_type: str | None, *, timeout: float | None = None
    ) -> BaseProvider:
        """配置库不可用时的最后兜底：只回退本地 Ollama。"""
        import os

        from app.llm.providers import PROVIDER_SPECS

        model = (
            os.environ.get("PAPERFLOW_MODEL_MEDIUM")
            or os.environ.get("PAPERFLOW_MODEL_COMPLEX")
            or "qwen3:4b"
        ).strip() or "qwen3:4b"
        logger.warning(
            "模型配置库不可用，回退到本地 Ollama（task=%s, model=%s）", task_type, model
        )
        provider = build_provider(
            provider="ollama",
            model=model,
            base_url=PROVIDER_SPECS["ollama"].default_base_url,
            timeout=timeout or 300.0,
            config_id=None,
        )
        setattr(provider, "task_type", task_type or "default")
        return provider

    # ---------------------------- 视图 ---------------------------- #

    def describe(self) -> dict[str, Any]:
        """当前生效视图（**不含密钥**），供 /models/effective 与 Dashboard 使用。"""
        try:
            default = self.store.get_default(KIND_CHAT)
            tasks = self.service.get_bindings()["tasks"]
            return {
                "local_first": True,
                "cloud_auto_switch": False,
                "default": default.public_dict() if default else None,
                "tasks": tasks,
                "task_labels": TASK_TYPE_LABELS,
            }
        except Exception as exc:  # 配置库损坏不该让 /health 挂掉
            logger.warning("读取模型生效视图失败：%s", exc)
            return {
                "local_first": True,
                "cloud_auto_switch": False,
                "default": None,
                "tasks": {},
                "error": f"{type(exc).__name__}: {exc}",
            }


_router: ModelRouter | None = None
_router_lock = threading.Lock()


def get_model_router() -> ModelRouter:
    """进程级单例。"""
    global _router
    if _router is None:
        with _router_lock:
            if _router is None:
                _router = ModelRouter()
    return _router


def reset_model_router() -> None:
    """测试用：释放缓存并重建单例。"""
    global _router
    with _router_lock:
        if _router is not None:
            _router.invalidate()
        _router = None


__all__ = ["ModelRouter", "get_model_router", "reset_model_router"]
