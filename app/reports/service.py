"""报告门面服务：生成 / 重生成 / 历史 / 恢复 / 用户编辑 / 版本对比 / 批量。

职责边界
--------
- 本层负责**状态与版本**（签名判断、版本写入、失败落账）；
- :class:`~app.reports.generator.ReportGenerator` 负责理解与生成；
- 模型失败、Schema 失败、预算耗尽都会写入一条 ``failed`` 版本，
  但**不会覆盖任何成功版本**。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from .generator import (
    PROMPT_VERSION,
    ReportGenerationError,
    ReportGenerator,
    report_signature,
)
from .schemas import (
    REPORT_CHINESE_SUMMARY,
    REPORT_TYPES,
    SOURCE_RESTORED,
    SOURCE_USER_EDIT,
    STATUS_FAILED,
    STATUS_OK,
    ReportOutcome,
    ReportVersion,
)
from .store import ReportStore


class ReportService:
    """报告能力的唯一业务入口。"""

    def __init__(
        self,
        store: ReportStore | None = None,
        generator: ReportGenerator | None = None,
        analysis_store: Any = None,
    ) -> None:
        self.store = store or ReportStore()
        self._generator = generator
        if analysis_store is None:
            from app.analysis.store import AnalysisStore

            analysis_store = AnalysisStore()
        self.analysis_store = analysis_store

    @property
    def generator(self) -> ReportGenerator:
        if self._generator is None:
            self._generator = ReportGenerator(
                store=self.store, analysis_store=self.analysis_store
            )
        return self._generator

    # ---------------------------- 签名 ---------------------------- #

    def _signature(
        self,
        paper_id: str,
        report_type: str,
        *,
        user_instruction: str,
        focus_sections: list[str],
        template_id: str,
        depth: str,
    ) -> str:
        parsed_file = self.analysis_store.parsed_path(paper_id)
        parsed_hash = (
            parsed_file.read_bytes() if parsed_file.exists() else b""
        )
        import hashlib

        client = self.generator.client
        return report_signature(
            parsed_file_hash=hashlib.sha256(parsed_hash).hexdigest()[:16],
            report_type=report_type,
            user_instruction=user_instruction,
            focus_sections=focus_sections,
            template_id=template_id,
            depth=depth,
            model=str(getattr(client, "model", "") or ""),
            config_id=str(getattr(client, "config_id", "") or ""),
            provider=str(getattr(client, "provider", "ollama") or "ollama"),
        )

    # ---------------------------- 生成 ---------------------------- #

    def generate(
        self,
        paper_id: str,
        *,
        report_type: str = REPORT_CHINESE_SUMMARY,
        user_instruction: str = "",
        focus_sections: list[str] | None = None,
        depth: str = "standard",
        template_id: str = "",
        force: bool = False,
        cancel_check: Callable[[], bool] | None = None,
        max_llm_calls: int = 12,
        timeout_s: float = 900.0,
        max_output_tokens: int = 16000,
        on_progress: Callable[[str], None] | None = None,
    ) -> ReportOutcome:
        """生成一份报告（同步；异步由 API 层包成 TaskManager 任务）。"""
        started = time.monotonic()
        focus = [str(item).strip() for item in (focus_sections or []) if str(item).strip()]
        instruction = (user_instruction or "").strip()[:2000]
        outcome = ReportOutcome(paper_id=paper_id, report_type=report_type)

        if report_type not in REPORT_TYPES:
            outcome.error = f"未知报告类型：{report_type}"
            return outcome

        def emit(message: str) -> None:
            if on_progress is not None:
                on_progress(message)

        try:
            signature = self._signature(
                paper_id, report_type,
                user_instruction=instruction, focus_sections=focus,
                template_id=template_id, depth=depth,
            )
        except Exception as exc:  # noqa: BLE001 - 签名失败不应静默生成
            outcome.error = f"计算去重签名失败：{type(exc).__name__}: {exc}"
            return outcome

        # 缓存命中：已完成且未变化的论文不重复生成
        if not force:
            cached = self.store.find_by_signature(signature)
            if cached is not None:
                emit(f"命中缓存版本 {cached.report_id}，未调用模型")
                return ReportOutcome(
                    paper_id=paper_id,
                    report_type=report_type,
                    report_id=cached.report_id,
                    generation_version=cached.generation_version,
                    status=STATUS_OK,
                    from_cache=True,
                    evidence_total=len(cached.evidence),
                    evidence_verified=sum(1 for item in cached.evidence if item.verified is True),
                    elapsed_seconds=round(time.monotonic() - started, 2),
                )

        try:
            pending = self.store.create_pending(
                paper_id=paper_id,
                report_type=report_type,
                model_name=self.generator.model_name,
                prompt_version=PROMPT_VERSION,
                user_instruction=instruction,
                focus_sections=focus,
                template_id=template_id,
                depth=depth,
                signature=signature,
            )
        except Exception as exc:  # noqa: BLE001
            outcome.error = f"创建报告版本失败：{type(exc).__name__}: {exc}"
            return outcome

        outcome.report_id = pending.report_id
        outcome.generation_version = pending.generation_version
        emit(f"开始生成：{paper_id} / {report_type} / v{pending.generation_version}")

        try:
            result = self.generator.generate(
                paper_id,
                report_type=report_type,
                user_instruction=instruction,
                focus_sections=focus,
                depth=depth,
                template_id=template_id,
                signature=signature,
                cancel_check=cancel_check,
                max_llm_calls=max_llm_calls,
                timeout_s=timeout_s,
                max_output_tokens=max_output_tokens,
            )
        except Exception as exc:  # noqa: BLE001 - 所有失败都落 failed 版本
            error = exc.message if isinstance(exc, ReportGenerationError) else (
                f"{type(exc).__name__}: {exc}"
            )
            self.store.mark_failed(pending.report_id, error)
            emit(f"生成失败：{error[:200]}")
            outcome.status = STATUS_FAILED
            outcome.error = error
            outcome.elapsed_seconds = round(time.monotonic() - started, 2)
            return outcome

        saved = self.store.save_success(
            pending.report_id,
            content=result.content,
            evidence=result.evidence,
        )
        if saved is None:
            outcome.status = STATUS_FAILED
            outcome.error = "写入报告版本失败（pending 记录已被其他写入方处理）"
            outcome.elapsed_seconds = round(time.monotonic() - started, 2)
            return outcome

        outcome.status = STATUS_OK
        outcome.llm_calls = result.llm_calls
        outcome.sections_analyzed = result.sections_analyzed
        outcome.evidence_total = len(result.evidence)
        outcome.evidence_verified = sum(
            1 for item in result.evidence if item.verified is True
        )
        outcome.warnings = result.warnings
        outcome.elapsed_seconds = round(time.monotonic() - started, 2)
        emit(
            f"生成完成：v{outcome.generation_version}，"
            f"{result.sections_analyzed} 节，"
            f"证据 {outcome.evidence_verified}/{outcome.evidence_total}"
        )
        return outcome

    # ---------------------------- 查询 ---------------------------- #

    def list_versions(
        self, paper_id: str, report_type: str | None = None, *, limit: int = 50
    ) -> list[ReportVersion]:
        return self.store.list_versions(paper_id, report_type, limit=limit)

    def get(self, report_id: str) -> ReportVersion | None:
        return self.store.get(report_id)

    def latest(self, paper_id: str, report_type: str) -> ReportVersion | None:
        return self.store.latest(paper_id, report_type, only_success=True)

    def stats(self) -> dict[str, Any]:
        return self.store.stats()

    # ---------------------------- 版本操作 ---------------------------- #

    def restore(self, report_id: str) -> ReportVersion | None:
        """把历史版本内容复制为一个**新版本**；不回滚、不覆盖。"""
        old = self.store.get(report_id)
        if old is None or old.status != STATUS_OK:
            return None
        new = self.store.create_pending(
            paper_id=old.paper_id,
            report_type=old.report_type,
            model_name=old.model_name,
            prompt_version=old.prompt_version,
            user_instruction=old.user_instruction,
            focus_sections=old.focus_sections,
            template_id=old.template_id,
            depth=old.depth,
            signature="",
            source=SOURCE_RESTORED,
        )
        return self.store.save_success(
            new.report_id, content=old.content, evidence=old.evidence
        )

    def edit(self, report_id: str, *, content: dict[str, Any]) -> ReportVersion | None:
        """保存用户编辑为新版本（``source=user_edit``），保留模型原始版本。"""
        old = self.store.get(report_id)
        if old is None or old.status != STATUS_OK:
            return None
        if not isinstance(content, dict) or not content:
            return None
        new = self.store.create_pending(
            paper_id=old.paper_id,
            report_type=old.report_type,
            model_name=old.model_name,
            prompt_version=old.prompt_version,
            user_instruction=old.user_instruction,
            focus_sections=old.focus_sections,
            template_id=old.template_id,
            depth=old.depth,
            signature="",
            source=SOURCE_USER_EDIT,
        )
        return self.store.save_success(
            new.report_id, content=content, evidence=old.evidence
        )

    @staticmethod
    def diff(report_id_a: str, report_id_b: str, store: ReportStore | None = None) -> dict[str, Any] | None:
        """比较两个版本的维度内容；只报告变化，不编造差异原因。"""
        store = store or ReportStore()
        a, b = store.get(report_id_a), store.get(report_id_b)
        if a is None or b is None:
            return None
        if a.paper_id != b.paper_id or a.report_type != b.report_type:
            return None

        key_a = "dimensions" if a.report_type == REPORT_CHINESE_SUMMARY else "sections"
        label_key = "label"
        rows_a = a.content.get(key_a) or []
        rows_b = b.content.get(key_a) or []
        map_a = {
            str(item.get("key")): item for item in rows_a if isinstance(item, dict)
        }
        map_b = {
            str(item.get("key")): item for item in rows_b if isinstance(item, dict)
        }
        changes: list[dict[str, Any]] = []
        for key in sorted(set(map_a) | set(map_b)):
            left = map_a.get(key, {})
            right = map_b.get(key, {})
            text_a = str(left.get("content") or "")
            text_b = str(right.get("content") or "")
            if text_a != text_b:
                changes.append(
                    {
                        "key": key,
                        "label": str(left.get(label_key) or right.get(label_key) or key),
                        "before": text_a[:800],
                        "after": text_b[:800],
                    }
                )
        return {
            "paper_id": a.paper_id,
            "report_type": a.report_type,
            "before": {"report_id": a.report_id, "version": a.generation_version},
            "after": {"report_id": b.report_id, "version": b.generation_version},
            "changes": changes,
        }

    # ---------------------------- 批量 ---------------------------- #

    def generate_pending(
        self,
        report_type: str,
        *,
        limit: int | None = None,
        force: bool = False,
        cancel_check: Callable[[], bool] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> list[ReportOutcome]:
        """为文献库中尚无成功报告的论文批量生成。"""
        from data.database.paper_registry import PaperRegistry

        if report_type not in REPORT_TYPES:
            return []

        done = set() if force else set(self.store.paper_ids_without_report(report_type))
        candidates = [
            paper for paper in PaperRegistry().list_papers()
            if paper.get("paper_id") not in done
        ]
        if limit is not None:
            candidates = candidates[: max(0, int(limit))]

        outcomes: list[ReportOutcome] = []
        for paper in candidates:
            if cancel_check is not None and cancel_check():
                break
            paper_id = str(paper.get("paper_id") or "")
            if not paper_id:
                continue
            outcome = self.generate(
                paper_id, report_type=report_type, force=force,
                cancel_check=cancel_check, on_progress=on_progress,
            )
            outcomes.append(outcome)
        return outcomes


__all__ = ["ReportService"]
