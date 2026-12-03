"""旧链路兼容层测试（阶段 2）。

目标不是验证旧 demo 的业务正确性，而是钉住三条约束：
1. 旧链路仍能导入、仍拿到本地模型（不因多模型改造而断）；
2. 模型名只有一个来源（`PAPERFLOW_MODEL_MEDIUM` / 默认 qwen3:4b）；
3. 旧链路**不会**被改成云端模型（ChatOllama 只支持 Ollama 协议）。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from app.llm.legacy import build_legacy_chat_model
from app.llm.router import ModelRouter

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LEGACY_FILES = (
    PROJECT_ROOT / "app" / "graph" / "agent_nodes.py",
    PROJECT_ROOT / "app" / "memory" / "manager.py",
    PROJECT_ROOT / "app" / "rag" / "qa_chain.py",
)


class TestLegacyFactory(unittest.TestCase):
    def test_default_model_is_local_qwen(self) -> None:
        model = build_legacy_chat_model()
        self.assertEqual(model.model, "qwen3:4b")

    def test_env_override_is_respected(self) -> None:
        with patch.dict(os.environ, {"PAPERFLOW_MODEL_MEDIUM": "qwen3:8b"}):
            router = ModelRouter()
            self.assertEqual(router.resolve("medium").model, "qwen3:8b")

    def test_json_mode_sets_format(self) -> None:
        model = build_legacy_chat_model(json_mode=True)
        self.assertEqual(getattr(model, "format", None), "json")
        plain = build_legacy_chat_model(json_mode=False)
        self.assertIn(getattr(plain, "format", None), (None, ""))

    def test_legacy_files_do_not_construct_chatollama_directly(self) -> None:
        for path in LEGACY_FILES:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("ChatOllama(", text, f"{path.name} 仍直接构造 ChatOllama")
            self.assertIn("build_legacy_chat_model", text, f"{path.name} 未使用兼容工厂")

    def test_legacy_modules_import_and_use_local_model(self) -> None:
        from app.memory import manager as memory_manager
        from app.rag import qa_chain

        self.assertEqual(memory_manager.llm.model, "qwen3:4b")
        self.assertEqual(qa_chain.llm.model, "qwen3:4b")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
