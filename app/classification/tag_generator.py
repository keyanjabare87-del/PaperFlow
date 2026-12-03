"""标签生成与归一化：关键词标签、方法标签、应用领域。

为什么标签要单独一层
--------------------
分类必须来自受控体系（见 `category_schema.py`），标签则允许模型自由生成。
但"自由生成"不等于"原样入库"——同一个方法会被写成
``Transformer`` / ``transformer`` / ``Transformer 模型`` / ``自注意力``，
不归一化就永远统计不出"有多少篇论文用了 Transformer"。

因此本模块做三件事：
1. **归一化**：统一大小写/空白/标点，过滤无信息量的泛词（"method"、"paper"）。
2. **受控词表对齐**：命中 `taxonomy.method_tags` / `application_domains` 的标签
   改写为标准写法，并标记 ``source=controlled``；未命中的保留，标记 ``source=free``。
   —— 保留 free 标签是刻意的：新方法往往先以自由标签出现，这是发现词表缺口的信号。
3. **去重与限量**：同一类型内按归一化键去重，并按上限截断，避免标签爆炸。

标签来源（``source``）取值：
    ``controlled``：命中受控词表（标准化写法）
    ``free``：模型自由生成、未在词表中
    ``user``：人工修改（由 classification_service 写入）
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from .category_schema import Taxonomy

# 标签类型
TAG_KEYWORD = "keyword"
TAG_METHOD = "method"
TAG_APPLICATION = "application"

ALL_TAG_TYPES: tuple[str, ...] = (TAG_KEYWORD, TAG_METHOD, TAG_APPLICATION)

TAG_TYPE_LABELS: dict[str, str] = {
    TAG_KEYWORD: "关键词",
    TAG_METHOD: "方法",
    TAG_APPLICATION: "应用领域",
}

# 标签来源
SOURCE_CONTROLLED = "controlled"
SOURCE_FREE = "free"
SOURCE_USER = "user"

#: 各类标签数量上限（超出截断，避免"标签墙"）
MAX_KEYWORD_TAGS = 12
MAX_METHOD_TAGS = 10
MAX_APPLICATION_TAGS = 5

#: 单标签最大长度（字符）
MAX_TAG_LENGTH = 40

#: 无信息量的泛词：作为标签毫无区分度
_GENERIC_WORDS: frozenset[str] = frozenset(
    {
        "paper",
        "study",
        "research",
        "method",
        "methods",
        "approach",
        "model",
        "models",
        "result",
        "results",
        "analysis",
        "experiment",
        "experiments",
        "performance",
        "data",
        "propose",
        "proposed",
        "framework",
        "system",
        "technique",
        "论文",
        "研究",
        "方法",
        "模型",
        "实验",
        "结果",
    }
)

_WS_RE = re.compile(r"\s+")
_PUNCT_EDGE_RE = re.compile(r"^[\s\-–—·•,;:()\[\]{}\"'“”‘’]+|[\s\-–—·•,;:()\[\]{}\"'“”‘’]+$")

#: 受控匹配前可剥离的泛化后缀：让 "Transformer Architecture" 归一到 "Transformer"。
#: 只剥离尾部泛词，不动核心词——"Multi-head Self-Attention" 不会被改成 "Attention"，
#: 因为那样会丢掉 "multi-head" 这个有区分度的信息。
_GENERIC_SUFFIXES: tuple[str, ...] = (
    " architectures",
    " architecture",
    " models",
    " model",
    " methods",
    " method",
    " approaches",
    " approach",
    " frameworks",
    " framework",
    " mechanisms",
    " mechanism",
    " networks",
    " network",
    " techniques",
    " technique",
    " algorithms",
    " algorithm",
    " based",
)


def normalize_tag(text: str | None) -> str:
    """标签归一化：去首尾标点/空白、折叠内部空白、限长。

    不做小写化——``Transformer`` 与 ``transformer`` 的展示形态应保留，
    去重时才用 :func:`tag_key`。
    """
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", str(text))
    value = _PUNCT_EDGE_RE.sub("", value)
    value = _WS_RE.sub(" ", value).strip()
    return value[:MAX_TAG_LENGTH]


def tag_key(text: str | None) -> str:
    """去重用的归一化键：小写 + 去标点 + 折叠空白。"""
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", str(text)).lower()
    value = re.sub(r"[^\w\u4e00-\u9fff]+", " ", value)
    return _WS_RE.sub(" ", value).strip()


def is_generic(text: str | None) -> bool:
    """是否为无区分度的泛词。"""
    return tag_key(text) in _GENERIC_WORDS


def strip_generic_suffix(key: str) -> str:
    """反复剥离尾部泛化后缀（``transformer architecture`` → ``transformer``）。"""
    current = key
    changed = True
    while changed:
        changed = False
        for suffix in _GENERIC_SUFFIXES:
            if current.endswith(suffix) and len(current) > len(suffix) + 2:
                current = current[: -len(suffix)].strip()
                changed = True
    return current


@dataclass(frozen=True)
class Tag:
    """一个标签及其来源。"""

    text: str
    tag_type: str
    source: str = SOURCE_FREE

    @property
    def key(self) -> str:
        return tag_key(self.text)

    def to_dict(self) -> dict[str, str]:
        return {"tag": self.text, "tag_type": self.tag_type, "source": self.source}


@dataclass
class TagSet:
    """一篇论文的全部标签。"""

    keywords: list[Tag] = field(default_factory=list)
    methods: list[Tag] = field(default_factory=list)
    applications: list[Tag] = field(default_factory=list)

    def by_type(self, tag_type: str) -> list[Tag]:
        return {
            TAG_KEYWORD: self.keywords,
            TAG_METHOD: self.methods,
            TAG_APPLICATION: self.applications,
        }.get(tag_type, [])

    def all_tags(self) -> list[Tag]:
        return [*self.keywords, *self.methods, *self.applications]

    def texts(self, tag_type: str | None = None) -> list[str]:
        if tag_type is None:
            return [tag.text for tag in self.all_tags()]
        return [tag.text for tag in self.by_type(tag_type)]

    def keys(self, tag_type: str) -> set[str]:
        return {tag.key for tag in self.by_type(tag_type)}

    @property
    def total(self) -> int:
        return len(self.keywords) + len(self.methods) + len(self.applications)

    def to_dicts(self) -> list[dict[str, str]]:
        return [tag.to_dict() for tag in self.all_tags()]


class TagGenerator:
    """把模型输出与受控词表对齐，产出可入库的 :class:`TagSet`。"""

    def __init__(self, taxonomy: Taxonomy | None = None) -> None:
        self.taxonomy = taxonomy
        self._method_index = self._build_index(taxonomy.method_tags if taxonomy else ())
        self._domain_index = self._build_index(taxonomy.application_domains if taxonomy else ())

    @staticmethod
    def _build_index(values: Sequence[str]) -> dict[str, str]:
        """归一化键 → 标准写法（先注册者优先）。"""
        index: dict[str, str] = {}
        for value in values:
            text = normalize_tag(value)
            key = tag_key(text)
            if key and key not in index:
                index[key] = text
        return index

    # ---------------------------- 构建 ---------------------------- #

    def build(
        self,
        keywords: Iterable[str] | None = None,
        methods: Iterable[str] | None = None,
        applications: Iterable[str] | None = None,
        extra_keywords: Iterable[str] | None = None,
    ) -> TagSet:
        """生成标签集合。

        Args:
            keywords: 模型给出的关键词。
            methods: 模型给出的方法标签（会与受控词表对齐）。
            applications: 模型给出的应用领域（会与受控词表对齐）。
            extra_keywords: 附加关键词（例如分析结果里的研究领域），并入关键词。
        """
        return TagSet(
            keywords=self._normalize_group(
                [*(keywords or []), *(extra_keywords or [])],
                TAG_KEYWORD,
                limit=MAX_KEYWORD_TAGS,
                controlled_index=None,
            ),
            methods=self._normalize_group(
                methods, TAG_METHOD, limit=MAX_METHOD_TAGS, controlled_index=self._method_index
            ),
            applications=self._normalize_group(
                applications,
                TAG_APPLICATION,
                limit=MAX_APPLICATION_TAGS,
                controlled_index=self._domain_index,
            ),
        )

    @staticmethod
    def _match_controlled(key: str, controlled_index: dict[str, str]) -> str | None:
        """把标签匹配到受控词表的标准写法。

        三级匹配，越靠后越宽松：
            1. 完全相同（``transformer``）
            2. 剥离泛化后缀后相同（``transformer architecture`` → ``transformer``）
            3. **以受控词开头**（``transformer encoder`` → ``transformer``）

        第 3 条是刻意限定的：只认前缀，不认任意包含。
        否则 ``multi-head self-attention`` 会被归一成 ``attention``，
        丢掉 "multi-head" 这个论文的核心信息——规范化的代价不应是信息损失。
        """
        canonical = controlled_index.get(key)
        if canonical:
            return canonical

        stripped = strip_generic_suffix(key)
        canonical = controlled_index.get(stripped)
        if canonical:
            return canonical

        for controlled_key, spelling in controlled_index.items():
            if not controlled_key or len(controlled_key) < 4:
                continue
            if stripped.startswith(controlled_key + " ") or stripped.startswith(controlled_key + "-"):
                return spelling
        return None

    def _normalize_group(
        self,
        values: Iterable[str] | None,
        tag_type: str,
        limit: int,
        controlled_index: dict[str, str] | None,
    ) -> list[Tag]:
        """归一化一组标签：清洗 → 过滤泛词 → 对齐词表 → 去重 → 限量。"""
        if not values:
            return []

        seen: set[str] = set()
        tags: list[Tag] = []

        for raw in values:
            text = normalize_tag(raw)
            if not text:
                continue
            key = tag_key(text)
            if not key or is_generic(text):
                continue
            if key in seen:
                continue

            if controlled_index is not None:
                canonical = self._match_controlled(key, controlled_index)
                if canonical:
                    canonical_key = tag_key(canonical)
                    # 不同原始写法（Transformer Encoder / Transformer Decoder）
                    # 可能归一到同一标准写法，已存在则跳过，避免重复计数
                    if canonical_key in seen:
                        continue
                    tags.append(Tag(text=canonical, tag_type=tag_type, source=SOURCE_CONTROLLED))
                    seen.add(key)
                    seen.add(canonical_key)
                    continue

            tags.append(Tag(text=text, tag_type=tag_type, source=SOURCE_FREE))
            seen.add(key)

            if len(tags) >= limit:
                break

        return tags[:limit]

    # ---------------------------- 人工修改 ---------------------------- #

    def merge_user_tags(
        self,
        tag_set: TagSet,
        tag_type: str,
        add: Sequence[str] | None = None,
        remove: Sequence[str] | None = None,
    ) -> TagSet:
        """在现有标签上追加/删除人工标签（``source=user``）。

        人工添加的标签不做泛词过滤——用户明确想要就保留，
        但仍去重并受数量上限约束。
        """
        bucket = tag_set.by_type(tag_type)
        remove_keys = {tag_key(item) for item in (remove or []) if tag_key(item)}

        kept = [tag for tag in bucket if tag.key not in remove_keys]
        existing = {tag.key for tag in kept}

        for raw in add or []:
            text = normalize_tag(raw)
            key = tag_key(text)
            if not text or not key or key in existing:
                continue
            kept.append(Tag(text=text, tag_type=tag_type, source=SOURCE_USER))
            existing.add(key)

        limit = {
            TAG_KEYWORD: MAX_KEYWORD_TAGS,
            TAG_METHOD: MAX_METHOD_TAGS,
            TAG_APPLICATION: MAX_APPLICATION_TAGS,
        }.get(tag_type, MAX_KEYWORD_TAGS)

        kept = kept[:limit]

        if tag_type == TAG_KEYWORD:
            tag_set.keywords = kept
        elif tag_type == TAG_METHOD:
            tag_set.methods = kept
        else:
            tag_set.applications = kept
        return tag_set

    def replace_tags(self, tag_type: str, values: Sequence[str]) -> TagSet:
        """整体替换某一类标签（人工编辑场景，全部标记 ``source=user``）。"""
        bucket: list[Tag] = []
        seen: set[str] = set()
        limit = {
            TAG_KEYWORD: MAX_KEYWORD_TAGS,
            TAG_METHOD: MAX_METHOD_TAGS,
            TAG_APPLICATION: MAX_APPLICATION_TAGS,
        }.get(tag_type, MAX_KEYWORD_TAGS)

        for raw in values:
            text = normalize_tag(raw)
            key = tag_key(text)
            if not text or not key or key in seen:
                continue
            bucket.append(Tag(text=text, tag_type=tag_type, source=SOURCE_USER))
            seen.add(key)
            if len(bucket) >= limit:
                break

        tag_set = TagSet()
        if tag_type == TAG_KEYWORD:
            tag_set.keywords = bucket
        elif tag_type == TAG_METHOD:
            tag_set.methods = bucket
        else:
            tag_set.applications = bucket
        return tag_set
