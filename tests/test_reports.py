"""报告生成测试（全部使用 Mock LLM，不调用真实 Qwen3:4B）。

覆盖：正常生成 / 两类报告结构差异 / 缓存去重 / 强制重生成 / 历史版本 /
失败不覆盖成功 / Schema 缺失 / 引文不存在 / 预算超限 / 用户编辑与恢复 / 版本对比。

测试隔离：
- 报告库、解析产物、论文登记表均指向 tmp_path（conftest 已 patch 生产路径）；
- 不访问 Ollama、不访问外网、不写生产数据。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.analysis.schemas import ParsedPaper, Section
from app.analysis.store import AnalysisStore
from app.llm.base import ModelResponse
from app.reports.generator import (
    ReportBudgetExceeded,
    ReportGenerationError,
    ReportGenerator,
)
from app.reports.schemas import (
    REPORT_CHINESE_SUMMARY,
    REPORT_TECHNICAL,
    STATUS_FAILED,
    STATUS_OK,
)
from app.reports.service import ReportService
from app.reports.store import ReportStore
from data.database.paper_registry import PaperRegistry

QUOTE = "The proposed method achieves state-of-the-art performance on three public benchmarks."


class FakeProvider:
    """可编排的假 Provider：按 prompt 内容返回不同 JSON，绝不访问网络。"""

    provider = "ollama"
    model = "qwen3:4b"
    config_id = None

    def __init__(self) -> None:
        self.calls = 0
        self.fail_on: str | None = None
        self.bad_schema = False
        self.fake_quote = QUOTE

    def generate_detail(self, prompt: str, **_: Any) -> ModelResponse:
        self.calls += 1
        if self.fail_on and self.fail_on in prompt:
            raise RuntimeError("模拟模型服务不可用")
        if "章节标题：" in prompt:
            payload = {
                "key_points": ["本文提出一种新的多模态对齐方法。"],
                "technical_notes": ["对齐损失由对比项与重建项组成。"],
                "evidence": [{"quote": self.fake_quote, "page": 1}],
                "worth_deeper": False,
                "deeper_reason": "",
            }
        elif "tech_route" in prompt:
            payload = {
                "paper_type": "algorithm",
                "type_reason": "包含算法与实验章节",
                "overview": "方法由编码、对齐与解码三阶段组成。",
                "warnings": [],
                "sections": [
                    {
                        "key": key, "label": key,
                        "content": f"{key} 的技术描述。",
                        "applicable": True,
                        "evidence": [{"quote": self.fake_quote, "page": 1}],
                    }
                    for key in ("tech_route", "architecture", "modules", "metrics")
                ] + [
                    {
                        "key": "ablation", "label": "消融实验",
                        "content": "未说明", "applicable": False,
                        "skip_reason": "原文未提供消融实验", "evidence": [],
                    },
                ],
            }
        else:
            dimensions = []
            for key in (
                "background", "problem", "objective", "method", "innovation",
                "dataset", "experiments", "conclusion", "limitations", "applications",
            ):
                if self.bad_schema and key in ("conclusion", "applications"):
                    continue
                dimensions.append(
                    {
                        "key": key,
                        "label": key,
                        "content": f"{key} 的内容。",
                        "missing": False,
                        "evidence": [{"quote": self.fake_quote, "page": 1}],
                    }
                )
            payload = {
                "overview": "一篇关于多模态对齐的论文。",
                "paper_type": "multimodal",
                "warnings": [],
                "dimensions": dimensions,
            }
        return ModelResponse(
            text=json.dumps(payload, ensure_ascii=False),
            model=self.model,
            provider=self.provider,
            prompt_tokens=100,
            output_tokens=200,
        )


@pytest.fixture
def report_env(tmp_path: Path):
    """构建完全隔离的报告环境：临时论文库 + 临时解析产物 + 临时报告库。"""
    registry = PaperRegistry()
    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% mock file\n")
    registered = registry.register_paper(
        title="Mock Multimodal Paper",
        file_path=str(pdf_path),
        authors="Author A",
        year=2025,
    )
    paper_id = registered["paper"]["paper_id"]

    parsed = ParsedPaper(
        paper_id=paper_id,
        title="Mock Multimodal Paper",
        abstract=QUOTE,
        sections=[
            Section(
                heading="1 Introduction", level=1, page_start=1, page_end=1,
                text=QUOTE,
            ),
            Section(
                heading="3 Method", level=1, page_start=2, page_end=2,
                text="The method contains an encoder and a decoder.",
            ),
        ],
        page_count=2,
        page_texts={1: QUOTE, 2: "The method contains an encoder and a decoder."},
        parser="test",
    )
    analysis_store = AnalysisStore(parsed_dir=tmp_path / "parsed")
    analysis_store.save_parsed(parsed)

    store = ReportStore(
        db_path=tmp_path / "report_versions.sqlite",
        sections_dir=tmp_path / "sections",
    )
    provider = FakeProvider()
    generator = ReportGenerator(
        client=provider, store=store, analysis_store=analysis_store
    )
    service = ReportService(store=store, generator=generator, analysis_store=analysis_store)
    return {
        "paper_id": paper_id,
        "store": store,
        "service": service,
        "generator": generator,
        "provider": provider,
        "analysis_store": analysis_store,
    }


def test_generate_chinese_summary_success(report_env):
    outcome = report_env["service"].generate(
        report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY
    )
    assert outcome.ok, outcome.error
    assert outcome.status == STATUS_OK
    assert outcome.evidence_verified == outcome.evidence_total > 0
    version = report_env["store"].get(outcome.report_id)
    assert version is not None
    assert len(version.content["dimensions"]) == 10
    assert version.content["paper_type"] == "multimodal"
    assert all(item.verified is True for item in version.evidence)


def test_technical_report_has_different_structure(report_env):
    outcome = report_env["service"].generate(
        report_env["paper_id"], report_type=REPORT_TECHNICAL
    )
    assert outcome.ok, outcome.error
    version = report_env["store"].get(outcome.report_id)
    assert "sections" in version.content and "dimensions" not in version.content
    keys = {item["key"] for item in version.content["sections"]}
    assert "tech_route" in keys and "ablation" in keys
    ablation = next(item for item in version.content["sections"] if item["key"] == "ablation")
    assert ablation["applicable"] is False


def test_cache_hit_does_not_call_model(report_env):
    service = report_env["service"]
    first = service.generate(report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY)
    assert first.ok
    calls_after_first = report_env["provider"].calls
    second = service.generate(report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY)
    assert second.ok
    assert second.from_cache is True
    assert report_env["provider"].calls == calls_after_first


def test_force_regenerate_appends_version(report_env):
    service = report_env["service"]
    first = service.generate(report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY)
    original_content = dict(report_env["store"].get(first.report_id).content)
    second = service.generate(
        report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY, force=True
    )
    assert first.ok and second.ok
    assert second.generation_version == first.generation_version + 1
    versions = service.list_versions(report_env["paper_id"], REPORT_CHINESE_SUMMARY)
    assert len(versions) == 2
    # 新版本未覆盖旧版本内容
    assert report_env["store"].get(first.report_id).content == original_content


def test_llm_failure_writes_failed_version_without_overwriting(report_env):
    service = report_env["service"]
    ok = service.generate(report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY)
    assert ok.ok

    # 章节中间结果会被正确复用，因此把失败注入到最终整合阶段
    report_env["provider"].fail_on = "dimensions"
    failed = service.generate(
        report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY, force=True
    )
    assert failed.status == STATUS_FAILED
    assert "模拟模型服务不可用" in failed.error

    versions = service.list_versions(report_env["paper_id"], REPORT_CHINESE_SUMMARY)
    assert len(versions) == 2
    assert any(item.status == STATUS_FAILED for item in versions)
    assert service.latest(
        report_env["paper_id"], REPORT_CHINESE_SUMMARY
    ).report_id == ok.report_id
    assert report_env["store"].get(ok.report_id).content["dimensions"]


def test_schema_missing_fields_are_marked_not_fabricated(report_env):
    report_env["provider"].bad_schema = True
    outcome = report_env["service"].generate(
        report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY
    )
    assert outcome.ok, outcome.error
    version = report_env["store"].get(outcome.report_id)
    dims = {item["key"]: item for item in version.content["dimensions"]}
    assert len(dims) == 10
    assert dims["conclusion"]["content"] == "未说明"
    assert dims["conclusion"]["missing"] is True


def test_evidence_not_found_is_marked_not_deleted(report_env):
    report_env["provider"].fake_quote = "This sentence does not exist in any original page."
    outcome = report_env["service"].generate(
        report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY
    )
    assert outcome.ok
    version = report_env["store"].get(outcome.report_id)
    assert version.evidence
    assert all(item.verified is False for item in version.evidence)
    assert any("未能在原文中定位" in warning for warning in version.content["warnings"])


def test_budget_exceeded_writes_failed_version(report_env):
    outcome = report_env["service"].generate(
        report_env["paper_id"],
        report_type=REPORT_CHINESE_SUMMARY,
        max_llm_calls=1,
    )
    assert outcome.status == STATUS_FAILED
    assert "超出最大 LLM 调用次数" in outcome.error
    failed = report_env["store"].get(outcome.report_id)
    assert failed.status == STATUS_FAILED


def test_restore_and_edit_create_new_versions(report_env):
    service = report_env["service"]
    original = service.generate(report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY)
    assert original.ok

    restored = service.restore(original.report_id)
    assert restored is not None
    assert restored.source == "restored"
    assert restored.generation_version == original.generation_version + 1

    content = dict(report_env["store"].get(original.report_id).content)
    content["overview"] = "用户修改后的概述"
    edited = service.edit(original.report_id, content=content)
    assert edited is not None
    assert edited.source == "user_edit"
    assert edited.generation_version == original.generation_version + 2
    # 最新版本是版本号最大的成功版本；原始模型版本仍可单独读取
    assert service.latest(
        report_env["paper_id"], REPORT_CHINESE_SUMMARY
    ).report_id == edited.report_id
    assert service.get(original.report_id).source == "model"


def test_diff_reports(report_env):
    service = report_env["service"]
    first = service.generate(report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY)
    content = dict(report_env["store"].get(first.report_id).content)
    content["dimensions"] = [dict(item) for item in content["dimensions"]]
    content["dimensions"][0]["content"] = "修改后的背景描述"
    edited = service.edit(first.report_id, content=content)
    diff = service.diff(first.report_id, edited.report_id, store=report_env["store"])
    assert diff is not None
    assert any(change["key"] == "background" for change in diff["changes"])


def test_model_output_shape_fallback(report_env):
    """真机发现：4B 可能把维度输出为对象或顶层键，而非数组。"""
    from app.reports.generator import ReportGenerator, _rows_with_fallback

    known = {"tech_route", "architecture", "modules"}
    as_list = {
        "sections": [
            {"key": "tech_route", "content": "路线", "applicable": True},
            {"key": "architecture", "content": "架构", "applicable": True},
        ]
    }
    as_object = {
        "sections": {
            "tech_route": {"content": "路线", "applicable": True},
            "architecture": {"content": "架构", "applicable": True},
        }
    }
    as_top_level = {
        "tech_route": {"content": "路线", "applicable": True},
        "architecture": {"content": "架构", "applicable": True},
    }
    for payload in (as_list, as_object, as_top_level):
        rows = _rows_with_fallback(payload, "sections", known)
        assert len(rows) == 2
        assert ReportGenerator._validate_technical_payload(payload) == []


def test_generator_rejects_unknown_type_and_depth(report_env):
    with pytest.raises(ReportGenerationError):
        report_env["generator"].generate(report_env["paper_id"], report_type="unknown")
    with pytest.raises(ReportGenerationError):
        report_env["generator"].generate(
            report_env["paper_id"], report_type=REPORT_CHINESE_SUMMARY, depth="ultra"
        )
