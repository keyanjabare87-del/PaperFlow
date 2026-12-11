"""LLM 期刊抽取的证据校验测试（禁止幻觉的核心防线）。"""

from __future__ import annotations

import os
from unittest.mock import patch

from app.discovery.venue_extractor import (
    VenueGuess,
    _validate,
    enabled,
    evidence_text,
    extract_venues,
)

PAPER = {
    "paper_id": "P-1",
    "title": "Attention Is All You Need",
    "venue_hint": "Accepted to NeurIPS 2017",
    "abstract": "We propose a new architecture called the Transformer for machine translation.",
}


class TestEvidenceValidation:
    def setup_method(self) -> None:
        self.text, self.fields = evidence_text(PAPER)

    def test_accepts_real_evidence(self) -> None:
        guess = _validate(
            {"id": "P-1", "venue": "NeurIPS", "evidence": "Accepted to NeurIPS 2017"},
            self.text,
            self.fields,
            "P-1",
        )
        assert guess is not None
        assert guess.venue == "NeurIPS"
        assert guess.evidence_field == "venue_hint"

    def test_rejects_fabricated_evidence(self) -> None:
        """证据不在输入文本中 → 丢弃（模型幻觉的典型形式）。"""
        assert (
            _validate(
                {"id": "P-1", "venue": "Nature", "evidence": "Published in Nature 2017"},
                self.text,
                self.fields,
                "P-1",
            )
            is None
        )

    def test_rejects_unrelated_venue(self) -> None:
        """证据是真实摘要，但 venue 与证据无关 → 丢弃。"""
        assert (
            _validate(
                {
                    "id": "P-1",
                    "venue": "IEEE TPAMI",
                    "evidence": "We propose a new architecture called the Transformer",
                },
                self.text,
                self.fields,
                "P-1",
            )
            is None
        )

    def test_rejects_wrong_id(self) -> None:
        assert (
            _validate(
                {"id": "P-999", "venue": "NeurIPS", "evidence": "Accepted to NeurIPS 2017"},
                self.text,
                self.fields,
                "P-1",
            )
            is None
        )

    def test_rejects_title_as_venue(self) -> None:
        assert (
            _validate(
                {
                    "id": "P-1",
                    "venue": "Attention Is All You Need",
                    "evidence": "Attention Is All You Need",
                },
                self.text,
                self.fields,
                "P-1",
            )
            is None
        )


class TestExtractorFlow:
    def test_disabled_by_env(self) -> None:
        with patch.dict(os.environ, {"PAPERFLOW_LLM_VENUE_EXTRACT": "0"}):
            assert not enabled()
            assert extract_venues([PAPER]) == {}

    def test_skips_papers_with_existing_publication(self) -> None:
        """已有正式发表信息的候选不调 LLM，也不覆盖。"""
        with patch.dict(os.environ, {"PAPERFLOW_LLM_VENUE_EXTRACT": "1"}):
            with patch("app.llm.model_router.get_model_router") as router:
                result = extract_venues([{**PAPER, "publication": "NeurIPS"}])
        assert result == {}
        router.assert_not_called()

    def test_malformed_llm_output_is_ignored(self) -> None:
        class _Client:
            def generate(self, *args, **kwargs):  # noqa: ANN002, ANN003
                return "{"  # 非法 JSON

        with patch.dict(os.environ, {"PAPERFLOW_LLM_VENUE_EXTRACT": "1"}):
            with patch("app.llm.model_router.get_model_router") as router:
                router.return_value.client_for.return_value = _Client()
                # 清缓存，避免前面的用例污染
                import app.discovery.venue_extractor as module

                module._CACHE.clear()
                assert extract_venues([PAPER]) == {}
