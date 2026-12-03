"""Dify 资产离线校验（不依赖 Docker / Dify 运行时）。

检查项
------
1. OpenAPI：YAML 可解析、operationId 唯一、路径在 PaperFlow 实际路由中存在。
2. Chatflow：YAML 可解析、图结构完整（边两端节点存在）、意图分类每一类都有出边、
   answer 节点引用的变量存在、所有 code 节点代码可编译。
3. HTTP 节点：URL 中的路径在 PaperFlow 路由表中存在；都带 `X-API-Key` 头。
4. 安全：资产中不得出现形如 `sk-` 的疑似密钥。

用法::

    python tools/validate_dify_assets.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OPENAPI = PROJECT_ROOT / "dify" / "paperflow_openapi.yaml"
CHATFLOW = PROJECT_ROOT / "dify" / "dsl" / "paperflow_chatflow.yml"

_SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}")


def _load(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"缺少文件：{path}")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _api_paths() -> set[str]:
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from app.api.main import create_app

    schema = create_app().openapi()
    return set((schema.get("paths") or {}).keys())


def _normalize(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{param}", path)


def check_openapi(problems: list[str], notes: list[str]) -> None:
    doc = _load(OPENAPI)
    paths = doc.get("paths") or {}
    ops: list[str] = []
    for path, methods in paths.items():
        for method, spec in (methods or {}).items():
            if method.lower() not in ("get", "post", "put", "delete", "patch"):
                continue
            op = (spec or {}).get("operationId")
            if not op:
                problems.append(f"OpenAPI {method.upper()} {path} 缺少 operationId")
                continue
            ops.append(op)
    duplicates = {op for op in ops if ops.count(op) > 1}
    if duplicates:
        problems.append(f"OpenAPI operationId 重复：{sorted(duplicates)}")

    known = {_normalize(p) for p in _api_paths()}
    for path in paths:
        if _normalize(path) not in known:
            problems.append(f"OpenAPI 路径在 PaperFlow 中不存在：{path}")
    notes.append(f"OpenAPI：{len(paths)} 条路径 / {len(ops)} 个工具")


def check_chatflow(problems: list[str], notes: list[str]) -> None:
    doc = _load(CHATFLOW)
    graph = (doc.get("workflow") or {}).get("graph") or {}
    nodes = {node.get("id"): node for node in graph.get("nodes") or []}
    edges = graph.get("edges") or []

    if doc.get("app", {}).get("mode") != "advanced-chat":
        problems.append("Chatflow mode 不是 advanced-chat")

    for edge in edges:
        if edge.get("source") not in nodes:
            problems.append(f"边 {edge.get('id')} 的 source 不存在：{edge.get('source')}")
        if edge.get("target") not in nodes:
            problems.append(f"边 {edge.get('id')} 的 target 不存在：{edge.get('target')}")

    outgoing: dict[str, set[str]] = {}
    for edge in edges:
        outgoing.setdefault(edge.get("source"), set()).add(str(edge.get("sourceHandle")))

    intent = next(
        (n for n in nodes.values() if (n.get("data") or {}).get("type") == "question-classifier"),
        None,
    )
    if intent is None:
        problems.append("未找到 question-classifier 节点")
    else:
        classes = (intent.get("data") or {}).get("classes") or []
        handles = outgoing.get(intent.get("id"), set())
        for item in classes:
            if item.get("id") not in handles:
                problems.append(f"意图 {item.get('id')} 没有出边")
        notes.append(f"Chatflow：{len(nodes)} 节点 / {len(edges)} 边 / {len(classes)} 类意图")

    code_nodes = 0
    for node in nodes.values():
        data = node.get("data") or {}
        if data.get("type") != "code":
            continue
        code_nodes += 1
        try:
            compile(data.get("code") or "", f"<{node.get('id')}>", "exec")
        except SyntaxError as exc:
            problems.append(f"代码节点 {node.get('id')} 语法错误：{exc}")

        # 输入变量必须指向已存在的节点输出
        for var in data.get("variables") or []:
            selector = var.get("value_selector") or []
            if selector and selector[0] not in nodes and selector[0] not in ("sys", "env"):
                problems.append(
                    f"代码节点 {node.get('id')} 的变量 {var.get('variable')} 指向不存在的节点 {selector[0]}"
                )
    notes.append(f"代码节点：{code_nodes} 个（全部通过 compile）")

    known = {_normalize(p) for p in _api_paths()}
    http_nodes = 0
    for node in nodes.values():
        data = node.get("data") or {}
        if data.get("type") != "http-request":
            continue
        http_nodes += 1
        url = str(data.get("url") or "")
        # 去掉 Dify 变量后取路径
        cleaned = re.sub(r"\{\{#[^#]+#\}\}", "X", url)
        path = urlparse(cleaned).path or ""
        # 变量路径（如 /papers{{#...#}}）无法静态还原，跳过严格匹配
        if "{{" not in url and _normalize(path) not in known:
            problems.append(f"HTTP 节点 {node.get('id')} 的路径不存在：{path}")
        if "X-API-Key" not in str(data.get("headers") or ""):
            problems.append(f"HTTP 节点 {node.get('id')} 缺少 X-API-Key 头")
    notes.append(f"HTTP 节点：{http_nodes} 个（均带鉴权头）")

    for node in nodes.values():
        data = node.get("data") or {}
        if data.get("type") != "answer":
            continue
        for ref in re.findall(r"\{\{#([A-Za-z0-9_]+)\.", str(data.get("answer") or "")):
            if ref not in nodes and ref not in ("sys", "env"):
                problems.append(f"answer 节点 {node.get('id')} 引用了不存在的节点 {ref}")


def check_secrets(problems: list[str]) -> None:
    for path in (OPENAPI, CHATFLOW):
        text = path.read_text(encoding="utf-8")
        if _SECRET_RE.search(text):
            problems.append(f"{path.name} 中疑似包含明文 API Key（匹配 sk-*）")


def main() -> int:
    problems: list[str] = []
    notes: list[str] = []

    check_openapi(problems, notes)
    check_chatflow(problems, notes)
    check_secrets(problems)

    print("Dify 资产离线校验")
    print("=" * 50)
    for note in notes:
        print("·", note)
    if problems:
        print("\n发现问题：")
        for item in problems:
            print("✗", item)
        return 1
    print("\n全部检查通过（未验证 Dify 真机导入与运行）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
