"""模型管理接口的请求/响应模型。

安全要点
--------
- ``api_key`` 使用 :class:`~pydantic.SecretStr`：即使对象被 repr/日志打印，
  也只会显示 ``**********``。
- 更新语义：字段未提供 = 保持原值；``api_key=""`` = 显式清除；``api_key=null`` = 保持。
- 响应模型只描述 ``data`` 形状，**永远不包含明文密钥**。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator


class ModelConfigCreate(BaseModel):
    """POST /api/v1/models"""

    provider: str = Field(min_length=1, max_length=40, description="供应商标识，见 /models/providers")
    model_name: str = Field(min_length=1, max_length=200, description="厂商侧模型名/端点 ID")
    kind: Literal["chat", "embedding"] = Field(default="chat", description="用途")
    display_name: str | None = Field(default=None, max_length=120)
    base_url: str | None = Field(default=None, max_length=500, description="留空用供应商默认")
    api_version: str | None = Field(default=None, max_length=50)
    api_key: SecretStr | None = Field(default=None, description="仅写入，不会回传")
    timeout_s: float | None = Field(default=None, ge=1, le=600)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=0, le=200_000)
    enabled: bool = True
    make_default: bool = False
    capabilities: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None

    @field_validator("provider")
    @classmethod
    def _normalize_provider(cls, value: str) -> str:
        return value.strip().lower()

    def to_payload(self) -> dict[str, Any]:
        """转成 Service 层入参；密钥在此解包一次。"""
        payload = self.model_dump(exclude_unset=False)
        secret = payload.pop("api_key", None)
        payload["api_key"] = secret.get_secret_value() if isinstance(secret, SecretStr) else None
        return payload


class ModelConfigUpdate(BaseModel):
    """PUT /api/v1/models/{config_id}（部分更新）"""

    provider: str | None = Field(default=None, min_length=1, max_length=40)
    model_name: str | None = Field(default=None, min_length=1, max_length=200)
    display_name: str | None = Field(default=None, max_length=120)
    base_url: str | None = Field(default=None, max_length=500)
    api_version: str | None = Field(default=None, max_length=50)
    api_key: SecretStr | None = Field(
        default=None, description="不传=保留；空串=清除；否则覆盖"
    )
    timeout_s: float | None = Field(default=None, ge=1, le=600)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=0, le=200_000)
    enabled: bool | None = None
    make_default: bool = False
    capabilities: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None

    @field_validator("provider")
    @classmethod
    def _normalize_provider(cls, value: str | None) -> str | None:
        return value.strip().lower() if value else value

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(exclude_unset=True)
        if "api_key" in payload:
            secret = payload["api_key"]
            if secret is None:
                payload["api_key"] = None
            elif isinstance(secret, SecretStr):
                payload["api_key"] = secret.get_secret_value()
        return payload


class DefaultModelRequest(BaseModel):
    """PUT /api/v1/models/default"""

    config_id: str = Field(min_length=1, max_length=64)


class TaskBindingRequest(BaseModel):
    """PUT /api/v1/models/tasks/{task_type}"""

    config_id: str | None = Field(
        default=None, max_length=64, description="null 表示解除绑定，回退到全局默认"
    )


class ModelConfigView(BaseModel):
    """对外视图（密钥只有掩码）。"""

    id: str
    provider: str
    kind: str
    model_name: str
    display_name: str
    base_url: str = ""
    api_version: str = ""
    timeout_s: float
    temperature: float
    max_tokens: int
    enabled: bool
    is_default: bool
    has_key: bool
    key_hint: str = ""
    capabilities: dict[str, Any] = Field(default_factory=dict)
    last_status: str = "unknown"
    last_checked: str = ""
    created_at: str = ""
    updated_at: str = ""


class ModelListData(BaseModel):
    items: list[ModelConfigView]
    total: int
    stats: dict[str, Any] = Field(default_factory=dict)
    providers: list[dict[str, Any]] = Field(default_factory=list)
