"""下载编排：候选 → 合法 PDF → 校验 → 哈希 → 去重 → 入库登记 → 状态记录。

一条候选的完整流程
------------------
::

    ① 读取候选（PaperMetadata，来自 app/discovery）
    ② 解析可用 PDF 来源（按优先级：S2 → OpenAlex → arXiv → 出版商合法 OA）
    ③ 开放获取与合规校验（不满足直接 unavailable，不做任何绕过尝试）
    ④ 流式下载到 data/papers/.tmp/*.part
    ⑤ 校验 PDF 有效性（结构 + PyMuPDF 深检）
    ⑥ 计算 SHA256
    ⑦ 重复检测（先查 registry 已入库文件，再查历史下载记录）
    ⑧ 移动到正式目录（按年份/类型/期刊组织，但 SQLite 才是权威索引）
    ⑨ 通过 PaperRegistry 登记论文元数据（复用现有登记表，不新建）
    ⑩ 写入下载状态（成功/失败/不可用/无效/重复）

**不做的三件事**：不解析 PDF 内容、不建第二套论文登记表、不修改 `papers` 表结构。
"""

from __future__ import annotations

import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from ..discovery.schemas import (
    SOURCE_ARXIV,
    SOURCE_CROSSREF,
    SOURCE_OPENALEX,
    SOURCE_SEMANTIC_SCHOLAR,
    PaperMetadata,
)
from .config import DownloadConfig
from .download_manager import (
    DOWNLOADED,
    DUPLICATE,
    FAILED,
    INVALID_PDF,
    PENDING,
    TERMINAL_STATUSES,
    UNAVAILABLE,
    DownloadManager,
)
from .downloader import DownloadError, PdfDownloader, check_url_allowed
from .pdf_validator import PdfCheck, compute_sha256, validate_pdf

#: 允许作为「开放获取链接提供者」的来源（这四家都会自行判定 OA）
TRUSTED_PDF_SOURCES: frozenset[str] = frozenset(
    {SOURCE_SEMANTIC_SCHOLAR, SOURCE_OPENALEX, SOURCE_ARXIV, SOURCE_CROSSREF}
)

#: 判定「许可允许开放获取」的关键字（命中任一即视为 OA 许可）
_OA_LICENSE_KEYS: tuple[str, ...] = (
    "cc-by",
    "cc by",
    "cc0",
    "cc0-1.0",
    "creativecommons",
    "creative commons",
    "by-nc",
    "by-sa",
    "public domain",
    "publicdomain",
    "open access",
    "open-access",
)

#: arXiv 官方 PDF 地址模板
ARXIV_PDF_URL = "https://arxiv.org/pdf/{arxiv_id}"

#: 文件名里需要替换掉的字符（Windows 非法字符 + 控制字符）
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_SLUG_RE = re.compile(r"[^\w\u4e00-\u9fff-]+", re.UNICODE)

ProgressCallback = Callable[["DownloadResult"], None]


@dataclass
class PlannedDownload:
    """下载前的决策结果（尚未产生任何 I/O）。"""

    candidate_id: str
    title: str
    pdf_url: str | None = None
    download_source: str | None = None
    license: str | None = None
    #: 拒绝原因；为 None 表示允许下载
    blocked_reason: str | None = None

    @property
    def allowed(self) -> bool:
        return self.blocked_reason is None and bool(self.pdf_url)

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_id": self.candidate_id,
            "title": self.title,
            "pdf_url": self.pdf_url,
            "download_source": self.download_source,
            "license": self.license,
            "allowed": self.allowed,
            "blocked_reason": self.blocked_reason,
        }


@dataclass
class DownloadResult:
    """单篇下载的结果（无论成功失败都会返回，不抛异常给调用方）。"""

    candidate_id: str
    title: str
    #: download_manager 中的状态值
    status: str
    paper_id: str | None = None
    pdf_path: str | None = None
    pdf_url: str | None = None
    download_source: str | None = None
    license: str | None = None
    file_hash: str | None = None
    size_bytes: int = 0
    attempts: int = 0
    error_message: str = ""
    duplicate_of: str | None = None
    #: 是否因「已有有效结果/重试耗尽」而跳过实际下载
    skipped: bool = False
    #: 页数（深检可得）
    pages: int | None = None
    elapsed_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status in {DOWNLOADED, DUPLICATE}

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_id": self.candidate_id,
            "title": self.title,
            "status": self.status,
            "paper_id": self.paper_id,
            "pdf_path": self.pdf_path,
            "pdf_url": self.pdf_url,
            "download_source": self.download_source,
            "license": self.license,
            "file_hash": self.file_hash,
            "size_bytes": self.size_bytes,
            "attempts": self.attempts,
            "error_message": self.error_message,
            "duplicate_of": self.duplicate_of,
            "skipped": self.skipped,
            "pages": self.pages,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
        }


class DownloadService:
    """下载服务：对外只暴露「下这篇 / 下这一批 / 查状态」。"""

    def __init__(
        self,
        config: DownloadConfig | None = None,
        manager: DownloadManager | None = None,
        downloader: PdfDownloader | None = None,
        registry: object | None = None,
    ) -> None:
        self.config = config or DownloadConfig.from_env()
        self.manager = manager or DownloadManager(self.config.database_path)

        self.downloader = downloader or PdfDownloader(
            connect_timeout=self.config.connect_timeout,
            read_timeout=self.config.read_timeout,
            max_bytes=self.config.max_bytes,
            max_retries=self.config.max_retries,
            user_agent=self.config.user_agent,
        )

        if registry is None:
            # 与下载记录共用同一个数据库，确保 paper_id 可关联
            from data.database.paper_registry import PaperRegistry

            registry = PaperRegistry(self.config.database_path)
        self.registry = registry

        self.config.papers_dir.mkdir(parents=True, exist_ok=True)
        self.config.temp_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------- 决策层 ---------------------------- #

    def plan(self, paper: PaperMetadata) -> PlannedDownload:
        """决定「这篇应该从哪下、能不能下」，不产生任何网络或文件 I/O。"""
        plan = PlannedDownload(
            candidate_id=paper.paper_id,
            title=paper.title,
            license=paper.license,
        )

        url, source, license_text = self._resolve_url(paper)
        plan.pdf_url = url
        plan.download_source = source
        plan.license = license_text

        if not url:
            plan.blocked_reason = (
                "候选没有可用的开放获取 PDF 链接（既无 pdf_url，也无 arxiv_id）"
            )
            return plan

        try:
            check_url_allowed(url)
        except DownloadError as exc:
            plan.blocked_reason = exc.message
            return plan

        reason = self._authorization_reason(paper, source)
        if reason:
            plan.blocked_reason = reason
        return plan

    def _resolve_url(
        self, paper: PaperMetadata
    ) -> tuple[str | None, str | None, str | None]:
        """按「S2 → OpenAlex → arXiv → 出版商」优先级选择 PDF 地址。"""
        if paper.pdf_url and paper.pdf_url_source in (
            SOURCE_SEMANTIC_SCHOLAR,
            SOURCE_OPENALEX,
        ):
            return paper.pdf_url, paper.pdf_url_source, paper.license

        # arXiv 官方地址：按 ID 现构造，避免依赖候选里的链接是否过期
        if paper.arxiv_id:
            return (
                ARXIV_PDF_URL.format(arxiv_id=paper.arxiv_id),
                SOURCE_ARXIV,
                paper.license or "arxiv-default",
            )

        if paper.pdf_url:
            source = paper.pdf_url_source or "publisher"
            return paper.pdf_url, source, paper.license

        return None, None, paper.license

    @staticmethod
    def _authorization_reason(paper: PaperMetadata, source: str | None) -> str | None:
        """开放获取与合规校验。返回拒绝原因；None 表示允许。

        判定顺序（任一满足即允许）：
            1. 来源是 arXiv → arXiv 全站开放；
            2. 许可为 CC / public domain / open access；
            3. 来源元数据明确标记 ``is_open_access is True``（由 S2/OpenAlex 的 OA 判定给出）。

        明确拒绝：``is_open_access is False``；三者皆无（状态未知）。
        """
        if paper.is_open_access is False:
            return "来源明确标记为非开放获取（is_open_access=False），不下载"

        if source == SOURCE_ARXIV:
            return None

        if paper.license and is_open_license(paper.license):
            return None

        if paper.is_open_access is True:
            return None

        if paper.license:
            return (
                f"许可为 {paper.license!r}，无法确认允许开放获取下载；"
                "如需人工判断请先核对许可条款"
            )
        return "无法确认开放获取状态（is_open_access 未知且无许可信息），不下载"

    # ---------------------------- 执行层 ---------------------------- #

    def download(
        self,
        paper: PaperMetadata,
        force: bool = False,
        dry_run: bool = False,
        skip_if_in_library: bool | None = None,
    ) -> DownloadResult:
        """下载单篇候选。任何失败都体现为返回结果中的状态，不抛异常。"""
        started = time.monotonic()
        plan = self.plan(paper)

        self.manager.ensure(
            candidate_id=plan.candidate_id,
            title=plan.title,
            pdf_url=plan.pdf_url,
            download_source=plan.download_source,
            license_text=plan.license,
        )
        record = self.manager.get(plan.candidate_id) or {}

        skip_library = (
            self.config.skip_if_in_library if skip_if_in_library is None else skip_if_in_library
        )

        # ---- 短路判断：已有可用结果 / 无需重试 ----
        if self._should_skip(record, force, skip_library, paper):
            result = self._result_from_record(plan, record, started, True)
            if skip_library and paper.in_library and not result.error_message:
                result.error_message = (
                    "本地文献库已存在同标题论文，已跳过（--force 可强制下载）"
                )
            elif result.status == DOWNLOADED:
                result.error_message = "本地已有有效 PDF，跳过重复下载（--force 可强制重下）"
            elif result.status == FAILED:
                result.error_message = (
                    f"重试次数已达上限（{self.config.max_attempts}），需 --force 才会重试"
                )
            return result

        if dry_run:
            return DownloadResult(
                candidate_id=plan.candidate_id,
                title=plan.title,
                status=PENDING if plan.allowed else UNAVAILABLE,
                pdf_url=plan.pdf_url,
                download_source=plan.download_source,
                license=plan.license,
                error_message=plan.blocked_reason or "",
                skipped=True,
                elapsed_seconds=time.monotonic() - started,
            )

        # ---- 合规拒绝：直接判 unavailable，不发起请求 ----
        if not plan.allowed:
            self.manager.mark_failure(plan.candidate_id, UNAVAILABLE, plan.blocked_reason or "")
            return self._result_from_record(plan, self.manager.get(plan.candidate_id) or {}, started, False)

        attempts = self.manager.mark_downloading(plan.candidate_id)
        temp_path = self.config.temp_dir / f"{plan.candidate_id}.part"

        try:
            outcome = self.downloader.download(plan.pdf_url or "", temp_path)
        except DownloadError as exc:
            status = self._status_for_error(exc)
            self.manager.mark_failure(plan.candidate_id, status, exc.message)
            return self._result_from_record(
                plan, self.manager.get(plan.candidate_id) or {}, started, False
            )
        except Exception as exc:  # 兜底：不让单篇异常中断整批
            self.manager.mark_failure(
                plan.candidate_id, FAILED, f"{type(exc).__name__}: {exc}"
            )
            return self._result_from_record(
                plan, self.manager.get(plan.candidate_id) or {}, started, False
            )

        # ---- 校验 ----
        check = validate_pdf(temp_path)
        if not check.valid:
            _safe_unlink(temp_path)
            self.manager.mark_failure(
                plan.candidate_id, INVALID_PDF, check.reason, size_bytes=check.size_bytes
            )
            return self._result_from_record(
                plan, self.manager.get(plan.candidate_id) or {}, started, False
            )

        # ---- 哈希与去重 ----
        try:
            file_hash = compute_sha256(temp_path)
        except OSError as exc:
            _safe_unlink(temp_path)
            self.manager.mark_failure(plan.candidate_id, FAILED, f"计算哈希失败：{exc}")
            return self._result_from_record(
                plan, self.manager.get(plan.candidate_id) or {}, started, False
            )

        duplicate = self._find_duplicate(file_hash)
        if duplicate is not None:
            existing_path = duplicate.get("pdf_path")
            # 记录里说「已入库」，但文件已被外部删除 → 把本次下载放回原登记路径，
            # 让文献库自愈（否则会一直指向不存在的文件）
            if existing_path and not Path(existing_path).exists():
                restored = self._restore_missing(
                    plan, duplicate, temp_path, Path(existing_path), file_hash, check, started
                )
                if restored is not None:
                    return restored

            current = self.manager.get(plan.candidate_id) or {}
            # 「重复」只应表示内容与**另一篇**已入库论文相同。
            # 若命中的正是本篇自己上次下载的文件（--force 重下），
            # 应保持 downloaded，而不是把状态降级为 duplicate。
            if current.get("paper_id") and current.get("paper_id") == duplicate.get("paper_id"):
                _safe_unlink(temp_path)
                self.manager.mark_downloaded(
                    candidate_id=plan.candidate_id,
                    paper_id=str(duplicate["paper_id"]),
                    pdf_path=existing_path or current.get("pdf_path") or "",
                    file_hash=file_hash,
                    size_bytes=check.size_bytes,
                    download_source=plan.download_source,
                    license_text=plan.license,
                    pdf_url=plan.pdf_url,
                )
                result = self._result_from_record(
                    plan, self.manager.get(plan.candidate_id) or {}, started, False
                )
                result.pages = check.pages
                return result

            _safe_unlink(temp_path)
            self.manager.mark_duplicate(
                candidate_id=plan.candidate_id,
                duplicate_of=duplicate["paper_id"],
                file_hash=file_hash,
                pdf_path=duplicate.get("pdf_path"),
                size_bytes=duplicate.get("size_bytes") or check.size_bytes,
            )
            result = self._result_from_record(
                plan, self.manager.get(plan.candidate_id) or {}, started, False
            )
            result.pages = check.pages
            return result

        # ---- 落盘到正式目录 ----
        final_path = self.final_path(paper)
        try:
            final_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp_path, final_path)
        except OSError as exc:
            _safe_unlink(temp_path)
            self.manager.mark_failure(plan.candidate_id, FAILED, f"保存文件失败：{exc}")
            return self._result_from_record(
                plan, self.manager.get(plan.candidate_id) or {}, started, False
            )

        # ---- 登记到现有 PaperRegistry（不新建登记系统）----
        registration = self._register(paper, final_path, check)
        if not registration.get("success"):
            reason = registration.get("reason")
            if reason == "duplicate":
                # 并发竞态：另一个任务刚好登记了同一文件
                _safe_unlink(final_path)
                existing = registration.get("paper") or {}
                self.manager.mark_duplicate(
                    candidate_id=plan.candidate_id,
                    duplicate_of=existing.get("paper_id") or "",
                    file_hash=file_hash,
                    pdf_path=existing.get("file_path"),
                    size_bytes=check.size_bytes,
                )
                result = self._result_from_record(
                    plan, self.manager.get(plan.candidate_id) or {}, started, False
                )
                result.pages = check.pages
                return result

            _safe_unlink(final_path)
            self.manager.mark_failure(
                plan.candidate_id,
                FAILED,
                f"论文登记失败：{registration.get('error') or reason or 'unknown'}",
            )
            return self._result_from_record(
                plan, self.manager.get(plan.candidate_id) or {}, started, False
            )

        paper_id = (registration.get("paper") or {}).get("paper_id", "")
        self.manager.mark_downloaded(
            candidate_id=plan.candidate_id,
            paper_id=paper_id,
            pdf_path=final_path,
            file_hash=file_hash,
            size_bytes=check.size_bytes,
            download_source=plan.download_source,
            license_text=plan.license,
            pdf_url=plan.pdf_url,
        )

        result = self._result_from_record(
            plan, self.manager.get(plan.candidate_id) or {}, started, False
        )
        result.pages = check.pages
        result.attempts = attempts
        return result

    def download_many(
        self,
        papers: Sequence[PaperMetadata],
        workers: int | None = None,
        force: bool = False,
        dry_run: bool = False,
        progress: ProgressCallback | None = None,
    ) -> list[DownloadResult]:
        """批量下载。返回顺序与输入一致，单篇失败不影响其余。"""
        if not papers:
            return []

        concurrency = max(1, min(workers or self.config.workers, len(papers)))
        if dry_run or concurrency == 1:
            results: list[DownloadResult] = []
            for paper in papers:
                result = self.download(paper, force=force, dry_run=dry_run)
                results.append(result)
                if progress is not None:
                    progress(result)
            return results

        results = [None] * len(papers)  # type: list[DownloadResult | None]

        def run(index: int, paper: PaperMetadata) -> tuple[int, DownloadResult]:
            return index, self.download(paper, force=force)

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [pool.submit(run, index, paper) for index, paper in enumerate(papers)]
            for future in futures:
                index, result = future.result()
                results[index] = result
                if progress is not None:
                    progress(result)

        return [item for item in results if item is not None]

    def download_run(
        self,
        run_id: str,
        limit: int | None = None,
        **kwargs: object,
    ) -> list[DownloadResult]:
        """按候选检索记录（`data/candidates/*.json`）批量下载。"""
        from ..discovery.candidate_store import CandidateStore

        papers = CandidateStore().load_papers(run_id)
        if limit:
            papers = papers[: int(limit)]
        return self.download_many(papers, **kwargs)  # type: ignore[arg-type]

    # ---------------------------- 辅助 ---------------------------- #

    def _should_skip(
        self,
        record: dict,
        force: bool,
        skip_if_in_library: bool,
        paper: PaperMetadata,
    ) -> bool:
        """是否跳过本次下载（True=跳过）。

        跳过条件：
            - 显式要求跳过已入库论文，且候选确实已在本地库；
            - 已成功下载且文件仍在；
            - 已判定为重复；
            - 处于终态（unavailable / invalid_pdf）；
            - failed 且累计尝试已达上限。
        ``--force`` 会绕过全部跳过条件。
        """
        if skip_if_in_library and paper.in_library:
            return True

        status = (record or {}).get("download_status")
        if not status or force:
            return False

        if status == DOWNLOADED:
            pdf_path = record.get("pdf_path")
            # 文件被外部删除时重新下载，而不是永远认为「已完成」
            return bool(pdf_path) and Path(pdf_path).exists()

        if status == DUPLICATE:
            return True

        if status in TERMINAL_STATUSES:  # unavailable / invalid_pdf
            return True

        if status == FAILED:
            return int(record.get("attempts") or 0) >= self.config.max_attempts

        # downloading：可能是上次进程被杀，允许重试
        return False

    def _result_from_record(
        self,
        plan: PlannedDownload,
        record: dict,
        started: float,
        skipped: bool,
    ) -> DownloadResult:
        return DownloadResult(
            candidate_id=plan.candidate_id,
            title=plan.title,
            status=str(record.get("download_status") or "pending"),
            paper_id=record.get("paper_id"),
            pdf_path=record.get("pdf_path"),
            pdf_url=record.get("pdf_url") or plan.pdf_url,
            download_source=record.get("download_source") or plan.download_source,
            license=record.get("license") or plan.license,
            file_hash=record.get("file_hash"),
            size_bytes=int(record.get("size_bytes") or 0),
            attempts=int(record.get("attempts") or 0),
            error_message=str(record.get("error_message") or ""),
            duplicate_of=record.get("duplicate_of"),
            skipped=skipped,
            elapsed_seconds=time.monotonic() - started,
        )

    @staticmethod
    def _status_for_error(exc: DownloadError) -> str:
        if exc.kind == "unavailable":
            return UNAVAILABLE
        if exc.kind == "invalid_pdf":
            return INVALID_PDF
        return FAILED

    def _find_duplicate(self, file_hash: str) -> dict | None:
        """先在已入库论文里查同哈希，再查历史下载记录。"""
        try:
            existing = self.registry.find_by_hash(file_hash)
        except Exception:
            existing = None
        if existing:
            return {
                "paper_id": existing.get("paper_id"),
                "pdf_path": existing.get("file_path"),
                "size_bytes": None,
            }

        record = self.manager.find_by_hash(file_hash)
        if record:
            # 只在指向已入库论文时才算重复；否则无从谈起
            if not record.get("paper_id"):
                return None
            return {
                "paper_id": record.get("paper_id"),
                "pdf_path": record.get("pdf_path"),
                "size_bytes": record.get("size_bytes"),
            }
        return None

    def _restore_missing(
        self,
        plan: PlannedDownload,
        duplicate: dict,
        temp_path: Path,
        existing_path: Path,
        file_hash: str,
        check: PdfCheck,
        started: float,
    ) -> DownloadResult | None:
        """把新下载的文件放回「已登记但文件缺失」的路径，实现文献库自愈。

        返回 None 表示修复失败（调用方回退到常规重复处理）。
        """
        try:
            existing_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp_path, existing_path)
        except OSError:
            _safe_unlink(temp_path)
            return None

        self.manager.mark_downloaded(
            candidate_id=plan.candidate_id,
            paper_id=duplicate.get("paper_id") or "",
            pdf_path=existing_path,
            file_hash=file_hash,
            size_bytes=check.size_bytes,
            download_source=plan.download_source,
            license_text=plan.license,
            pdf_url=plan.pdf_url,
        )
        result = self._result_from_record(
            plan, self.manager.get(plan.candidate_id) or {}, started, False
        )
        result.pages = check.pages
        result.error_message = ""  # 修复成功，不是错误
        return result

    def _register(self, paper: PaperMetadata, final_path: Path, check: PdfCheck) -> dict:
        """调用现有 PaperRegistry 登记（复用其哈希、ID 与去重逻辑）。"""
        try:
            from app.discovery.sci import extract_issn_candidates

            issns = extract_issn_candidates({"issn": paper.issn, "publication": paper.publication or ""})
            issn_value = paper.issn or (f"{issns[0][:4]}-{issns[0][4:]}" if issns and len(issns[0]) == 8 else (issns[0] if issns else ""))
            eissn_value = paper.eissn or ""
            source = "+".join(paper.sources or ([paper.source] if paper.source else [])) or "search_unknown"
            return self.registry.register_paper(
                title=paper.title or final_path.stem,
                file_path=str(final_path),
                authors=", ".join(paper.authors[:20]),
                year=paper.year,
                abstract=paper.abstract or "",
                keywords=", ".join(paper.keywords[:20]),
                category="",
                total_pages=check.pages or 0,
                publication=paper.publication or "",
                issn=issn_value,
                eissn=eissn_value,
                doi=paper.doi or "",
                arxiv_id=paper.arxiv_id or "",
                metadata_sources={
                    field: source for field, value in {
                        "title": paper.title, "authors": paper.authors, "year": paper.year,
                        "publication": paper.publication, "issn": issn_value,
                        "eissn": eissn_value,
                        "doi": paper.doi, "arxiv_id": paper.arxiv_id,
                    }.items() if value
                },
                metadata_conflicts=paper.field_conflicts or {},
            )
        except Exception as exc:
            return {"success": False, "error": f"{type(exc).__name__}: {exc}"}

    def final_path(self, paper: PaperMetadata) -> Path:
        """按布局规则生成落盘路径。

        目录只是**物理组织方式**，权威索引始终是 SQLite：
        即使手工移动文件，只需更新 ``pdf_path``，不依赖目录结构推断。
        """
        layout = self.config.layout
        if layout == "flat":
            sub = ""
        elif layout == "type":
            sub = _safe_segment(paper.publication_type or "unknown")
        elif layout == "publication":
            sub = _safe_segment(paper.publication or "unknown")
        else:  # year
            sub = str(paper.year or "unknown")

        filename = f"{_slug(paper.title)[:80] or 'paper'}_{paper.paper_id.replace('C-', '')}.pdf"
        return self.config.papers_dir / sub / filename if sub else self.config.papers_dir / filename

    # ---------------------------- 状态查询 ---------------------------- #

    def status(self, candidate_id: str | None = None) -> dict[str, object]:
        """查询单篇状态或整体统计。"""
        if candidate_id:
            record = self.manager.get(candidate_id)
            return {"found": record is not None, "record": record}
        return {
            "total": self.manager.total(),
            "by_status": self.manager.stats(),
            "papers_dir": str(self.config.papers_dir),
            "database": str(self.config.database_path),
        }

    def retry_failed(self, limit: int = 100, **kwargs: object) -> list[DownloadResult]:
        """重试处于 ``failed`` 的记录。

        重试需要候选原文（标题/链接/许可），因此从候选存档（`data/candidates/`）回读；
        找不到对应候选存档的记录无法重试，会在结果中跳过。
        """
        from ..discovery.candidate_store import CandidateStore

        store = CandidateStore()
        wanted = {
            record["candidate_id"]
            for record in self.manager.list_records(status=FAILED, limit=limit)
        }
        if not wanted:
            return []

        papers: list[PaperMetadata] = []
        for run in store.list_runs():
            for paper in store.load_papers(run["run_id"]):
                if paper.paper_id in wanted:
                    papers.append(paper)
                    wanted.discard(paper.paper_id)
            if not wanted:
                break

        return self.download_many(papers, force=True, **kwargs)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #


def is_open_license(license_text: str | None) -> bool:
    """判断许可标识是否属于开放获取许可（CC / public domain / open access）。"""
    if not license_text:
        return False
    lowered = license_text.strip().lower()
    return any(key in lowered for key in _OA_LICENSE_KEYS)


def _slug(text: str) -> str:
    """把标题转成安全文件名片段（保留中文，替换非法字符）。"""
    value = unicodedata.normalize("NFKC", text or "").strip().lower()
    value = _SLUG_RE.sub("-", value)
    value = re.sub(r"-{2,}", "-", value).strip("-")
    return value


def _safe_segment(text: str) -> str:
    """目录名净化：去掉路径分隔符与非法字符。"""
    value = _UNSAFE_FILENAME_RE.sub("-", str(text or "")).strip(" .")
    return value[:60] or "unknown"


def _safe_unlink(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass
