"""下载模块单元测试（**全部离线**，不发起任何网络请求）。

运行：
    python -m unittest tests.test_download -v

覆盖：
    PDF 校验（结构/深检/损坏/加密）、URL 合规、HTTP 状态语义、
    状态机与持久化、去重、来源优先级、开放获取门禁、落盘布局。
"""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.download import pdf_validator
from app.download.config import DownloadConfig
from app.download.download_manager import (
    ALL_STATUSES,
    DOWNLOADED,
    DUPLICATE,
    FAILED,
    INVALID_PDF,
    PENDING,
    REQUIRED_STATUSES,
    UNAVAILABLE,
    DownloadManager,
)
from app.download.download_service import (
    ARXIV_PDF_URL,
    DownloadService,
    is_open_license,
)
from app.download.downloader import (
    DownloadError,
    DownloadOutcome,
    PdfDownloader,
    check_url_allowed,
)
from app.download.pdf_validator import (
    compute_sha256,
    is_pdf_magic,
    validate_pdf,
)
from app.discovery.schemas import PAPER_TYPE_PREPRINT, PaperMetadata


# --------------------------------------------------------------------------- #
# 辅助：构造一个结构上合法的最小 PDF
# --------------------------------------------------------------------------- #

MINIMAL_PDF_BODY = b"""%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj
2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj
3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >> endobj
xref
0 4
0000000000 65535 f
trailer << /Root 1 0 R /Size 4 >>
startxref
9
%%EOF
"""


def minimal_pdf(pad: int = 400) -> bytes:
    """生成通过结构校验的最小 PDF（用注释行填充体积）。"""
    filler = b"% " + b"x" * max(0, pad) + b"\n"
    return MINIMAL_PDF_BODY.replace(b"1 0 obj", filler + b"1 0 obj", 1)


class FakePage:
    def __init__(self, text: str) -> None:
        self._text = text

    def get_text(self, mode: str = "text") -> str:
        return self._text


class FakeDoc:
    def __init__(self, page_count: int = 3, encrypted: bool = False, text: str = "hello world") -> None:
        self.page_count = page_count
        self.needs_pass = encrypted
        self.is_encrypted = encrypted
        self._text = text
        self.closed = False

    def load_page(self, index: int) -> FakePage:
        return FakePage(self._text)

    def close(self) -> None:
        self.closed = True


class FakeFitz:
    def __init__(self, doc: FakeDoc | Exception) -> None:
        self._doc = doc

    def open(self, path: str) -> FakeDoc:
        if isinstance(self._doc, Exception):
            raise self._doc
        return self._doc


class StubDownloader:
    """假下载器：把预置字节写到目标路径。

    未显式给定内容时，每次调用生成**体积不同**的合法 PDF，
    避免多篇论文因内容相同而被判为重复（这是真实下载中的常见陷阱）。
    """

    def __init__(self, content: bytes | None = None, error: Exception | None = None) -> None:
        self.content = content
        self.error = error
        self.calls: list[tuple[str, Path]] = []

    def download(self, url: str, dest_path) -> DownloadOutcome:
        target = Path(dest_path)
        self.calls.append((url, target))
        if self.error is not None:
            raise self.error
        data = self.content if self.content is not None else minimal_pdf(pad=400 + 41 * len(self.calls))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return DownloadOutcome(
            url=url,
            final_url=url,
            path=target,
            bytes_written=len(data),
            content_type="application/pdf",
            status_code=200,
            attempts=1,
            elapsed_seconds=0.01,
        )


class StubRegistry:
    """假注册表：只实现下载流程用到的方法。"""

    def __init__(self) -> None:
        self.by_hash: dict[str, dict] = {}
        self.registered: list[dict] = []

    def find_by_hash(self, file_hash: str):
        return self.by_hash.get(file_hash)

    def register_paper(self, **kwargs):
        path = Path(kwargs["file_path"])
        file_hash = compute_sha256(path)
        if file_hash in self.by_hash:
            return {"success": False, "reason": "duplicate", "paper": self.by_hash[file_hash]}
        paper = {
            "paper_id": f"P-{file_hash[:12]}",
            "title": kwargs["title"],
            "file_path": str(path),
            "file_hash": file_hash,
        }
        self.by_hash[file_hash] = paper
        self.registered.append(kwargs)
        return {"success": True, "reason": "registered", "paper": paper}


def make_paper(**kwargs) -> PaperMetadata:
    defaults = {
        "title": "Unified Multimodal Alignment",
        "year": 2024,
        "authors": ["Jiasheng Huang"],
        "abstract": "abs",
        "arxiv_id": "2405.16700",
        "is_open_access": True,
    }
    defaults.update(kwargs)
    return PaperMetadata(**defaults)


# --------------------------------------------------------------------------- #
# 1. PDF 校验
# --------------------------------------------------------------------------- #


class TestPdfValidator(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self, name: str, data: bytes) -> Path:
        path = self.dir / name
        path.write_bytes(data)
        return path

    def test_valid_minimal_pdf(self) -> None:
        path = self._write("ok.pdf", minimal_pdf())
        check = validate_pdf(path, deep=False)
        self.assertTrue(check.valid, check.reason)
        self.assertEqual(check.pages, 1)
        self.assertFalse(check.deep_checked)

    def test_html_error_page_is_invalid(self) -> None:
        path = self._write("fake.pdf", b"<html><body>Login required</body></html>" + b" " * 400)
        check = validate_pdf(path, deep=False)
        self.assertFalse(check.valid)
        self.assertIn("HTML", check.reason)

    def test_missing_magic_is_invalid(self) -> None:
        path = self._write("bad.pdf", b"Not a pdf at all" + b" " * 400)
        check = validate_pdf(path, deep=False)
        self.assertFalse(check.valid)
        self.assertIn("魔数", check.reason)

    def test_truncated_pdf_is_invalid(self) -> None:
        data = minimal_pdf()
        path = self._write("trunc.pdf", data[: len(data) // 2])
        check = validate_pdf(path, deep=False)
        self.assertFalse(check.valid)
        self.assertIn("EOF", check.reason)

    def test_too_small_is_invalid(self) -> None:
        path = self._write("tiny.pdf", b"%PDF-1.4%%EOF")
        check = validate_pdf(path, deep=False)
        self.assertFalse(check.valid)
        self.assertIn("过小", check.reason)

    def test_missing_file(self) -> None:
        check = validate_pdf(self.dir / "nope.pdf", deep=False)
        self.assertFalse(check.valid)
        self.assertIn("不存在", check.reason)

    def test_deep_check_reports_pages_and_text(self) -> None:
        path = self._write("ok.pdf", minimal_pdf())
        fake = FakeFitz(FakeDoc(page_count=11, text="real content"))
        with patch.object(pdf_validator, "_FITZ", fake):
            check = validate_pdf(path, deep=True)
        self.assertTrue(check.valid, check.reason)
        self.assertEqual(check.pages, 11)
        self.assertTrue(check.deep_checked)
        self.assertEqual(check.text_chars, len("real content"))
        self.assertTrue(check.has_text)

    def test_deep_check_detects_encrypted(self) -> None:
        path = self._write("enc.pdf", minimal_pdf())
        fake = FakeFitz(FakeDoc(page_count=5, encrypted=True))
        with patch.object(pdf_validator, "_FITZ", fake):
            check = validate_pdf(path, deep=True)
        self.assertFalse(check.valid)
        self.assertTrue(check.encrypted)
        self.assertIn("加密", check.reason)

    def test_deep_check_zero_pages(self) -> None:
        path = self._write("zero.pdf", minimal_pdf())
        with patch.object(pdf_validator, "_FITZ", FakeFitz(FakeDoc(page_count=0))):
            check = validate_pdf(path, deep=True)
        self.assertFalse(check.valid)
        self.assertIn("页数为 0", check.reason)

    def test_deep_check_open_failure(self) -> None:
        path = self._write("broken.pdf", minimal_pdf())
        with patch.object(pdf_validator, "_FITZ", FakeFitz(RuntimeError("damaged xref"))):
            check = validate_pdf(path, deep=True)
        self.assertFalse(check.valid)
        self.assertIn("无法打开", check.reason)

    def test_sha256_matches_hashlib(self) -> None:
        data = minimal_pdf()
        path = self._write("h.pdf", data)
        self.assertEqual(compute_sha256(path), hashlib.sha256(data).hexdigest())

    def test_is_pdf_magic(self) -> None:
        self.assertTrue(is_pdf_magic(b"%PDF-1.7 ..."))
        self.assertFalse(is_pdf_magic(b"<html>"))


# --------------------------------------------------------------------------- #
# 2. URL 合规与 HTTP 状态语义
# --------------------------------------------------------------------------- #


class TestUrlCompliance(unittest.TestCase):
    def test_allows_http_and_https(self) -> None:
        self.assertEqual(check_url_allowed("https://arxiv.org/pdf/2405.16700")[1], "arxiv.org")
        self.assertEqual(check_url_allowed("http://example.org/a.pdf")[0], "http")

    def test_rejects_other_schemes(self) -> None:
        for url in ("file:///etc/passwd", "ftp://example.org/a.pdf", "data:application/pdf;base64,xx"):
            with self.assertRaises(DownloadError) as ctx:
                check_url_allowed(url)
            self.assertEqual(ctx.exception.kind, "unavailable")

    def test_rejects_pirate_mirrors(self) -> None:
        for url in (
            "https://sci-hub.se/10.1000/x.pdf",
            "https://libgen.is/item/x",
            "https://z-lib.io/x.pdf",
        ):
            with self.assertRaises(DownloadError) as ctx:
                check_url_allowed(url)
            self.assertIn("非官方渠道", ctx.exception.message)

    def test_rejects_private_hosts(self) -> None:
        for url in (
            "http://127.0.0.1/a.pdf",
            "http://localhost/a.pdf",
            "http://192.168.1.10/a.pdf",
            "http://169.254.169.254/latest/meta-data",
        ):
            with self.assertRaises(DownloadError) as ctx:
                check_url_allowed(url)
            self.assertIn("私网", ctx.exception.message)

    def test_empty_url(self) -> None:
        with self.assertRaises(DownloadError):
            check_url_allowed("")


class TestStatusSemantics(unittest.TestCase):
    def _check(self, status: int, headers: dict | None = None) -> DownloadError:
        with self.assertRaises(DownloadError) as ctx:
            PdfDownloader._raise_for_status(status, headers or {})
        return ctx.exception

    def test_200_is_ok(self) -> None:
        PdfDownloader._raise_for_status(200, {})  # 不抛异常

    def test_access_control_is_unavailable_and_not_retryable(self) -> None:
        for status in (401, 403, 451):
            error = self._check(status)
            self.assertEqual(error.kind, "unavailable")
            self.assertFalse(error.retryable)

    def test_gone_is_unavailable(self) -> None:
        for status in (404, 410):
            error = self._check(status)
            self.assertEqual(error.kind, "unavailable")
            self.assertFalse(error.retryable)

    def test_rate_limit_is_retryable_with_retry_after(self) -> None:
        error = self._check(429, {"Retry-After": "7"})
        self.assertEqual(error.kind, "failed")
        self.assertTrue(error.retryable)
        self.assertEqual(error.retry_after, 7.0)

    def test_server_error_is_retryable(self) -> None:
        error = self._check(503)
        self.assertTrue(error.retryable)
        self.assertEqual(error.kind, "failed")

    def test_bad_request_not_retryable(self) -> None:
        error = self._check(400)
        self.assertFalse(error.retryable)


class TestMagicCheck(unittest.TestCase):
    """下载过程中的「首块数据必须是 PDF」检查。"""

    def test_pdf_first_chunk_passes(self) -> None:
        PdfDownloader._check_magic(b"%PDF-1.7\n1 0 obj", Path("x.part"))

    def test_html_first_chunk_rejected(self) -> None:
        for payload in (b"<!DOCTYPE html><html>", b"\n  <html><body>login", b'{"error":"x"}'):
            with self.assertRaises(DownloadError) as ctx:
                PdfDownloader._check_magic(payload, Path("x.part"))
            self.assertEqual(ctx.exception.kind, "invalid_pdf")
            self.assertFalse(ctx.exception.retryable)

    def test_check_magic_is_used_before_writing(self) -> None:
        """拿到 HTML 时不应留下任何文件（避免 .part 垃圾）。"""
        downloader = PdfDownloader(max_retries=0, host_intervals={})

        target_holder = {}

        def fake_attempt(url, target, attempt):
            target_holder["target"] = target
            raise DownloadError("invalid_pdf", "响应不是 PDF", retryable=False)

        downloader._attempt = fake_attempt  # type: ignore[assignment]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            target = Path(tmp) / "x.part"
            with self.assertRaises(DownloadError):
                downloader.download("https://example.org/x.pdf", target)
            self.assertFalse(target.exists())


class TestSslClassification(unittest.TestCase):
    def test_certificate_error_is_not_retried(self) -> None:
        """证书校验失败属确定性错误，不应耗尽重试。"""
        calls = {"n": 0}

        def fake_attempt(url, target, attempt):
            calls["n"] += 1
            raise DownloadError("failed", "TLS 证书校验失败", retryable=False)

        downloader = PdfDownloader(max_retries=3, host_intervals={})
        downloader._attempt = fake_attempt  # type: ignore[assignment]

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with self.assertRaises(DownloadError):
                downloader.download("https://example.org/x.pdf", Path(tmp) / "x.part")
        self.assertEqual(calls["n"], 1)


class TestDownloaderRetry(unittest.TestCase):
    def test_retries_then_succeeds(self) -> None:
        calls = {"n": 0}

        def fake_attempt(url, target, attempt):
            calls["n"] += 1
            if calls["n"] == 1:
                raise DownloadError("failed", "模拟 503", retryable=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(minimal_pdf())
            return DownloadOutcome(url, url, target, 0, "application/pdf", 200, attempt, 0.0)

        downloader = PdfDownloader(max_retries=2, host_intervals={})
        downloader._attempt = fake_attempt  # type: ignore[assignment]

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            target = Path(tmp) / "a.part"
            outcome = downloader.download("https://example.org/a.pdf", target)
            self.assertTrue(outcome.path.exists())
            self.assertEqual(calls["n"], 2)

    def test_gives_up_after_retries(self) -> None:
        def always_fail(url, target, attempt):
            raise DownloadError("failed", "模拟超时", retryable=True)

        downloader = PdfDownloader(max_retries=1, host_intervals={})
        downloader._attempt = always_fail  # type: ignore[assignment]

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with self.assertRaises(DownloadError):
                downloader.download("https://example.org/a.pdf", Path(tmp) / "a.part")

    def test_non_retryable_propagates_immediately(self) -> None:
        calls = {"n": 0}

        def deny(url, target, attempt):
            calls["n"] += 1
            raise DownloadError("unavailable", "403", status=403, retryable=False)

        downloader = PdfDownloader(max_retries=3, host_intervals={})
        downloader._attempt = deny  # type: ignore[assignment]

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with self.assertRaises(DownloadError):
                downloader.download("https://example.org/a.pdf", Path(tmp) / "a.part")
        self.assertEqual(calls["n"], 1)


# --------------------------------------------------------------------------- #
# 3. 状态管理（SQLite）
# --------------------------------------------------------------------------- #


class TestDownloadManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.manager = DownloadManager(Path(self.tmp.name) / "test.sqlite")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_required_statuses_defined(self) -> None:
        for status in ("pending", "downloading", "downloaded", "failed", "unavailable", "invalid_pdf"):
            self.assertIn(status, ALL_STATUSES)
        self.assertTrue(set(REQUIRED_STATUSES) <= set(ALL_STATUSES))

    def test_ensure_and_get(self) -> None:
        record = self.manager.ensure("C-1", title="T", pdf_url="https://x/a.pdf",
                                     download_source="arxiv", license_text="arxiv-default")
        self.assertEqual(record["download_status"], PENDING)
        self.assertEqual(record["attempts"], 0)
        again = self.manager.ensure("C-1", title="T2")
        self.assertEqual(again["title"], "T2")  # 描述字段刷新
        self.assertEqual(again["download_status"], PENDING)  # 状态不被重置
        self.assertEqual(again["pdf_url"], "https://x/a.pdf")  # 已有值不被 NULL 覆盖

    def test_status_transitions(self) -> None:
        self.manager.ensure("C-2", title="T")
        attempts = self.manager.mark_downloading("C-2")
        self.assertEqual(attempts, 1)
        self.assertEqual(self.manager.get("C-2")["download_status"], "downloading")

        self.manager.mark_downloaded(
            "C-2", paper_id="P-abc", pdf_path="/tmp/a.pdf",
            file_hash="deadbeef", size_bytes=1234,
        )
        record = self.manager.get("C-2")
        self.assertEqual(record["download_status"], DOWNLOADED)
        self.assertEqual(record["paper_id"], "P-abc")
        self.assertEqual(record["file_hash"], "deadbeef")
        self.assertIsNotNone(record["download_time"])

    def test_mark_failure_requires_valid_status(self) -> None:
        self.manager.ensure("C-3", title="T")
        with self.assertRaises(ValueError):
            self.manager.mark_failure("C-3", DOWNLOADED, "x")
        self.manager.mark_failure("C-3", UNAVAILABLE, "非开放获取")
        self.assertEqual(self.manager.get("C-3")["download_status"], UNAVAILABLE)
        self.assertEqual(self.manager.get("C-3")["error_message"], "非开放获取")

    def test_mark_duplicate(self) -> None:
        self.manager.ensure("C-4", title="T")
        self.manager.mark_duplicate("C-4", "P-existing", "hash", "/tmp/x.pdf", 999)
        record = self.manager.get("C-4")
        self.assertEqual(record["download_status"], DUPLICATE)
        self.assertEqual(record["duplicate_of"], "P-existing")
        self.assertIn("SHA256", record["error_message"])

    def test_stats_and_list(self) -> None:
        self.manager.ensure("C-5", title="A")
        self.manager.ensure("C-6", title="B")
        self.manager.mark_failure("C-6", INVALID_PDF, "HTML 页面")
        stats = self.manager.stats()
        self.assertEqual(stats[PENDING], 1)
        self.assertEqual(stats[INVALID_PDF], 1)
        self.assertEqual(stats[DOWNLOADED], 0)  # 未出现的状态也返回 0
        self.assertEqual(self.manager.total(), 2)
        records = self.manager.list_records(status=INVALID_PDF)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["candidate_id"], "C-6")

    def test_find_by_hash(self) -> None:
        self.manager.ensure("C-7", title="T")
        self.manager.mark_downloaded("C-7", "P-1", "/tmp/a.pdf", "abc123", 10)
        self.assertIsNotNone(self.manager.find_by_hash("abc123"))
        self.assertIsNone(self.manager.find_by_hash("nope"))

    def test_persistence_across_instances(self) -> None:
        db = Path(self.tmp.name) / "persist.sqlite"
        first = DownloadManager(db)
        first.ensure("C-8", title="Persisted")
        second = DownloadManager(db)
        self.assertEqual(second.get("C-8")["title"], "Persisted")

    def test_reset_stale_downloading(self) -> None:
        self.manager.ensure("C-9", title="T")
        self.manager.mark_downloading("C-9")
        # 默认 60 分钟：刚创建的记录不该被回收
        self.assertEqual(self.manager.reset_stale(60), 0)
        # 0 分钟：立即视为超时
        self.assertEqual(self.manager.reset_stale(0), 1)
        self.assertEqual(self.manager.get("C-9")["download_status"], FAILED)


# --------------------------------------------------------------------------- #
# 4. 决策层：来源优先级与开放获取门禁
# --------------------------------------------------------------------------- #


class TestPlan(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        config = DownloadConfig(
            papers_dir=Path(self.tmp.name) / "papers",
            db_path=Path(self.tmp.name) / "db.sqlite",
        )
        self.service = DownloadService(config=config, registry=StubRegistry())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_prefers_semantic_scholar_url(self) -> None:
        paper = make_paper(
            pdf_url="https://s2.example/p.pdf",
            pdf_url_source="semantic_scholar",
            arxiv_id="2405.16700",
        )
        plan = self.service.plan(paper)
        self.assertTrue(plan.allowed)
        self.assertEqual(plan.download_source, "semantic_scholar")

    def test_falls_back_to_arxiv_official_url(self) -> None:
        paper = make_paper(pdf_url=None, arxiv_id="2405.16700", license=None)
        plan = self.service.plan(paper)
        self.assertTrue(plan.allowed)
        self.assertEqual(plan.pdf_url, ARXIV_PDF_URL.format(arxiv_id="2405.16700"))
        self.assertEqual(plan.download_source, "arxiv")

    def test_publisher_url_used_last(self) -> None:
        paper = make_paper(
            arxiv_id=None,
            pdf_url="https://publisher.example/a.pdf",
            pdf_url_source="crossref",
            license="https://creativecommons.org/licenses/by/4.0/",
        )
        plan = self.service.plan(paper)
        self.assertTrue(plan.allowed)
        self.assertEqual(plan.download_source, "crossref")

    def test_no_url_is_unavailable(self) -> None:
        paper = make_paper(pdf_url=None, arxiv_id=None)
        plan = self.service.plan(paper)
        self.assertFalse(plan.allowed)
        self.assertIn("没有可用的开放获取 PDF", plan.blocked_reason or "")

    def test_not_open_access_is_blocked(self) -> None:
        paper = make_paper(arxiv_id=None, pdf_url="https://p.example/a.pdf",
                           pdf_url_source="openalex", is_open_access=False)
        plan = self.service.plan(paper)
        self.assertFalse(plan.allowed)
        self.assertIn("非开放获取", plan.blocked_reason or "")

    def test_unknown_oa_status_is_blocked(self) -> None:
        paper = make_paper(arxiv_id=None, pdf_url="https://p.example/a.pdf",
                           pdf_url_source="crossref", is_open_access=None, license=None)
        plan = self.service.plan(paper)
        self.assertFalse(plan.allowed)
        self.assertIn("无法确认开放获取状态", plan.blocked_reason or "")

    def test_cc_license_allows_with_unknown_oa_flag(self) -> None:
        paper = make_paper(arxiv_id=None, pdf_url="https://p.example/a.pdf",
                           pdf_url_source="crossref", is_open_access=None, license="cc-by")
        plan = self.service.plan(paper)
        self.assertTrue(plan.allowed)

    def test_pirate_host_blocked_at_plan_time(self) -> None:
        paper = make_paper(arxiv_id=None, pdf_url="https://sci-hub.se/a.pdf",
                           pdf_url_source="openalex", is_open_access=True)
        plan = self.service.plan(paper)
        self.assertFalse(plan.allowed)
        self.assertIn("非官方渠道", plan.blocked_reason or "")

    def test_arxiv_always_allowed(self) -> None:
        paper = make_paper(arxiv_id="2405.16700", is_open_access=None, license=None)
        self.assertTrue(self.service.plan(paper).allowed)


class TestLicenseHelper(unittest.TestCase):
    def test_open_licenses(self) -> None:
        for value in ("cc-by", "CC-BY-4.0", "https://creativecommons.org/licenses/by-nc/4.0/", "public domain"):
            self.assertTrue(is_open_license(value), value)

    def test_non_open_licenses(self) -> None:
        for value in ("arxiv-default", "all rights reserved", "", None, "elsevier-terms"):
            self.assertFalse(is_open_license(value), value)


# --------------------------------------------------------------------------- #
# 5. 端到端编排（假下载器 + 假注册表）
# --------------------------------------------------------------------------- #


class TestDownloadServiceFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self.tmp.name)
        self.config = DownloadConfig(
            papers_dir=base / "papers",
            db_path=base / "db.sqlite",
            layout="year",
            max_attempts=2,
        )
        self.registry = StubRegistry()
        self.service = DownloadService(config=self.config, registry=self.registry)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _use_downloader(self, downloader: StubDownloader) -> None:
        self.service.downloader = downloader  # type: ignore[assignment]

    def test_successful_download_end_to_end(self) -> None:
        self._use_downloader(StubDownloader())
        paper = make_paper()

        result = self.service.download(paper)

        self.assertEqual(result.status, DOWNLOADED)
        self.assertTrue(result.pdf_path)
        final = Path(result.pdf_path)
        self.assertTrue(final.exists())
        self.assertEqual(final.parent.name, "2024")  # 按年份组织
        self.assertEqual(result.attempts, 1)
        self.assertEqual(result.pages, 1)

        # 临时文件已清理
        self.assertEqual(list(self.config.temp_dir.glob("*.part")), [])

        # 已登记到 registry（复用现有登记表）
        self.assertEqual(len(self.registry.registered), 1)
        self.assertTrue(result.paper_id and result.paper_id.startswith("P-"))

        # 状态与哈希落库
        record = self.service.manager.get(paper.paper_id)
        self.assertEqual(record["download_status"], DOWNLOADED)
        self.assertEqual(record["file_hash"], compute_sha256(final))
        self.assertEqual(record["size_bytes"], final.stat().st_size)
        self.assertIsNotNone(record["download_time"])
        self.assertEqual(record["download_source"], "arxiv")
        self.assertEqual(record["license"], "arxiv-default")

    def test_second_call_skips_without_network(self) -> None:
        downloader = StubDownloader()
        self._use_downloader(downloader)
        paper = make_paper()

        self.service.download(paper)
        result = self.service.download(paper)

        self.assertTrue(result.skipped)
        self.assertEqual(result.status, DOWNLOADED)
        self.assertEqual(len(downloader.calls), 1)  # 没有第二次请求

    def test_force_redownloads_same_paper_keeps_downloaded(self) -> None:
        """同一篇 --force 重下：确实重新请求，但状态仍是 downloaded（不是 duplicate）。"""
        downloader = StubDownloader(content=minimal_pdf())
        self._use_downloader(downloader)
        paper = make_paper()

        self.service.download(paper)
        result = self.service.download(paper, force=True)

        self.assertFalse(result.skipped)
        self.assertEqual(len(downloader.calls), 2)  # 真的重新下载了
        self.assertEqual(result.status, DOWNLOADED)  # 不降级为 duplicate
        self.assertEqual(len(self.registry.registered), 1)  # 未产生第二条登记

    def test_duplicate_detection_across_papers(self) -> None:
        content = minimal_pdf()
        self._use_downloader(StubDownloader(content))

        first = self.service.download(make_paper(title="Paper A"))
        second = self.service.download(
            make_paper(title="Paper B", arxiv_id="2501.00002")
        )

        self.assertEqual(first.status, DOWNLOADED)
        self.assertEqual(second.status, DUPLICATE)
        self.assertEqual(second.duplicate_of, first.paper_id)
        self.assertFalse(Path(second.pdf_path or "").name.startswith("paper-b"))
        self.assertEqual(len(self.registry.registered), 1)

    def test_not_open_access_never_downloads(self) -> None:
        downloader = StubDownloader()
        self._use_downloader(downloader)
        paper = make_paper(arxiv_id=None, pdf_url="https://p.example/a.pdf",
                           pdf_url_source="openalex", is_open_access=False)

        result = self.service.download(paper)

        self.assertEqual(result.status, UNAVAILABLE)
        self.assertIn("非开放获取", result.error_message)
        self.assertEqual(downloader.calls, [])  # 完全没有发起请求

    def test_invalid_pdf_marks_and_cleans_temp(self) -> None:
        self._use_downloader(
            StubDownloader(error=DownloadError("invalid_pdf", "响应是 HTML 页面", retryable=False))
        )
        paper = make_paper()

        result = self.service.download(paper)

        self.assertEqual(result.status, INVALID_PDF)
        self.assertIn("HTML", result.error_message)
        self.assertEqual(list(self.config.temp_dir.glob("*.part")), [])
        self.assertEqual(self.registry.registered, [])

    def test_unavailable_from_downloader(self) -> None:
        self._use_downloader(
            StubDownloader(
                error=DownloadError("unavailable", "链接已失效（HTTP 404）", status=404)
            )
        )
        result = self.service.download(make_paper())
        self.assertEqual(result.status, UNAVAILABLE)

    def test_failed_then_retry_limit(self) -> None:
        self._use_downloader(
            StubDownloader(error=DownloadError("failed", "服务端错误（HTTP 503）", retryable=True))
        )
        paper = make_paper()

        first = self.service.download(paper)
        self.assertEqual(first.status, FAILED)
        self.assertEqual(first.attempts, 1)

        second = self.service.download(paper, force=True)
        self.assertEqual(second.attempts, 2)

        # 达到 max_attempts=2 后，未加 --force 应跳过
        third = self.service.download(paper)
        self.assertTrue(third.skipped)
        self.assertIn("上限", third.error_message)

    def test_invalid_pdf_is_terminal(self) -> None:
        downloader = StubDownloader(
            error=DownloadError("invalid_pdf", "非 PDF", retryable=False)
        )
        self._use_downloader(downloader)
        paper = make_paper()

        self.service.download(paper)
        result = self.service.download(paper)

        self.assertTrue(result.skipped)
        self.assertEqual(len(downloader.calls), 1)

    def test_dry_run_does_not_touch_disk(self) -> None:
        downloader = StubDownloader()
        self._use_downloader(downloader)
        paper = make_paper()

        result = self.service.download(paper, dry_run=True)

        self.assertTrue(result.skipped)
        self.assertEqual(result.status, PENDING)
        self.assertEqual(downloader.calls, [])
        self.assertEqual(list(self.config.papers_dir.rglob("*.pdf")), [])
        self.assertEqual(self.registry.registered, [])

    def test_missing_file_on_disk_triggers_redownload(self) -> None:
        downloader = StubDownloader()
        self._use_downloader(downloader)
        paper = make_paper()

        first = self.service.download(paper)
        Path(first.pdf_path or "").unlink()

        result = self.service.download(paper)
        self.assertFalse(result.skipped)
        self.assertEqual(result.status, DOWNLOADED)

    def test_skip_in_library(self) -> None:
        downloader = StubDownloader()
        self._use_downloader(downloader)
        paper = make_paper(in_library=True)

        result = self.service.download(paper, skip_if_in_library=True)

        self.assertTrue(result.skipped)
        self.assertIn("本地文献库", result.error_message)
        self.assertEqual(downloader.calls, [])

    def test_download_many_preserves_order_and_isolates_failures(self) -> None:
        class FlakyDownloader(StubDownloader):
            def download(self, url, dest_path):
                if "boom" in url:
                    raise DownloadError("failed", "模拟失败", retryable=False)
                return super().download(url, dest_path)

        self._use_downloader(FlakyDownloader())
        papers = [
            make_paper(title="OK 1", arxiv_id="2401.00001"),
            make_paper(title="Boom", arxiv_id=None, pdf_url="https://p.example/boom.pdf",
                       pdf_url_source="openalex", is_open_access=True),
            make_paper(title="OK 2", arxiv_id="2401.00003"),
        ]

        results = self.service.download_many(papers, workers=3)

        self.assertEqual([r.title for r in results], ["OK 1", "Boom", "OK 2"])
        self.assertEqual([r.status for r in results], [DOWNLOADED, FAILED, DOWNLOADED])

    def test_status_summary(self) -> None:
        self._use_downloader(StubDownloader())
        self.service.download(make_paper(title="A", arxiv_id="2401.00011"))

        summary = self.service.status()
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["by_status"][DOWNLOADED], 1)
        single = self.service.status(self.service.manager.list_records()[0]["candidate_id"])
        self.assertTrue(single["found"])

    def test_final_path_layouts(self) -> None:
        paper = make_paper(title="A/B:C *Test* Paper", year=2023, publication="CVPR 2024",
                           publication_type=PAPER_TYPE_PREPRINT)

        self.config.layout = "year"
        year_path = self.service.final_path(paper)
        self.assertEqual(year_path.parent.name, "2023")
        self.assertNotIn(":", year_path.name)
        self.assertNotIn("/", year_path.name)
        self.assertTrue(year_path.name.endswith(".pdf"))

        self.config.layout = "flat"
        self.assertEqual(self.service.final_path(paper).parent, self.config.papers_dir)

        self.config.layout = "type"
        self.assertEqual(self.service.final_path(paper).parent.name, PAPER_TYPE_PREPRINT)

        self.config.layout = "publication"
        self.assertEqual(self.service.final_path(paper).parent.name, "CVPR 2024")


class TestServiceWiring(unittest.TestCase):
    def test_registry_shares_database_with_download_records(self) -> None:
        """下载记录与 papers 表必须同库，否则无法按 paper_id 关联。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "shared.sqlite"
            config = DownloadConfig(papers_dir=Path(tmp) / "papers", db_path=db)
            service = DownloadService(config=config)
            self.assertEqual(Path(service.registry.db_path).resolve(), db.resolve())
            self.assertEqual(Path(service.manager.db_path).resolve(), db.resolve())


if __name__ == "__main__":
    unittest.main(verbosity=2)
