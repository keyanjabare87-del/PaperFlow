"""论文分类器：调用 Qwen 产出分类与标签，并强制落到受控体系内。

职责边界
--------
本模块只负责「让模型产出结构化分类，并把结果解析/校验成可入库的对象」。
持久化与人工修改在 `classification_service.py`，标签归一化在 `tag_generator.py`。

质量控制（对应需求"不要完全依赖模型自由生成分类"）
--------------------------------------------------
1. **提示词层**：把体系大纲塞进提示词，并要求"名称必须与体系完全一致"。
2. **解析层**：用 :meth:`Taxonomy.resolve_path` 反查节点，逐段校验父子关系。
   解析失败不是"猜一个最接近的"，而是标记 ``needs_review`` 并把原始值留下。
3. **置信度层**：低于阈值（默认 0.6）同样标记待人工确认。
4. **交叉校验**：模型给的二级分类若不属于它自己给的一级分类，会被拒绝并记原因。

模型输出的容错
--------------
4B 模型常见的三种偏差都做了处理：
- ``category_path`` 写成字符串（``"A > B"``）→ 按 ``>``/``/`` 拆分；
- 分类名大小写/标点不一致 → 归一化后匹配（含别名）；
- JSON 非法 → 带错误信息重试一次。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.llm.client import OllamaClient

from .category_schema import CategoryPath, Taxonomy, load_taxonomy
from .tag_generator import (
    TAG_APPLICATION,
    TAG_KEYWORD,
    TAG_METHOD,
    Tag,
    TagGenerator,
    TagSet,
    tag_key,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROMPT_PATH = PROJECT_ROOT / "prompts" / "paper_classification.txt"

#: 提示词版本（与 analysis 的 structured-v1 独立演进）
PROMPT_VERSION = "classify-v1"

#: 默认置信度阈值：低于此值标记待人工确认
DEFAULT_CONFIDENCE_THRESHOLD = 0.6

#: 输出 token 上限（分类 JSON 很小，留足余量）
DEFAULT_NUM_PREDICT = 900

#: 附加分类最多几条
MAX_ADDITIONAL_PATHS = 2

_TAXONOMY_PLACEHOLDER = "<<TAXONOMY>>"
_INFO_PLACEHOLDER = "<<PAPER_INFO>>"

_THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.IGNORECASE | re.DOTALL)
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_PATH_SPLIT_RE = re.compile(r"\s*(?:>|→|/|\||::)\s*")


class ClassificationError(RuntimeError):
    """分类失败（重试耗尽）。"""

    def __init__(self, message: str, raw_output: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.raw_output = raw_output


# --------------------------------------------------------------------------- #
# 输入
# --------------------------------------------------------------------------- #


@dataclass
class ClassificationInput:
    """分类所需的论文信息（由 analysis_service 的结果整理而来）。"""

    paper_id: str
    title: str
    abstract: str = ""
    research_problem: str = ""
    methodology: str = ""
    experimental: str = ""
    contributions: str = ""
    research_field: str = ""
    keywords: list[str] = field(default_factory=list)
    datasets: list[str] = field(default_factory=list)

    def to_prompt_block(self) -> str:
        """渲染为提示词中的论文信息块（空字段不占篇幅）。"""
        lines = [f"标题：{self.title}"]
        if self.abstract:
            lines.append(f"摘要：{self.abstract[:1200]}")
        if self.research_problem:
            lines.append(f"研究问题：{self.research_problem}")
        if self.methodology:
            lines.append(f"研究方法：{self.methodology}")
        if self.experimental:
            lines.append(f"实验内容：{self.experimental}")
        if self.contributions:
            lines.append(f"主要贡献：{self.contributions}")
        if self.datasets:
            lines.append(f"数据集：{', '.join(self.datasets[:6])}")
        if self.research_field:
            lines.append(f"作者自述领域：{self.research_field}")
        if self.keywords:
            lines.append(f"关键词：{', '.join(self.keywords[:10])}")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 模型输出结构
# --------------------------------------------------------------------------- #


class RawClassification(BaseModel):
    """模型原始输出（尚未与体系对齐）。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    category_path: list[str] = Field(default_factory=list)
    additional_categories: list[list[str]] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    methods: list[str] = Field(default_factory=list)
    applications: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    reasoning: str = ""

    @field_validator("category_path", mode="before")
    @classmethod
    def _coerce_path(cls, value: Any) -> Any:
        return _coerce_path_list(value)

    @field_validator("additional_categories", mode="before")
    @classmethod
    def _coerce_additional(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, (str, list)) and not isinstance(value, list):
            value = [value]
        result: list[list[str]] = []
        for item in value if isinstance(value, list) else []:
            path = _coerce_path_list(item)
            if path:
                result.append(path)
        return result[:MAX_ADDITIONAL_PATHS]

    @field_validator("keywords", "methods", "applications", mode="before")
    @classmethod
    def _coerce_str_list(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, str):
            return [part.strip() for part in re.split(r"[,，;；]", value) if part.strip()]
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return []

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_confidence(cls, value: Any) -> Any:
        if value is None:
            return 0.0
        if isinstance(value, str):
            text = value.strip().rstrip("%")
            try:
                number = float(text)
            except ValueError:
                return 0.0
            # 模型偶尔返回百分数
            if "%" in value or number > 1.0:
                number = number / 100.0
            return max(0.0, min(1.0, number))
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.0
        if number > 1.0:
            number = number / 100.0
        return max(0.0, min(1.0, number))


def _coerce_path_list(value: Any) -> list[str]:
    """把 ``"A > B"`` / ``["A","B"]`` / ``"A"`` 统一成路径列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        return [part.strip() for part in _PATH_SPLIT_RE.split(text) if part.strip()]
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    parts.extend([p.strip() for p in _PATH_SPLIT_RE.split(text) if p.strip()])
            elif isinstance(item, dict):
                name = item.get("name") or item.get("category") or item.get("id")
                if name:
                    parts.append(str(name).strip())
        return parts
    return []


# --------------------------------------------------------------------------- #
# 最终结果
# --------------------------------------------------------------------------- #


class Classification(BaseModel):
    """可入库的分类结果（已与体系对齐）。"""

    model_config = ConfigDict(extra="ignore")

    paper_id: str
    title: str = ""

    #: 主分类路径（解析成功时非空）
    path_ids: list[str] = Field(default_factory=list)
    path_names: list[str] = Field(default_factory=list)
    #: 附加分类路径（多标签）
    additional_paths: list[list[str]] = Field(default_factory=list)
    #: 模型原始给出的路径（解析失败时用于人工核对）
    raw_path: list[str] = Field(default_factory=list)

    confidence: float = 0.0
    needs_review: bool = False
    review_reasons: list[str] = Field(default_factory=list)
    reasoning: str = ""

    keywords: list[Tag] = Field(default_factory=list)
    methods: list[Tag] = Field(default_factory=list)
    applications: list[Tag] = Field(default_factory=list)

    model: str = ""
    prompt_version: str = ""
    taxonomy_version: str = ""
    created_at: str = ""

    @property
    def l1(self) -> str | None:
        return self.path_names[0] if self.path_names else None

    @property
    def l2(self) -> str | None:
        return self.path_names[1] if len(self.path_names) > 1 else None

    @property
    def l3(self) -> str | None:
        return self.path_names[2] if len(self.path_names) > 2 else None

    def tag_set(self) -> TagSet:
        return TagSet(keywords=list(self.keywords), methods=list(self.methods), applications=list(self.applications))

    def display_path(self) -> str:
        return " / ".join(self.path_names) if self.path_names else "（未分类）"

    def to_dict(self) -> dict[str, Any]:
        return {
            "paper_id": self.paper_id,
            "title": self.title,
            "l1": self.l1,
            "l2": self.l2,
            "l3": self.l3,
            "path_ids": list(self.path_ids),
            "path_names": list(self.path_names),
            "additional_paths": [list(path) for path in self.additional_paths],
            "raw_path": list(self.raw_path),
            "confidence": round(self.confidence, 4),
            "needs_review": self.needs_review,
            "review_reasons": list(self.review_reasons),
            "reasoning": self.reasoning,
            "keywords": [tag.to_dict() for tag in self.keywords],
            "methods": [tag.to_dict() for tag in self.methods],
            "applications": [tag.to_dict() for tag in self.applications],
            "model": self.model,
            "prompt_version": self.prompt_version,
            "taxonomy_version": self.taxonomy_version,
            "created_at": self.created_at,
        }


# --------------------------------------------------------------------------- #
# 分类器
# --------------------------------------------------------------------------- #


class PaperClassifier:
    """把论文信息分类到受控体系，并生成标签。"""

    def __init__(
        self,
        client: OllamaClient | None = None,
        taxonomy: Taxonomy | None = None,
        model: str | None = None,
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        prompt_path: Path | None = None,
    ) -> None:
        if client is not None:
            self.client = client
        elif model:
            self.client = OllamaClient(model=model)
        else:
            # 多模型层：按任务解析（默认本地 qwen3:4b）
            from app.llm.model_router import get_model_router

            self.client = get_model_router().client_for("classification")

        self.taxonomy = taxonomy or load_taxonomy()
        self.tagger = TagGenerator(self.taxonomy)
        self.confidence_threshold = confidence_threshold

        template_path = prompt_path or PROMPT_PATH
        self.prompt_template = template_path.read_text(encoding="utf-8")

    @property
    def model(self) -> str:
        """当前实际模型名（缓存签名使用）。"""
        return str(getattr(self.client, "model", "") or "")

    @property
    def provider(self) -> str:
        return str(getattr(self.client, "provider", "ollama") or "ollama")

    @property
    def config_id(self) -> str | None:
        return getattr(self.client, "config_id", None)

    # ---------------------------- 提示词 ---------------------------- #

    def build_prompt(self, inputs: ClassificationInput) -> str:
        return (
            self.prompt_template.replace(_TAXONOMY_PLACEHOLDER, self.taxonomy.to_prompt_outline())
            .replace(_INFO_PLACEHOLDER, inputs.to_prompt_block())
        )

    # ---------------------------- 主流程 ---------------------------- #

    def classify(
        self,
        inputs: ClassificationInput,
        max_retries: int = 1,
        num_predict: int = DEFAULT_NUM_PREDICT,
    ) -> Classification:
        """调用模型并返回已对齐体系的结果。

        Raises:
            ClassificationError: JSON 非法且重试用尽。
            app.llm.client.OllamaError: 模型服务不可用。
        """
        prompt = self.build_prompt(inputs)
        last_error = ""
        last_raw = ""

        for attempt in range(max_retries + 1):
            current = prompt if attempt == 0 else self._repair_prompt(prompt, last_raw, last_error)
            response = self.client.generate_detail(
                current,
                format="json",
                think=False,
                num_predict=num_predict,
                temperature=0.0,
            )
            last_raw = response.text or ""

            try:
                raw = self._parse_raw(last_raw)
            except (json.JSONDecodeError, ValueError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue

            result = self._align(raw, inputs)
            if response.truncated:
                result.review_reasons.append("模型输出被截断，分类可能不完整")
                result.needs_review = True
            return result

        raise ClassificationError(
            f"分类失败（重试 {max_retries} 次）：{last_error}", raw_output=last_raw
        )

    # ---------------------------- 解析与对齐 ---------------------------- #

    @staticmethod
    def _parse_raw(raw_text: str) -> RawClassification:
        """清洗模型输出并校验为 :class:`RawClassification`。"""
        text = _THINK_RE.sub("", raw_text or "").strip()
        text = _FENCE_RE.sub("", text).strip()

        if not (text.startswith("{") and text.endswith("}")):
            start, end = text.find("{"), text.rfind("}")
            if start != -1 and end > start:
                text = text[start : end + 1]

        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError(f"顶层不是 JSON 对象：{type(payload).__name__}")
        if not any(
            key in payload
            for key in ("category_path", "keywords", "methods", "confidence")
        ):
            raise ValueError("缺少分类关键字段，疑似未按格式输出")
        return RawClassification.model_validate(payload)

    def _align(self, raw: RawClassification, inputs: ClassificationInput) -> Classification:
        """把模型输出对齐到体系，生成待确认标记与标签。"""
        result = Classification(
            paper_id=inputs.paper_id,
            title=inputs.title,
            raw_path=list(raw.category_path),
            confidence=raw.confidence,
            reasoning=raw.reasoning.strip(),
            model=self.client.model,
            prompt_version=PROMPT_VERSION,
            taxonomy_version=self.taxonomy.version,
        )

        # ---- 主分类 ----
        if not raw.category_path:
            result.needs_review = True
            result.review_reasons.append("模型认为体系中无合适分类")
        else:
            path, unresolved = self.taxonomy.resolve_path(raw.category_path)
            if path is None:
                result.needs_review = True
                result.review_reasons.append(
                    f"分类不在体系内：{' / '.join(raw.category_path)}"
                )
            else:
                result.path_ids = list(path.ids)
                result.path_names = [node.name for node in path.nodes]
                if unresolved:
                    result.needs_review = True
                    result.review_reasons.append(
                        f"部分分类层级不在体系内：{' / '.join(unresolved)}"
                    )

        # ---- 附加分类（多标签）----
        extra_ids: list[str] = []
        for candidate in raw.additional_categories:
            path, unresolved = self.taxonomy.resolve_path(candidate)
            if path is None:
                if candidate:
                    result.review_reasons.append(
                        f"附加分类不在体系内，已忽略：{' / '.join(candidate)}"
                    )
                continue
            if path.ids == tuple(result.path_ids):
                continue  # 与主分类重复
            result.additional_paths.append([node.name for node in path.nodes])
            extra_ids.extend(path.ids)
            if unresolved:
                result.review_reasons.append(
                    f"附加分类部分层级未识别：{' / '.join(unresolved)}"
                )

        # ---- 置信度 ----
        if result.confidence < self.confidence_threshold:
            result.needs_review = True
            result.review_reasons.append(
                f"置信度 {result.confidence:.2f} 低于阈值 {self.confidence_threshold:.2f}"
            )

        # ---- 标签 ----
        extra_keywords = [inputs.research_field] if inputs.research_field else []
        tag_set = self.tagger.build(
            keywords=raw.keywords,
            methods=raw.methods,
            applications=raw.applications,
            extra_keywords=extra_keywords,
        )

        # 去掉与分类路径重复的关键词：分类已经写明"自然语言处理"，
        # 再把它当关键词存一遍只是噪声（实测 4B 模型很容易这样重复）。
        category_keys: set[str] = set()
        for node_id in [*result.path_ids, *extra_ids]:
            node = self.taxonomy.get(node_id)
            if node is not None:
                category_keys.update(tag_key(label) for label in node.labels())

        method_keys = {tag.key for tag in tag_set.methods}
        tag_set.keywords = [
            tag
            for tag in tag_set.keywords
            if tag.key not in category_keys and tag.key not in method_keys
        ]

        result.keywords = tag_set.keywords
        result.methods = tag_set.methods
        result.applications = tag_set.applications

        if not result.methods and not result.keywords:
            result.needs_review = True
            result.review_reasons.append("未生成任何标签")

        return result

    @staticmethod
    def _repair_prompt(original: str, previous: str, error: str) -> str:
        return (
            "你上一次输出的 JSON 不合法，错误信息：\n"
            f"{error}\n\n"
            "上次输出片段：\n"
            f"{(previous or '')[:800]}\n\n"
            "请严格只输出一个合法 JSON 对象，字段包括 category_path / additional_categories / "
            "keywords / methods / applications / confidence / reasoning，"
            "category_path 中的名称必须与给定分类体系完全一致。\n\n"
            f"{original}"
        )


def build_classification_input(
    analysis: Any,
    abstract: str = "",
) -> ClassificationInput:
    """从阶段 3 的 :class:`~app.analysis.schemas.PaperAnalysis` 构造分类输入。

    组合策略：结构化字段优先；摘要用于补足模型没写全的部分。
    不用整篇正文——分类只需要"是什么方向、用了什么方法、做了什么实验"。
    """
    def text_of(name: str) -> str:
        field_obj = analysis.field(name) if hasattr(analysis, "field") else None
        return (getattr(field_obj, "summary", "") or "").strip() if field_obj else ""

    def items_of(name: str) -> list[str]:
        field_obj = analysis.field(name) if hasattr(analysis, "field") else None
        return list(getattr(field_obj, "items", []) or []) if field_obj else []

    methodology_parts = [text_of("methodology"), text_of("model_architecture")]
    experimental_parts = [text_of("experimental_results")]
    if items_of("evaluation_metrics"):
        experimental_parts.append(f"评价指标：{', '.join(items_of('evaluation_metrics')[:6])}")

    return ClassificationInput(
        paper_id=getattr(analysis, "paper_id", ""),
        title=getattr(analysis, "title", ""),
        abstract=abstract,
        research_problem=text_of("research_problem"),
        methodology="；".join(part for part in methodology_parts if part),
        experimental="；".join(part for part in experimental_parts if part),
        contributions="；".join(items_of("contributions")[:5]) or text_of("contributions"),
        research_field=text_of("research_field"),
        keywords=[tag.text for tag in getattr(analysis, "keywords", [])] if hasattr(analysis, "keywords") else [],
        datasets=items_of("dataset")[:8],
    )
