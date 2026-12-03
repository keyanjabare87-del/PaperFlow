"""分类体系：加载、校验、解析（模型输出 → 体系内节点）。

设计要点
--------
1. **体系是唯一事实来源**：模型只能在给定体系内选择分类。
   本模块提供「按名称/别名/ID 解析」的能力，解析失败的分类会被标记待确认，
   而不是把模型自由生成的词直接当成分类存下来。
2. **层级不设限**：`children` 可任意嵌套；对外提供 l1/l2/l3 便捷访问，
   更深层仍保留在 `CategoryPath.nodes` 里。
3. **格式双支持**：默认 `config/taxonomy.yaml`（便于人工编辑、可写注释）；
   同时支持 `.json`（无 PyYAML 依赖）。按后缀自动选择。
4. **不静默容错**：ID 重复、父级不存在、children 不是列表等问题直接报错，
   避免带着坏体系跑分类（错一次会影响整批结果）。

扩展方式：编辑 `config/taxonomy.yaml` 的 `categories`，无需改代码。
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = PROJECT_ROOT / "config"

#: 默认体系文件（按顺序探测，先找到先用）
DEFAULT_TAXONOMY_CANDIDATES: tuple[Path, ...] = (
    CONFIG_DIR / "taxonomy.yaml",
    CONFIG_DIR / "taxonomy.yml",
    CONFIG_DIR / "taxonomy.json",
)


class TaxonomyError(ValueError):
    """体系文件格式或结构非法。"""


def _normalize_label(text: str | None) -> str:
    """归一化用于匹配的标签：NFKC、小写、去标点、折叠空白。"""
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", str(text)).lower()
    value = re.sub(r"[^\w\u4e00-\u9fff]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


@dataclass(frozen=True)
class CategoryNode:
    """体系中的一个分类节点。"""

    id: str
    name: str
    #: 从根到本节点的 id 路径，如 ``("machine-learning", "deep-learning", "transformer")``
    path: tuple[str, ...]
    #: 从根到本节点的显示名路径
    name_path: tuple[str, ...]
    level: int
    description: str = ""
    aliases: tuple[str, ...] = ()
    parent_id: str | None = None

    @property
    def l1(self) -> str:
        return self.name_path[0] if self.name_path else self.name

    @property
    def l2(self) -> str | None:
        return self.name_path[1] if len(self.name_path) > 1 else None

    @property
    def l3(self) -> str | None:
        return self.name_path[2] if len(self.name_path) > 2 else None

    def labels(self) -> tuple[str, ...]:
        """可用于匹配的写法：名称 + 别名。"""
        return (self.name, *self.aliases)


@dataclass
class CategoryPath:
    """一条分类路径（可能只有一级）。"""

    nodes: tuple[CategoryNode, ...]

    @property
    def l1(self) -> str | None:
        return self.nodes[0].name if self.nodes else None

    @property
    def l2(self) -> str | None:
        return self.nodes[1].name if len(self.nodes) > 1 else None

    @property
    def l3(self) -> str | None:
        return self.nodes[2].name if len(self.nodes) > 2 else None

    @property
    def leaf(self) -> CategoryNode | None:
        return self.nodes[-1] if self.nodes else None

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(node.id for node in self.nodes)

    def display(self, limit: int = 3) -> str:
        return " / ".join(node.name for node in self.nodes[:limit])

    def to_dict(self) -> dict[str, Any]:
        return {
            "l1": self.l1,
            "l2": self.l2,
            "l3": self.l3,
            "l1_id": self.nodes[0].id if self.nodes else None,
            "l2_id": self.nodes[1].id if len(self.nodes) > 1 else None,
            "l3_id": self.nodes[2].id if len(self.nodes) > 2 else None,
            "ids": list(self.ids),
            "names": [node.name for node in self.nodes],
        }


@dataclass
class Taxonomy:
    """可配置分类体系。"""

    version: str
    name: str
    #: id → 节点
    nodes: dict[str, CategoryNode] = field(default_factory=dict)
    #: 归一化标签 → id（含名称与别名）
    _label_index: dict[str, str] = field(default_factory=dict, repr=False)
    #: 父 id → 子 id 列表（保持文件顺序）
    children_map: dict[str, list[str]] = field(default_factory=dict, repr=False)
    roots: list[str] = field(default_factory=list, repr=False)
    method_tags: tuple[str, ...] = ()
    application_domains: tuple[str, ...] = ()
    source_path: Path | None = None

    # ---------------------------- 查询 ---------------------------- #

    def get(self, node_id: str) -> CategoryNode | None:
        return self.nodes.get(node_id)

    def resolve(self, label: str | None) -> CategoryNode | None:
        """把模型给的分类名解析为体系节点。

        依次尝试：精确 ID → 归一化名称/别名。不做模糊匹配——
        宁可判为"体系外"交人工确认，也不要猜错分类。
        """
        if not label:
            return None
        text = str(label).strip()
        if text in self.nodes:
            return self.nodes[text]

        key = _normalize_label(text)
        if not key:
            return None
        node_id = self._label_index.get(key)
        return self.nodes.get(node_id) if node_id else None

    def resolve_path(
        self,
        labels: list[str] | tuple[str, ...] | None,
        *,
        max_depth: int = 3,
    ) -> tuple[CategoryPath | None, list[str]]:
        """解析一条分类路径。

        逐段解析，并要求父子关系成立（``Deep Learning`` 不能挂在
        ``Optimization`` 下面）。

        **部分解析语义**：解析到第 N 段失败时，保留前 N-1 段作为前缀，
        并把失败片段放入 ``unresolved``。这样「一级正确、二级模型编错」
        时仍能保住房主分类，同时由上层标记 ``needs_review``——
        比整条路径丢弃更实用，也不会把错误片段当真。
        若第一段就失败，则返回 ``(None, unresolved)``。

        Returns:
            ``(路径或 None, 未解析片段列表)``
        """
        if not labels:
            return None, []

        resolved: list[CategoryNode] = []
        unresolved: list[str] = []

        for raw in labels:
            if len(resolved) >= max_depth:
                break
            text = str(raw or "").strip()
            if not text:
                continue

            node = self.resolve(text)
            if node is None:
                unresolved.append(text)
                continue

            if resolved:
                parent = resolved[-1]
                if node.parent_id != parent.id:
                    # 名称对得上但层级不对：尝试在该父级下找同名子节点
                    sibling = self._find_child_by_label(parent.id, text)
                    if sibling is None:
                        unresolved.append(text)
                        continue
                    resolved.append(sibling)
                    continue

            if not resolved and node.parent_id is not None:
                # 模型跳过了父级：按节点自带路径补齐祖先
                resolved.extend(self._ancestors(node))
                continue

            resolved.append(node)

        if not resolved:
            return None, unresolved

        # 去重（补齐祖先时可能重复）
        deduped: list[CategoryNode] = []
        for node in resolved:
            if not deduped or deduped[-1].id != node.id:
                deduped.append(node)

        return CategoryPath(nodes=tuple(deduped)), unresolved

    def _ancestors(self, node: CategoryNode) -> list[CategoryNode]:
        chain: list[CategoryNode] = []
        for node_id in node.path:
            ancestor = self.nodes.get(node_id)
            if ancestor is not None:
                chain.append(ancestor)
        return chain

    def _find_child_by_label(self, parent_id: str, label: str) -> CategoryNode | None:
        key = _normalize_label(label)
        for child_id in self.children_map.get(parent_id, []):
            child = self.nodes.get(child_id)
            if child is None:
                continue
            if any(_normalize_label(candidate) == key for candidate in child.labels()):
                return child
        return None

    def children(self, node_id: str) -> list[CategoryNode]:
        return [self.nodes[child] for child in self.children_map.get(node_id, []) if child in self.nodes]

    def iter_nodes(self) -> Iterator[CategoryNode]:
        """按文件顺序（先序）遍历全部节点。"""
        for root_id in self.roots:
            yield from self._walk(root_id)

    def _walk(self, node_id: str) -> Iterator[CategoryNode]:
        node = self.nodes.get(node_id)
        if node is None:
            return
        yield node
        for child_id in self.children_map.get(node_id, []):
            yield from self._walk(child_id)

    # ---------------------------- 提示词 ---------------------------- #

    def to_prompt_outline(self, max_nodes: int = 80) -> str:
        """生成给模型看的分类大纲（缩进 + 名称 + 简要说明）。

        只列名称不列 ID：让模型"抄名字"比"抄 ID"更可靠（名字有语义，
        模型不易张冠李戴）；解析时再用名称反查 ID。
        """
        lines: list[str] = []
        count = 0
        for node in self.iter_nodes():
            if count >= max_nodes:
                lines.append("…（其余分类未列出，请从以上分类中选择最接近的）")
                break
            indent = "  " * (node.level - 1)
            suffix = f"：{node.description}" if node.description else ""
            lines.append(f"{indent}- {node.name}{suffix}")
            count += 1
        return "\n".join(lines)

    def statistics(self) -> dict[str, int]:
        levels: dict[int, int] = {}
        for node in self.nodes.values():
            levels[node.level] = levels.get(node.level, 0) + 1
        return {
            "nodes": len(self.nodes),
            "roots": len(self.roots),
            **{f"level_{level}": count for level, count in sorted(levels.items())},
        }


# --------------------------------------------------------------------------- #
# 加载
# --------------------------------------------------------------------------- #


def _read_raw(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()

    if suffix in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover
            raise TaxonomyError(
                "读取 YAML 体系需要 PyYAML；请安装 pyyaml，或改用 taxonomy.json"
            ) from exc
        try:
            data = yaml.safe_load(text)
        except Exception as exc:
            raise TaxonomyError(f"YAML 解析失败（{path.name}）：{exc}") from exc
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TaxonomyError(f"JSON 解析失败（{path.name}）：{exc}") from exc

    if not isinstance(data, dict):
        raise TaxonomyError(f"体系文件顶层必须是对象，实际为 {type(data).__name__}")
    return data


def _build_nodes(
    raw_categories: Any,
    taxonomy: Taxonomy,
    parent: CategoryNode | None = None,
) -> None:
    if not isinstance(raw_categories, list):
        raise TaxonomyError("categories 必须是列表")

    for item in raw_categories:
        if not isinstance(item, dict):
            raise TaxonomyError(f"分类项必须是对象，实际为 {type(item).__name__}")

        node_id = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not node_id or not name:
            raise TaxonomyError(f"分类项缺少 id 或 name：{item}")
        if node_id in taxonomy.nodes:
            raise TaxonomyError(f"分类 id 重复：{node_id}")

        path = (*parent.path, node_id) if parent else (node_id,)
        name_path = (*parent.name_path, name) if parent else (name,)

        aliases_raw = item.get("aliases") or []
        if isinstance(aliases_raw, str):
            aliases_raw = [aliases_raw]
        aliases = tuple(str(alias).strip() for alias in aliases_raw if str(alias).strip())

        node = CategoryNode(
            id=node_id,
            name=name,
            path=path,
            name_path=name_path,
            level=len(path),
            description=str(item.get("description") or "").strip(),
            aliases=aliases,
            parent_id=parent.id if parent else None,
        )
        taxonomy.nodes[node_id] = node

        if parent is None:
            taxonomy.roots.append(node_id)
        else:
            taxonomy.children_map.setdefault(parent.id, []).append(node_id)

        # 名称与别名都进索引；同一标签映射到多个节点时保留先注册的（先序靠前）
        for label in node.labels():
            key = _normalize_label(label)
            if key and key not in taxonomy._label_index:
                taxonomy._label_index[key] = node_id

        children = item.get("children")
        if children:
            _build_nodes(children, taxonomy, parent=node)


def load_taxonomy(path: str | Path | None = None) -> Taxonomy:
    """加载分类体系。

    Args:
        path: 体系文件路径；None 时按 `DEFAULT_TAXONOMY_CANDIDATES` 顺序探测。

    Raises:
        FileNotFoundError: 找不到体系文件。
        TaxonomyError: 结构非法。
    """
    target = Path(path) if path else next(
        (candidate for candidate in DEFAULT_TAXONOMY_CANDIDATES if candidate.exists()), None
    )
    if target is None:
        raise FileNotFoundError(
            "未找到分类体系文件，请创建 config/taxonomy.yaml（可参考文档）"
        )
    if not target.exists():
        raise FileNotFoundError(f"分类体系文件不存在：{target}")

    data = _read_raw(target)

    taxonomy = Taxonomy(
        version=str(data.get("version") or "unknown"),
        name=str(data.get("name") or target.stem),
        source_path=target,
    )

    _build_nodes(data.get("categories") or [], taxonomy)

    if not taxonomy.nodes:
        raise TaxonomyError("体系为空：categories 下没有任何分类")

    method_tags = data.get("method_tags") or []
    application_domains = data.get("application_domains") or []
    taxonomy.method_tags = tuple(str(tag).strip() for tag in method_tags if str(tag).strip())
    taxonomy.application_domains = tuple(
        str(domain).strip() for domain in application_domains if str(domain).strip()
    )

    return taxonomy


def default_taxonomy_path() -> Path | None:
    """返回当前生效的体系文件路径（用于状态展示）。"""
    return next((c for c in DEFAULT_TAXONOMY_CANDIDATES if c.exists()), None)
