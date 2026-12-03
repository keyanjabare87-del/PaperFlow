"""论文下载模块（阶段 2）。

职责：把 `app/discovery` 产出的**候选论文**变成**本地文件 + 入库登记 + 下载状态**。

边界：
    ✅ 合法开放获取 PDF 的获取、校验、哈希、去重、落盘、状态管理
    ❌ 不做 PDF 内容解析、不做向量化、不建第二套论文登记表、不改 `papers` 表结构

合规底线（代码层面硬编码，无开关）：
    - 不绕过付费墙 / 登录 / 访问控制（401/403/451 直接判 unavailable）
    - 拒绝侵权镜像站点（sci-hub / libgen 等）
    - 只从来源明确标记为开放获取、arXiv 官方地址或 CC 许可的链接下载
"""

from __future__ import annotations

__all__ = [
    "downloader",
    "pdf_validator",
    "download_manager",
    "download_service",
]
