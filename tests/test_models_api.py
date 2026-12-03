"""模型管理 API 集成测试（TestClient + 临时模型库）。

验证 Router 层：统一信封、错误码、参数校验、密钥不回显、路由顺序（静态路径
不被 `/{config_id}` 吞掉）。业务逻辑的细项在 ``test_models.py``。

注意：本模块在导入时就把 ``PAPERFLOW_MODEL_DB`` 指向临时文件，避免测试
写入用户的真实模型配置库。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

# 必须在 create_app / lifespan 之前设置（ModelConfigStore 在启动时读环境变量）
_TMP_DIR = Path(tempfile.mkdtemp(prefix="pf-models-api-"))
os.environ["PAPERFLOW_MODEL_DB"] = str(_TMP_DIR / "models.sqlite")

import unittest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from app.api.main import create_app  # noqa: E402


class TestModelsApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._client_ctx = TestClient(create_app())
        cls.client = cls._client_ctx.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._client_ctx.__exit__(None, None, None)

    def _create(self, **overrides):
        payload = {
            "provider": "deepseek",
            "model_name": "deepseek-chat",
            "api_key": "sk-api-test-1234567890",
        }
        payload.update(overrides)
        return self.client.post("/api/v1/models", json=payload)

    # ---------------------------- 列表 / 详情 ---------------------------- #

    def test_list_and_static_routes(self) -> None:
        response = self.client.get("/api/v1/models")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["success"])
        self.assertGreaterEqual(body["data"]["total"], 2)  # 本地 chat + embedding
        # 静态路径不能被 /{config_id} 吞掉
        for path in (
            "/api/v1/models/providers",
            "/api/v1/models/capabilities",
            "/api/v1/models/effective",
            "/api/v1/models/default",
            "/api/v1/models/tasks",
        ):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_create_returns_mask_and_never_plaintext(self) -> None:
        response = self._create()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertNotIn("sk-api-test-1234567890", response.text)
        data = response.json()["data"]
        self.assertTrue(data["has_key"])
        self.assertIn("…", data["key_hint"])
        self.assertNotIn("api_key", data)

        listing = self.client.get("/api/v1/models").text
        self.assertNotIn("sk-api-test-1234567890", listing)

    def test_cloud_without_key_is_rejected(self) -> None:
        response = self.client.post(
            "/api/v1/models", json={"provider": "openai", "model_name": "gpt-4o-mini"}
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error_code"], "MODEL_CONFIG_INVALID")

    def test_validation_error_redacts_api_key_input(self) -> None:
        response = self.client.post(
            "/api/v1/models",
            json={"provider": "deepseek", "model_name": "x", "api_key": {"oops": "secret-value"}},
        )
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("secret-value", response.text)
        errors = response.json()["details"]["errors"]
        self.assertTrue(any("api_key" in [str(p) for p in item.get("loc", [])] for item in errors))

    def test_ssrf_guard_on_cloud_base_url(self) -> None:
        response = self._create(base_url="http://127.0.0.1:9999/v1")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error_code"], "MODEL_CONFIG_INVALID")

    # ---------------------------- 默认 / 绑定 ---------------------------- #

    def test_default_switch_and_delete_protection(self) -> None:
        created = self._create(provider="openai", model_name="gpt-4o-mini").json()["data"]
        cid = created["id"]
        self.assertEqual(
            self.client.put("/api/v1/models/default", json={"config_id": cid}).status_code, 200
        )
        # 默认模型不可删除
        self.assertEqual(self.client.delete(f"/api/v1/models/{cid}").status_code, 422)
        # 切回本地后可删除
        self.client.put(
            "/api/v1/models/default", json={"config_id": "cfg-local-qwen3"}
        )
        self.assertEqual(self.client.delete(f"/api/v1/models/{cid}").status_code, 200)

    def test_task_binding_and_effective(self) -> None:
        created = self._create().json()["data"]
        response = self.client.put(
            "/api/v1/models/tasks/qa", json={"config_id": created["id"]}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["data"]["tasks"]["qa"]["resolved"]["model_name"], "deepseek-chat"
        )
        effective = self.client.get("/api/v1/models/effective").json()["data"]
        self.assertEqual(effective["default"]["model_name"], "qwen3:4b")
        # 解绑
        self.client.put("/api/v1/models/tasks/qa", json={"config_id": None})

    def test_unknown_task_type_rejected(self) -> None:
        response = self.client.put("/api/v1/models/tasks/nope", json={"config_id": None})
        self.assertEqual(response.status_code, 422)

    def test_unknown_config_returns_404(self) -> None:
        response = self.client.get("/api/v1/models/cfg-doesnotexist")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error_code"], "MODEL_CONFIG_NOT_FOUND")

    # ---------------------------- 用量 / embedding ---------------------------- #

    def test_usage_endpoint_shape(self) -> None:
        response = self.client.get("/api/v1/models/usage?limit=5")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertIn("totals", data)
        self.assertIn("recent", data)
        self.assertIsNone(data["totals"]["estimated_cost"])

    def test_embedding_status_is_read_only_shape(self) -> None:
        response = self.client.get("/api/v1/models/embedding")
        # 向量库存在时应 200；不可用时为 503（两者都不允许 500）
        self.assertIn(response.status_code, (200, 503))
        if response.status_code == 200:
            data = response.json()["data"]
            for key in ("current_model", "recorded_model", "vectors", "needs_reindex"):
                self.assertIn(key, data)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
