"""Discovery 模块配置：统一从环境变量读取，源码中不出现任何密钥。

配置优先级：显式传参 > 环境变量 > `.env` 文件 > 内置默认值。
（`.env` 只在进程环境缺少该键时补位，不会覆盖已存在的环境变量。）

约定使用的环境变量
------------------
============================  ==========================================
变量名                        用途
============================  ==========================================
``S2_API_KEY``                Semantic Scholar API Key（无 Key 时公共池极易 429）
``PAPERFLOW_ALLOW_S2_ANONYMOUS``  是否允许无 Key 匿名访问 S2（默认否；置 1 可显式开启）
``OPENALEX_API_KEY``          OpenAlex API Key（可选；匿名可用但共享每日额度）
``OPENALEX_MAILTO``           OpenAlex 联系邮箱，进入 polite pool
``CROSSREF_MAILTO``           Crossref 联系邮箱，进入 polite pool
``PAPERFLOW_CONTACT_EMAIL``   通用联系邮箱（各源 mailto 的兜底值）
``PAPERFLOW_HTTP_TIMEOUT``    单请求超时秒数，默认 20
``PAPERFLOW_HTTP_RETRIES``    最大重试次数，默认 3
``PAPERFLOW_CANDIDATES_DIR``  候选论文保存目录，默认 ``data/candidates``
============================  ==========================================

绝对禁止：把任何 Key 写进源码、写进候选文件、写进日志。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CANDIDATES_DIR = PROJECT_ROOT / "data" / "candidates"
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"

#: 各源建议的最小请求间隔（秒）。依据各源公开的使用条款：
#: - arXiv 明确要求「两次请求之间间隔 3 秒」。
#: - Semantic Scholar 有 Key 时约 1 req/s；无 Key 走共享池，需更保守。
#: - OpenAlex 约 10 req/s（在此取 0.2s 更保守）；Crossref polite pool 约 1 req/s。
DEFAULT_MIN_INTERVALS: dict[str, float] = {
    "semantic_scholar": 1.2,
    "semantic_scholar_no_key": 3.5,
    "openalex": 0.25,
    "arxiv": 3.0,
    "crossref": 1.0,
    "openreview": 1.0,
}

#: 各源建议的单请求超时（秒）。arXiv 的查询接口在大数据量/高负载时可能十几秒才返回，
#: 统一 20s 容易误判为超时，故单独放宽。
DEFAULT_TIMEOUTS: dict[str, float] = {
    "semantic_scholar": 25.0,
    "openalex": 25.0,
    "arxiv": 45.0,
    "crossref": 25.0,
    "openreview": 25.0,
}


def load_env_file(path: Path = DEFAULT_ENV_FILE) -> int:
    """读取 `.env`（`KEY=VALUE`，支持 `#` 注释与引号），仅补位不覆盖。

    返回实际注入的键数量。无该文件时静默返回 0——不依赖 python-dotenv，
    避免为一个配置文件引入额外依赖。
    """
    if not path.exists():
        return 0

    injected = 0
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return 0

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if not key or key in os.environ:
            continue
        os.environ[key] = value
        injected += 1
    return injected


def _env_str(*names: str) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return None


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass
class DiscoveryConfig:
    """Discovery 运行期配置。

    所有字段均可通过环境变量覆盖；密钥只以「是否存在」的形式参与逻辑，
    不会出现在日志、候选文件或异常信息中。
    """

    #: Semantic Scholar API Key（None 表示匿名访问，速率受限）
    s2_api_key: str | None = None
    #: OpenAlex API Key（None 表示匿名，共享每日额度）
    openalex_api_key: str | None = None
    #: 联系邮箱（OpenAlex/Crossref polite pool 使用）
    contact_email: str | None = None

    #: 单次 HTTP 请求超时（秒）
    http_timeout: float = 20.0
    #: 最大重试次数（含 429/5xx/网络错误）
    http_max_retries: int = 3
    #: 指数退避基数（秒）
    backoff_base: float = 1.6
    #: 单次退避上限（秒），避免被 Retry-After 拖死
    backoff_cap: float = 30.0

    #: 各源最小请求间隔（秒），键见 `DEFAULT_MIN_INTERVALS`
    min_intervals: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_MIN_INTERVALS))

    #: 各源单请求超时（秒），键见 `DEFAULT_TIMEOUTS`
    source_timeouts: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_TIMEOUTS))

    #: 回答体大小上限（字节），防止异常响应占满内存
    max_response_bytes: int = 12 * 1024 * 1024

    #: 候选论文保存目录
    candidates_dir: Path = DEFAULT_CANDIDATES_DIR

    #: 是否允许匿名访问 Semantic Scholar。
    #: 默认**不允许**：2026-12-05 从本机实测匿名请求立刻 429
    #: （"Please wait and try again or apply for a key"），重试与降速都无法解决。
    #: 配置 S2_API_KEY 后此开关失效；无 Key 但确实要试匿名池时置 1。
    allow_s2_anonymous: bool = False

    @classmethod
    def from_env(cls) -> "DiscoveryConfig":
        """按「环境变量 > .env > 默认值」构造配置。"""
        load_env_file()

        contact = _env_str("PAPERFLOW_CONTACT_EMAIL", "OPENALEX_MAILTO", "CROSSREF_MAILTO")
        candidates = _env_str("PAPERFLOW_CANDIDATES_DIR")

        config = cls(
            s2_api_key=_env_str("S2_API_KEY", "SEMANTIC_SCHOLAR_API_KEY"),
            openalex_api_key=_env_str("OPENALEX_API_KEY"),
            contact_email=contact,
            http_timeout=_env_float("PAPERFLOW_HTTP_TIMEOUT", 20.0),
            http_max_retries=_env_int("PAPERFLOW_HTTP_RETRIES", 3),
            candidates_dir=Path(candidates) if candidates else DEFAULT_CANDIDATES_DIR,
            allow_s2_anonymous=_env_bool("PAPERFLOW_ALLOW_S2_ANONYMOUS", False),
        )
        return config

    # ---------------------------- 派生配置 ---------------------------- #

    @property
    def openalex_mailto(self) -> str | None:
        return _env_str("OPENALEX_MAILTO") or self.contact_email

    @property
    def crossref_mailto(self) -> str | None:
        return _env_str("CROSSREF_MAILTO") or self.contact_email

    def min_interval_for(self, source: str) -> float:
        """返回某个源的最小请求间隔。

        Semantic Scholar 在无 Key 时额外放慢，因为匿名请求共用全局池，
        高频请求会直接得到 429（实测匿名访问即返回 429）。
        """
        if source == "semantic_scholar" and not self.s2_api_key:
            return self.min_intervals.get(
                "semantic_scholar_no_key", DEFAULT_MIN_INTERVALS["semantic_scholar_no_key"]
            )
        return self.min_intervals.get(source, 1.0)

    def timeout_for(self, source: str) -> float:
        """返回某个源的单请求超时。

        优先使用源级默认值（arXiv 更宽松）；若通过 ``PAPERFLOW_HTTP_TIMEOUT``
        显式指定了全局超时，则以用户设置为准。
        """
        if os.environ.get("PAPERFLOW_HTTP_TIMEOUT"):
            return self.http_timeout
        return self.source_timeouts.get(source, self.http_timeout)

    def user_agent(self, source: str) -> str:
        """构造符合各源礼貌策略的 User-Agent（含联系方式）。"""
        base = f"PaperFlow/0.1 (discovery; {source})"
        if self.contact_email:
            return f"{base} mailto:{self.contact_email}"
        return base

    def describe(self) -> dict[str, object]:
        """可安全打印的配置摘要（密钥只显示是否配置）。"""
        return {
            "s2_api_key_configured": bool(self.s2_api_key),
            "openalex_api_key_configured": bool(self.openalex_api_key),
            "contact_email_configured": bool(self.contact_email),
            "http_timeout": self.http_timeout,
            "http_max_retries": self.http_max_retries,
            "candidates_dir": str(self.candidates_dir),
        }
