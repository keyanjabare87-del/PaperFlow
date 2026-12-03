"""评测用的基准数据（gold set）。

**这些数字是从论文原文核对过的**，不是模型输出，也不是我凭印象写的：

- 页码来自 ``data/parsed`` 的章节结构（"N = 6" 在第 2 页 "3.1 Encoder and Decoder
  Stacks"、"h = 8" 在第 4 页 "3.2.2 Multi-Head Attention"、Adam 在第 7 页
  "5.3 Optimizer"、28.4 BLEU 在第 1 页 Abstract）；
- 去重用例是按项目实际的四级策略设计的，每条都注明"应合并/不应合并"的理由，
  用于计算 precision / recall，而不是只统计"合并了多少组"。

维护约定：改这棵文件等于改评分标准，必须同时更新 ``docs/TEST_REPORT.md``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 评测目标论文：Attention Is All You Need（本地 paper_id）
ATTENTION_PAPER_ID = "P-d87d482d5ae7"
UNIALIGN_PAPER_ID = "P-5e449460ef93"


# --------------------------------------------------------------------------- #
# 去重
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DedupCase:
    """一条去重判定用例。"""

    name: str
    left: dict[str, Any]
    right: dict[str, Any]
    should_merge: bool
    reason: str


def _paper(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "paper_id": "",
        "title": "",
        "authors": ["A. Author"],
        "year": 2024,
        "source": "openalex",
        "sources": ["openalex"],
    }
    base.update(kwargs)
    return base


#: 去重基准：正例 6 条、负例 7 条。覆盖 DOI / arXiv ID / 标题 / 年份冲突四类判定。
DEDUP_CASES: tuple[DedupCase, ...] = (
    DedupCase(
        name="DOI 相同、标题大小写不同",
        left=_paper(title="Attention Is All You Need", doi="10.5555/3295222", year=2017),
        right=_paper(title="attention is all you need", doi="10.5555/3295222", year=2017),
        should_merge=True,
        reason="DOI 是强标识，标题写法差异不应阻断合并",
    ),
    DedupCase(
        name="DOI 相同、来源不同",
        left=_paper(title="Multimodal Alignment", doi="10.1/abc", source="openalex", sources=["openalex"]),
        right=_paper(title="Multimodal Alignment", doi="10.1/abc", source="crossref", sources=["crossref"]),
        should_merge=True,
        reason="跨源同一 DOI 必须合并，且保留两个来源",
    ),
    DedupCase(
        name="arXiv ID 带版本号差异",
        left=_paper(title="Scaling Laws for Neural Language Models", arxiv_id="2001.08361v1"),
        right=_paper(title="Scaling Laws for Neural Language Models", arxiv_id="2001.08361v3"),
        should_merge=True,
        reason="版本号是同一预印本的不同修订",
    ),
    DedupCase(
        name="标题仅标点/空格差异",
        left=_paper(title="BERT: Pre-training of Deep Bidirectional Transformers"),
        right=_paper(title="BERT - Pre-training of Deep Bidirectional Transformers"),
        should_merge=True,
        reason="标准化标题应视为同一篇",
    ),
    DedupCase(
        name="副标题扩展",
        left=_paper(title="Multimodal Sentiment Analysis"),
        right=_paper(title="Multimodal Sentiment Analysis: A Survey"),
        should_merge=True,
        reason="副标题扩展是同一篇论文在期刊/预印本的常见写法差异",
    ),
    DedupCase(
        name="标题相同、DOI 相同、年份差 1",
        left=_paper(title="Deep Residual Learning for Image Recognition", doi="10.1109/CVPR.2016.90", year=2016),
        right=_paper(title="Deep Residual Learning for Image Recognition", doi="10.1109/CVPR.2016.90", year=2015),
        should_merge=True,
        reason="预印本与正式发表年份常差一年，DOI 一致时以 DOI 为准",
    ),
    DedupCase(
        name="标题相同、DOI 不同",
        left=_paper(title="A Survey of Multimodal Learning", doi="10.1/aaa", year=2024),
        right=_paper(title="A Survey of Multimodal Learning", doi="10.1/bbb", year=2024),
        should_merge=False,
        reason="同名不同 DOI 是两篇不同论文，强标识冲突必须否决合并",
    ),
    # 这条最初被我写成 should_merge=False（"同名不同年应是两篇"），但阶段 1 的需求
    # 明确把"标准化标题匹配"列为第三条去重规则，实现也确实合并并记录年份冲突。
    # 评测应当检验"实现是否符合约定"，而不是把约定改成我喜欢的样子——
    # 因此改回 should_merge=True，并把风险写进 KNOWN_ISSUES。
    DedupCase(
        name="标题相同、年份差 5 年（按需求第 3 条仍合并）",
        left=_paper(title="Survey of Multimodal Alignment", year=2019),
        right=_paper(title="Survey of Multimodal Alignment", year=2025),
        should_merge=True,
        reason="需求第 3 条：标准化标题相同即判重；年份冲突记入 field_conflicts",
    ),
    DedupCase(
        name="标题相同、年份差 5 年、DOI 不同",
        left=_paper(title="Survey of Multimodal Alignment", doi="10.1/x2019", year=2019),
        right=_paper(title="Survey of Multimodal Alignment", doi="10.1/x2025", year=2025),
        should_merge=False,
        reason="强标识冲突必须否决任何标题级合并（这是同名不同年的兜底保护）",
    ),
    DedupCase(
        name="相似但不同的论文",
        left=_paper(title="Attention Is All You Need", year=2017),
        right=_paper(title="Attention Is Not All You Need", year=2021),
        should_merge=False,
        reason="一字之差语义相反，不能被相似度合并",
    ),
    DedupCase(
        name="同一大类不同任务",
        left=_paper(title="Multimodal Alignment for Retrieval"),
        right=_paper(title="Multimodal Fusion for Retrieval"),
        should_merge=False,
        reason="对齐与融合是不同技术路线",
    ),
    DedupCase(
        name="标题完全不同",
        left=_paper(title="Graph Neural Networks for Molecules"),
        right=_paper(title="Diffusion Models for Image Synthesis"),
        should_merge=False,
        reason="无关论文",
    ),
    DedupCase(
        name="短标题不应被包含关系合并",
        left=_paper(title="Deep Learning"),
        right=_paper(title="Deep Learning for Natural Language Processing"),
        should_merge=False,
        reason="短标题是领域名，包含关系不代表同一篇（长度门槛的作用）",
    ),
    DedupCase(
        name="同名不同 arXiv ID",
        left=_paper(title="Efficient Transformers", arxiv_id="2101.00001"),
        right=_paper(title="Efficient Transformers", arxiv_id="2202.00002"),
        should_merge=False,
        reason="arXiv ID 冲突同样必须否决",
    ),
)


# --------------------------------------------------------------------------- #
# 解析 / 结构化抽取
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ParseGold:
    """一篇论文解析与抽取的期望值。"""

    paper_id: str
    page_count: int
    title_keywords: tuple[str, ...]
    first_author: str
    min_sections: int
    min_references: int
    #: 字段名 → 期望出现的子串（任一命中即算对）
    fields: dict[str, tuple[str, ...]] = field(default_factory=dict)


PARSE_GOLD: tuple[ParseGold, ...] = (
    ParseGold(
        paper_id=ATTENTION_PAPER_ID,
        page_count=11,
        title_keywords=("attention", "all you need"),
        first_author="Vaswani",
        min_sections=20,
        min_references=25,
        fields={
            "research_problem": ("序列", "sequence", "循环", "recurren"),
            "methodology": ("注意力", "attention", "Transformer", "transformer"),
            "dataset": ("WMT",),
            "evaluation_metrics": ("BLEU",),
            "contributions": ("Transformer", "注意力", "attention"),
        },
    ),
    ParseGold(
        paper_id=UNIALIGN_PAPER_ID,
        page_count=12,
        title_keywords=("unialign", "multimodal alignment"),
        first_author="Zhou",
        min_sections=8,
        min_references=20,
        fields={
            "methodology": ("软模态", "soft modality", "binding", "对齐"),
            "dataset": ("ImageNet", "多模态"),
        },
    ),
)


# --------------------------------------------------------------------------- #
# 分类
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ClassificationGold:
    paper_id: str
    expected_l1: str
    #: 二级方向的可接受取值（模型口径可能不同，给集合而非唯一值）
    acceptable_l2: tuple[str, ...] = ()
    note: str = ""


CLASSIFICATION_GOLD: tuple[ClassificationGold, ...] = (
    ClassificationGold(
        paper_id=ATTENTION_PAPER_ID,
        expected_l1="Natural Language Processing",
        acceptable_l2=("Language Modeling", "Machine Translation"),
        note="Transformer 是 NLP 的序列建模工作，归 NLP 或 ML/DL 都可接受",
    ),
    ClassificationGold(
        paper_id=UNIALIGN_PAPER_ID,
        expected_l1="Machine Learning",
        acceptable_l2=("Multimodal Learning", "Deep Learning"),
        note="体系里没有 Multimodal Learning 节点，落到 ML 是预期行为（进人工确认）",
    ),
)


# --------------------------------------------------------------------------- #
# RAG 问答
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RagCase:
    """一条问答基准。``expected_pages`` 已按原文核对。"""

    question: str
    expected_pages: tuple[int, ...]
    #: 答案（或引文）里应出现的子串，用于判断"答到了点上"
    expected_keywords: tuple[str, ...]
    answerable: bool
    note: str = ""


RAG_CASES: tuple[RagCase, ...] = (
    RagCase(
        question="编码器由多少层相同的层堆叠而成？",
        expected_pages=(2, 3),
        expected_keywords=("6", "six", "六"),
        answerable=True,
        note="原文：'a stack of N = 6 identical layers'（3.1 节，第 2 页）",
    ),
    RagCase(
        question="模型在 WMT 2014 英德翻译任务上取得多少 BLEU？",
        expected_pages=(1, 8),
        expected_keywords=("28.4",),
        answerable=True,
        note="原文：'Our model achieves 28.4 BLEU on the WMT 2014 English-to-German'",
    ),
    RagCase(
        question="训练使用的是什么优化器？",
        expected_pages=(7,),
        expected_keywords=("Adam", "adam"),
        answerable=True,
        note="原文：5.3 Optimizer 节（第 7 页）",
    ),
    RagCase(
        question="多头注意力使用了多少个注意力头？",
        expected_pages=(4, 5),
        expected_keywords=("8", "八"),
        answerable=True,
        note="原文：'we employ h = 8 parallel attention layers'（3.2.2 节，第 4 页）",
    ),
    RagCase(
        question="这篇论文在 ImageNet 上的 top-1 准确率是多少？",
        expected_pages=(),
        expected_keywords=(),
        answerable=False,
        note="论文不涉及 ImageNet，必须拒答",
    ),
    RagCase(
        question="作者是如何处理视频输入的？",
        expected_pages=(),
        expected_keywords=(),
        answerable=False,
        note="论文未涉及视频模态，必须拒答",
    ),
)


# --------------------------------------------------------------------------- #
# 搜索
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SearchCase:
    topic: str
    year_from: int | None = None
    limit: int = 8
    sources: tuple[str, ...] = ("arxiv", "crossref", "openalex")


SEARCH_CASE = SearchCase(
    topic="multimodal alignment",
    year_from=2023,
    limit=8,
    sources=("arxiv", "crossref", "openalex"),
)

#: 元数据完整率的必填字段（缺失即扣分）
REQUIRED_FIELDS: tuple[str, ...] = (
    "title",
    "authors",
    "abstract",
    "year",
    "sources",
    "publication",
    "paper_url",
    "identifiers",  # pdf_url / arxiv_id / doi 任一
)


def classify_field(name: str, paper: dict[str, Any]) -> bool:
    """判断某个字段是否"有值"（identifiers 为组合字段）。"""
    if name == "identifiers":
        return bool(paper.get("pdf_url") or paper.get("arxiv_id") or paper.get("doi"))
    value = paper.get(name)
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return value not in (None, "")
