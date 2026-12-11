"""Semantic Scholar 匿名池 429 的处理策略测试。

实测（2026-12-05）：本机匿名请求 `api.semanticscholar.org/graph/v1/paper/search`
立即返回 HTTP 429，body 提示申请 API Key，且**没有 Retry-After 头**——
退避重试无法解决。因此默认跳过该源，而不是每次检索都白等多次退避。
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from app.discovery.config import DiscoveryConfig
from app.discovery.schemas import SOURCE_SEMANTIC_SCHOLAR
from app.discovery.search_service import SearchService


class TestS2AnonymousPolicy(unittest.TestCase):
    def test_default_skips_anonymous_s2(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("S2_API_KEY", None)
            os.environ.pop("SEMANTIC_SCHOLAR_API_KEY", None)
            os.environ.pop("PAPERFLOW_ALLOW_S2_ANONYMOUS", None)
            config = DiscoveryConfig.from_env()
            self.assertFalse(config.allow_s2_anonymous)

            service = SearchService(config)
            self.assertNotIn(SOURCE_SEMANTIC_SCHOLAR, service._clients)
            self.assertTrue(any("S2_API_KEY" in note for note in service.notes))

    def test_opt_in_enables_anonymous_s2(self) -> None:
        with patch.dict(
            os.environ,
            {"PAPERFLOW_ALLOW_S2_ANONYMOUS": "1", "S2_API_KEY": ""},
            clear=False,
        ):
            config = DiscoveryConfig.from_env()
            self.assertTrue(config.allow_s2_anonymous)
            service = SearchService(config)
            self.assertIn(SOURCE_SEMANTIC_SCHOLAR, service._clients)

    def test_api_key_enables_s2_regardless_of_switch(self) -> None:
        with patch.dict(
            os.environ,
            {"S2_API_KEY": "test-key-not-real", "PAPERFLOW_ALLOW_S2_ANONYMOUS": "0"},
            clear=False,
        ):
            config = DiscoveryConfig.from_env()
            service = SearchService(config)
            self.assertIn(SOURCE_SEMANTIC_SCHOLAR, service._clients)
            self.assertTrue(config.s2_api_key)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
