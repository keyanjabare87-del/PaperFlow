"""测试隔离：把生产数据路径重定向到临时目录（审计 BUG-24）。

为什么需要
----------
以下 4 处测试会写生产数据：

1. ``test_models_api.py`` —— ``TestClient(create_app()).__enter__()`` 触发 lifespan，
   进而 ``PaperRegistry()`` 对生产库执行 DDL、``TaskManager.recover_interrupted()``
   把生产 ``api_tasks.sqlite`` 中运行中的任务 UPDATE 成 failed。
2. ``test_observability.py::TestLogEvent`` —— 追加 ``data/api/logs/events.jsonl``。
3. ``test_services.py::test_defaults_unchanged`` —— 构造 ``PaperIngestionService()``
   触发生产库 DDL。
4. ``test_llm_client.py`` —— 即使 ``_session.post`` 被 mock，``_record_usage``
   仍会追加 ``data/api/usage.jsonl``。

实现要点（每一条都对应一处"patch 模块属性不够"的坑）
----------------------------------------------------
* ``PaperRegistry.__init__(self, db_path=DB_PATH)`` 的默认值在**函数定义时**绑定，
  只 patch 模块属性 ``DB_PATH`` 对无参构造无效，必须同时 patch ``__defaults__``。
* ``AnalysisStore`` / ``ClassificationStore`` 的 ``_default_db_path()`` 在**调用时**
  ``from data.database.paper_registry import DB_PATH``，patch 模块属性即可覆盖。
* ``app.llm.usage.tracker`` 是**导入时**构造好的实例，patch ``_USAGE_FILE``
  对它无效，必须同时 patch ``tracker._path``。
* ``PAPERFLOW_MODEL_DB`` 用 ``setdefault``：``test_models_api.py`` 在**模块导入时**
  已自行设置，而 session fixture 晚于 pytest 收集阶段，不能覆盖它自己的隔离。
* ``WorkflowConfig`` 的 ``checkpoint_db`` 是 dataclass 字段默认值（类创建时绑定）。
  测试只用 ``WorkflowConfig.from_env(...)``（调用时读模块属性），因此 patch 模块
  属性足够；若将来有测试直接 ``WorkflowConfig(...)``，需要额外处理字段默认值。

验收标准
--------
执行完整 ``pytest tests/``（含 ``test_models_api.py``）后，生产数据文件哈希不变。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest


@pytest.fixture(scope="session", autouse=True)
def isolate_production_data(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """session 级隔离：所有生产数据路径指向临时目录，结束后还原。"""
    root = tmp_path_factory.mktemp("paperflow-data")

    # ---- 环境变量（由各模块在调用时读取）----
    env_defaults = {
        "PAPERFLOW_API_TASK_DB": root / "api" / "api_tasks.sqlite",
        "PAPERFLOW_MODEL_DB": root / "api" / "model_configs.sqlite",
    }
    saved_env = {key: os.environ.get(key) for key in env_defaults}
    for key, value in env_defaults.items():
        os.environ.setdefault(key, str(value))

    # ---- 模块属性 ----
    from app.analysis import store as analysis_store
    from app.api import observability
    from app.api.services import agent_service
    from app.core import paths as core_paths
    from app.library import vector_index
    from app.llm import usage
    from app.memory import store as memory_store
    from app.rag import vector_store
    from app.reports import store as report_store
    from app.research import store as research_store
    from app.services import paper_ingestion_service
    from app.workflow import config as workflow_config
    from data.database import paper_registry

    # Chroma 也必须隔离：它现在是 ASCII 路径（%LOCALAPPDATA%/PaperFlow/chroma），
    # 测试里任何 get_vector_store() 都会读写生产向量库。
    # 注意三个模块都是 `from app.core.paths import CHROMA_DIR`，改源模块属性无效。
    chroma_root = root / "chroma"
    module_patches: list[tuple[object, str, Path]] = [
        (paper_registry, "DB_PATH", root / "database" / "paper_registry_v2.sqlite"),
        (analysis_store, "DEFAULT_PARSED_DIR", root / "parsed"),
        (observability, "_EVENT_FILE", root / "api" / "logs" / "events.jsonl"),
        (usage, "_USAGE_FILE", root / "api" / "usage.jsonl"),
        (memory_store, "DB_PATH", root / "database" / "agent_memory.sqlite"),
        (agent_service, "DEFAULT_CHECKPOINT", root / "api" / "agent_checkpoints.sqlite"),
        (workflow_config, "DEFAULT_CHECKPOINT_DB", root / "database" / "paperflow_checkpoints.sqlite"),
        (core_paths, "CHROMA_DIR", chroma_root),
        (vector_store, "CHROMA_DIR", chroma_root),
        (vector_index, "DEFAULT_CHROMA_DIR", chroma_root),
        (paper_ingestion_service, "CHROMA_DIR", chroma_root),
        (research_store, "DEFAULT_RESEARCH_DB", root / "api" / "research.sqlite"),
        (report_store, "DEFAULT_REPORT_DB", root / "api" / "report_versions.sqlite"),
        (report_store, "DEFAULT_SECTIONS_DIR", root / "reports" / "sections"),
    ]
    saved_attrs = [(module, name, getattr(module, name)) for module, name, _ in module_patches]
    for module, name, value in module_patches:
        setattr(module, name, value)
        value.parent.mkdir(parents=True, exist_ok=True)

    # ---- 绑定在函数签名上的默认值 ----
    saved_registry_defaults = paper_registry.PaperRegistry.__init__.__defaults__
    paper_registry.PaperRegistry.__init__.__defaults__ = (
        root / "database" / "paper_registry_v2.sqlite",
    )

    # ---- 导入时已构造的实例 ----
    saved_tracker_path = usage.tracker._path
    usage.tracker._path = root / "api" / "usage.jsonl"

    # 单例 store 若已被构造，会继续指向生产目录
    saved_store = vector_store._STORE
    vector_store._STORE = None

    try:
        yield root
    finally:
        for module, name, value in saved_attrs:
            setattr(module, name, value)
        paper_registry.PaperRegistry.__init__.__defaults__ = saved_registry_defaults
        usage.tracker._path = saved_tracker_path
        vector_store._STORE = saved_store
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
