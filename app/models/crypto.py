"""模型 API Key 的本地加密存储。

策略（按优先级）
----------------
1. **Windows DPAPI**（``win32crypt.CryptProtectData``）：由操作系统按当前用户托管密钥，
   磁盘上没有独立主密钥文件；换机器/换用户无法解密（这是预期行为，重填即可）。
2. **Fernet**（``cryptography``）：非 Windows 或 DPAPI 不可用时使用。
   主密钥来源：环境变量 ``PAPERFLOW_MASTER_KEY``（urlsafe base64 32 字节），
   否则读/生成 ``data/api/.secret.key``（权限 600）。
   **禁止**把主密钥硬编码进源码。

密文自带前缀（``dpapi:v1:`` / ``fernet:v1:``），解密时按前缀选择后端，
便于后续迁移而不破坏历史密文。
"""

from __future__ import annotations

import base64
import os
import stat
from pathlib import Path

from app.discovery.config import PROJECT_ROOT

DPAPI_PREFIX = "dpapi:v1:"
FERNET_PREFIX = "fernet:v1:"

_KEY_FILE = PROJECT_ROOT / "data" / "api" / ".secret.key"


class CryptoError(RuntimeError):
    """加解密失败（消息中不含明文或密钥）。"""


def _try_dpapi():  # noqa: ANN202 - 返回模块或 None
    try:
        import win32crypt  # type: ignore

        return win32crypt
    except Exception:
        return None


def backend_name() -> str:
    """当前可用的加密后端（用于 API 展示与诊断，不含密钥）。"""
    return "dpapi" if _try_dpapi() is not None else "fernet"


def _fernet_key() -> bytes:
    env_key = (os.environ.get("PAPERFLOW_MASTER_KEY") or "").strip()
    if env_key:
        try:
            raw = base64.urlsafe_b64decode(env_key.encode("ascii"))
        except Exception as exc:
            raise CryptoError("PAPERFLOW_MASTER_KEY 不是合法的 base64 字符串") from exc
        if len(raw) != 32:
            raise CryptoError("PAPERFLOW_MASTER_KEY 解码后必须是 32 字节")
        return env_key.encode("ascii")

    if _KEY_FILE.exists():
        return _KEY_FILE.read_bytes().strip()

    from cryptography.fernet import Fernet

    key = Fernet.generate_key()
    _KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    _KEY_FILE.write_bytes(key)
    try:
        os.chmod(_KEY_FILE, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass  # Windows 上 chmod 语义有限，失败不阻塞
    return key


def encrypt(secret: str) -> str:
    """加密明文密钥，返回带后端前缀的字符串。空串原样返回。"""
    text = secret or ""
    if not text:
        return ""

    dpapi = _try_dpapi()
    if dpapi is not None:
        try:
            blob = dpapi.CryptProtectData(
                text.encode("utf-8"), "PaperFlow model API key", None, None, None, 0
            )
            return DPAPI_PREFIX + base64.b64encode(blob).decode("ascii")
        except Exception as exc:
            raise CryptoError(f"DPAPI 加密失败：{type(exc).__name__}") from exc

    from cryptography.fernet import Fernet

    try:
        token = Fernet(_fernet_key()).encrypt(text.encode("utf-8"))
    except CryptoError:
        raise
    except Exception as exc:
        raise CryptoError(f"Fernet 加密失败：{type(exc).__name__}") from exc
    return FERNET_PREFIX + token.decode("ascii")


def decrypt(blob: str) -> str:
    """解密密文。无法解密时抛 :class:`CryptoError`，不返回空值冒充成功。"""
    value = (blob or "").strip()
    if not value:
        return ""

    if value.startswith(DPAPI_PREFIX):
        dpapi = _try_dpapi()
        if dpapi is None:
            raise CryptoError("密文由 DPAPI 加密，但当前环境不可用（需同一 Windows 用户）")
        try:
            _description, data = dpapi.CryptUnprotectData(
                base64.b64decode(value[len(DPAPI_PREFIX) :]), None, None, None, 0
            )
            return data.decode("utf-8")
        except Exception as exc:
            raise CryptoError(
                "DPAPI 解密失败（密文可能来自其他用户/机器，请重新填写 API Key）"
            ) from exc

    if value.startswith(FERNET_PREFIX):
        from cryptography.fernet import Fernet, InvalidToken

        try:
            return Fernet(_fernet_key()).decrypt(
                value[len(FERNET_PREFIX) :].encode("ascii")
            ).decode("utf-8")
        except InvalidToken as exc:
            raise CryptoError("Fernet 解密失败（主密钥不匹配或密文损坏）") from exc
        except Exception as exc:
            raise CryptoError(f"Fernet 解密失败：{type(exc).__name__}") from exc

    raise CryptoError("未知的密文格式（缺少后端前缀）")


def mask(secret: str) -> str:
    """生成可展示的掩码提示（**不泄露完整密钥**）。

    - 长度 >= 12：保留前 4 后 4，例如 ``sk-a…3f9a``
    - 其他：统一 ``****``
    """
    text = secret or ""
    if not text:
        return ""
    if len(text) >= 12:
        return f"{text[:4]}…{text[-4:]}"
    return "****"


def is_encrypted(value: str) -> bool:
    return (value or "").startswith((DPAPI_PREFIX, FERNET_PREFIX))


__all__ = [
    "CryptoError",
    "DPAPI_PREFIX",
    "FERNET_PREFIX",
    "backend_name",
    "decrypt",
    "encrypt",
    "is_encrypted",
    "mask",
]
