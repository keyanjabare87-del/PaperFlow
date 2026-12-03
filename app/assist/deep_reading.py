"""单篇论文深度阅读。

分工原则（决定了输出为什么可信）：

- **事实来自阶段 3 的结构化分析**，那里已经做过逐条证据核验；本模块不重新
  问模型"这篇论文讲了什么"，避免同一件事让模型答两遍、两次都可能错。
- **章节解读与公式解释才调用模型**，且调用后必须过引用校验；
  解说部分一律标为推断。
- 没有证据支撑的字段（阶段 3 未给 evidence）**降级为推断**，不冒充事实。

关于扫描版 PDF / 缺解析结果：不报错，而是给出"缺少章节结构，只能用分析结果"，
并把原因写进 ``warnings``。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Any, Iterable, Sequence

from .citation import citations_from_analysis_field, field_label, validate_claims
from .jsonutil import parse_json_object
from .retrieval import EvidenceRetriever, evidence_from_text
from .schemas import (
    LABEL_FACT,
    LABEL_INFERENCE,
    Citation,
    ReadingResult,
    SectionReading,
    Statement,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROMPT_PATH = PROJECT_ROOT / "prompts" / "assist_section.txt"

#: 结构化字段 → (中文名, 阅读单元类型, 是否单列条目)
#: 后三个字段的 items 是并列清单（数据集/指标/贡献/局限），单列有意义；
#: 前三个字段的 items 往往是 summary 的同义复述，同时展示只会让读者读两遍。
FIELD_SPECS: tuple[tuple[str, str, str, bool], ...] = (
    ("research_problem", "研究问题", "problem", False),
    ("research_motivation", "研究动机", "problem", False),
    ("methodology", "研究方法", "method", False),
    ("model_architecture", "模型 / 算法结构", "algorithm", True),
    ("dataset", "数据集", "experiment", True),
    ("evaluation_metrics", "评价指标", "metric", True),
    ("experimental_results", "实验结果", "experiment", True),
    ("contributions", "主要贡献", "innovation", True),
    ("limitations", "研究局限", "limitation", True),
)

#: 章节挑选的优先级关键词（命中越多越靠前）
_SECTION_PRIORITY: tuple[str, ...] = (
    "introduction",
    "method",
    "approach",
    "model",
    "architecture",
    "experiment",
    "evaluation",
    "result",
    "discussion",
    "conclusion",
)

#: 明显不该解读的章节
_SKIP_HEADINGS: tuple[str, ...] = (
    "reference",
    "bibliography",
    "appendix",
    "acknowledg",
    "supplementary",
    "author",
)

#: 单个章节送进模型的字数上限（4B 模型 16k 上下文，留足输出空间）
SECTION_CHARS = 6000

#: 每篇论文最多解几节
DEFAULT_MAX_SECTIONS = 4

#: 公式最多解释几个
MAX_FORMULAS = 4

#: 公式行的数学符号提示
_MATH_HINT = re.compile(
    r"[∑∏√∇∂λθαβμσ∈≈≤≥±×·∫]"
    r"|softmax|argmax|argmin|\\frac|\\sum|sin|cos|exp|log|tanh|sigmoid"
)

#: 英文单词（用于排除"带等号的正文句子"）
_WORD = re.compile(r"[A-Za-z]{3,}")

#: 公式续行开头（换行把一条式子拆开后，后半段常这样开头）
_CONTINUATION = re.compile(r"^(?:where|and|then|with|for|so|thus|hence)\b", re.IGNORECASE)

#: 右值是纯数字：说明这是参数赋值，不是公式
_PLAIN_NUMBER = re.compile(r"^[\d.,]+\s*[.。,，]?$")

#: 常见功能词：带等号的正文句子几乎一定包含其中之一，真公式很少包含
_PROSE_WORDS = re.compile(
    r"\b(?:the|of|and|with|that|this|are|is|we|in|to|for|as|by|from|which|these|their|has|have)\b",
    re.IGNORECASE,
)

#: 行内空白
_WS = re.compile(r"\s+")

NUM_PREDICT = 1200


def _render_prompt(template: Template, **kwargs: Any) -> str:
    return template.safe_substitute(**kwargs)


class DeepReader:
    """单篇论文阅读器。"""

    def __init__(
        self,
        retriever: EvidenceRetriever | None = None,
        *,
        analysis_store: Any = None,
        registry: Any = None,
        client: Any = None,
        db_path: str | None = None,
        chroma_dir: str | None = None,
        parsed_dir: str | Path | None = None,
    ) -> None:
        self.retriever = retriever or EvidenceRetriever(db_path=db_path, chroma_dir=chroma_dir)
        self.registry = registry if registry is not None else self.retriever.registry

        if analysis_store is None:
            from app.analysis.store import AnalysisStore

            analysis_store = AnalysisStore(
                db_path=getattr(self.registry, "db_path", None), parsed_dir=parsed_dir
            )
            analysis_store.initialize()
        self.analysis_store = analysis_store

        self._client = client
        self._template = Template(PROMPT_PATH.read_text(encoding="utf-8"))

    @property
    def client(self) -> Any:
        if self._client is None:
            from app.llm.model_router import get_model_router

            self._client = get_model_router().client_for("deep_reading")
        return self._client

    # ---------------------------- 主流程 ---------------------------- #

    def read(
        self,
        paper_id: str,
        *,
        max_sections: int = DEFAULT_MAX_SECTIONS,
        use_llm: bool = True,
    ) -> ReadingResult:
        """阅读一篇论文。

        Args:
            paper_id: 本地库论文 ID（``P-...``）。
            max_sections: 最多解读几个章节（每节一次模型调用，4B 模型约 30~60s/节）。
            use_llm: False 表示只输出分析事实与公式定位，不调用模型（秒级返回）。
        """
        started = time.monotonic()
        paper = self.registry.get_paper(paper_id)
        if not paper:
            return ReadingResult(
                paper_id=paper_id,
                title="",
                warnings=[f"未找到论文：{paper_id}"],
                elapsed_seconds=time.monotonic() - started,
            )

        title = str(paper.get("title") or "")
        result = ReadingResult(paper_id=paper_id, title=title)

        analysis = self._load_analysis(paper_id, result)
        parsed = self._load_parsed(paper_id, result)

        # ---- 1. 结构化分析 → 事实 ---- #
        if analysis is not None:
            result.sections.extend(self._analysis_sections(analysis, paper_id, title))
        else:
            result.warnings.append(
                "缺少结构化分析结果（可先用 --reparse 生成）；本次只能做章节解读"
            )

        sections = list(getattr(parsed, "sections", []) or []) if parsed is not None else []

        # ---- 2. 公式定位（本地，不必调模型） ---- #
        if sections:
            formulas = extract_formulas(sections)
            if formulas:
                result.sections.append(self._formula_section(formulas, paper_id, title))
                if use_llm:
                    self._explain_formulas(result, formulas, title, use_llm=True)

        # ---- 3. 章节解读（模型） ---- #
        if use_llm and sections:
            selected = select_sections(sections, max_sections)
            if not selected:
                result.warnings.append("未识别出可解读的章节（可能缺少章节标题）")
            for section in selected:
                result.sections.append(self._read_section(section, paper_id, title))
        elif not sections:
            result.warnings.append("缺少解析结果（可先用 --reparse --parse-only 生成），无法做章节解读")

        self._assign_fact_ids(result)
        result.stats = _stats(result)
        result.elapsed_seconds = time.monotonic() - started
        return result

    # ---------------------------- 数据加载 ---------------------------- #

    def _load_analysis(self, paper_id: str, result: ReadingResult) -> Any:
        try:
            return self.analysis_store.load_analysis(paper_id)
        except Exception as exc:
            result.warnings.append(f"读取结构化分析失败：{type(exc).__name__}: {exc}")
            return None

    def _load_parsed(self, paper_id: str, result: ReadingResult) -> Any:
        try:
            parsed = self.analysis_store.load_parsed(paper_id)
        except Exception as exc:
            result.warnings.append(f"读取解析结果失败：{type(exc).__name__}: {exc}")
            return None
        if parsed is None:
            result.warnings.append("未找到解析产物")
        elif getattr(parsed, "needs_ocr", False):
            result.warnings.append("该 PDF 无文本层（扫描版），章节解读不可用")
        return parsed

    # ---------------------------- 分析事实 ---------------------------- #

    def _analysis_sections(self, analysis: Any, paper_id: str, title: str) -> list[SectionReading]:
        sections: list[SectionReading] = []
        for name, label, kind, with_items in FIELD_SPECS:
            field = getattr(analysis, name, None)
            if field is None:
                continue
            summary = str(getattr(field, "summary", "") or "").strip()
            items = [str(item).strip() for item in (getattr(field, "items", None) or []) if str(item).strip()]
            if not summary and not items:
                continue

            citations = citations_from_analysis_field(field, paper_id=paper_id, title=title)
            # 判定规则集中在 citation.field_label，避免三个模块各写一遍
            label_for_field, fallback_note = field_label(field)
            is_fact = label_for_field == LABEL_FACT

            statements: list[Statement] = []

            if summary:
                statements.append(
                    Statement(
                        label=LABEL_FACT if is_fact else LABEL_INFERENCE,
                        text=summary,
                        citations=list(citations) if is_fact else [],
                        note=fallback_note,
                    )
                )

            joined = "、".join(items[:8])
            if with_items and joined and not _duplicates(summary, joined):
                statements.append(
                    Statement(
                        label=LABEL_FACT if is_fact else LABEL_INFERENCE,
                        text=f"{label}：{joined}",
                        citations=list(citations) if is_fact else [],
                        note=fallback_note,
                    )
                )

            pages = list(getattr(field, "pages", []) or [])
            sections.append(
                SectionReading(
                    heading=label,
                    kind=kind,
                    statements=statements,
                    pages=[int(page) for page in pages if isinstance(page, int)],
                )
            )
        return sections

    # ---------------------------- 公式 ---------------------------- #

    def _formula_section(self, formulas: Sequence[tuple[str, int]], paper_id: str, title: str) -> SectionReading:
        statements: list[Statement] = []
        pages: list[int] = []
        for formula, page in formulas:
            if page not in pages:
                pages.append(page)
            statements.append(
                Statement(
                    label=LABEL_FACT,
                    text=f"第 {page or '?'} 页出现疑似公式片段：{formula}",
                    citations=[
                        Citation(
                            evidence_id="",
                            paper_id=paper_id,
                            title=title,
                            page=page,
                            quote=formula,
                            verified=True,
                            exact=True,
                            note="PDF 抽取可能把一个公式拆成多行，此处为其中一段",
                        )
                    ],
                )
            )
        return SectionReading(heading="核心公式（原文定位）", kind="formula", statements=statements, pages=pages)

    def _explain_formulas(
        self,
        result: ReadingResult,
        formulas: Sequence[tuple[str, int]],
        title: str,
        *,
        use_llm: bool,
    ) -> None:
        """让模型解释公式符号。解释可能是错的，因此只作推断，并挂到公式事实上。"""
        if not use_llm or not formulas:
            return

        listing = "\n".join(f"{index + 1}. {formula}" for index, (formula, _) in enumerate(formulas))
        prompt = f"""你在帮读者拆解论文《{title}》中的公式。

下面这些公式是从论文 PDF 中直接抽取的原文：

{listing}

请逐条说明：每个符号大致代表什么、整个式子在做一件什么事。

输出 JSON：
{{
  "explanations": [
    {{"index": <公式序号>, "text": "<用一句中文说明这个式子在算什么>", "symbols": [{{"symbol": "<符号>", "meaning": "<它在式子里大概代表什么>"}}]}}
  ]
}}

**尖括号 < > 里是占位说明，请替换成实际内容，不要照抄这句话。**

规则：
1. **只解释上面列出的符号与结构**。看不出含义的符号，写"含义不明确"，
   不要猜一个具体名词。
2. 这些是推断，不是论文原话，因此不要输出任何引用或引文。
3. PDF 抽取的公式常丢上下标、错位甚至粘连，
   如果某个式子明显不完整，直接说明"抽取不完整，无法判断"。
4. 只输出 JSON。
"""
        try:
            raw = self._call(prompt)
        except Exception as exc:
            result.warnings.append(f"公式解释失败：{type(exc).__name__}: {exc}")
            return

        payload = parse_json_object(raw)
        if payload is None:
            result.warnings.append("公式解释返回的不是合法 JSON，已跳过")
            return
        if not isinstance(payload.get("explanations"), list):
            result.warnings.append("公式解释返回结构不符合预期（缺少 explanations），已跳过")
            return

        statements: list[Statement] = []
        for item in payload.get("explanations") or []:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text or _is_placeholder(text):
                result.warnings.append("公式解释疑似照抄了占位说明，已丢弃该条")
                continue
            try:
                index = int(item.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            refs = []
            symbols = item.get("symbols") or []
            detail = "；".join(
                f"{str(entry.get('symbol') or '').strip()} ≈ {str(entry.get('meaning') or '').strip()}"
                for entry in symbols
                if isinstance(entry, dict)
                and str(entry.get("symbol") or "").strip()
                and str(entry.get("meaning") or "").strip()
            )
            if detail:
                text = f"{text}（{detail}）"
            statements.append(
                Statement(
                    label=LABEL_INFERENCE,
                    text=text,
                    refs=refs,
                    note=f"对应第 {index} 个公式" if index else "公式解释",
                )
            )

        if statements:
            result.sections.append(
                SectionReading(heading="公式含义（模型解读）", kind="formula", statements=statements)
            )

    # ---------------------------- 章节解读 ---------------------------- #

    def _read_section(self, section: Any, paper_id: str, title: str) -> SectionReading:
        heading = str(getattr(section, "heading", "") or "未命名章节").strip()
        page = getattr(section, "page_start", None)
        text = str(getattr(section, "text", "") or "")[:SECTION_CHARS]
        pages = [
            int(value)
            for value in (
                getattr(section, "page_start", None),
                getattr(section, "page_end", None),
            )
            if isinstance(value, int)
        ]

        reading = SectionReading(heading=heading, kind="chapter", pages=sorted(set(pages)))
        if len(text.strip()) < 200:
            reading.error = "正文过短，跳过"
            return reading

        evidence = evidence_from_text(paper_id, title, page, text, evidence_id="E1")
        prompt = _render_prompt(
            self._template,
            title=title,
            heading=heading,
            page=page if page else "未知",
            section_text=text,
            context="",
        )

        try:
            raw = self._call(prompt)
        except Exception as exc:
            reading.error = f"{type(exc).__name__}: {exc}"
            return reading

        payload = parse_json_object(raw)
        if payload is None:
            reading.error = "模型输出不是合法 JSON"
            return reading

        claims = payload.get("claims") or []
        if not claims:
            reading.error = str(payload.get("insufficient_reason") or "本节无实质内容")
            return reading

        statements, _rejected = validate_claims(claims, [evidence])
        reading.statements = statements
        if not statements:
            reading.error = "全部陈述未通过引用校验"
        return reading

    # ---------------------------- 工具 ---------------------------- #

    def _call(self, prompt: str) -> str:
        return self.client.generate(
            prompt,
            format="json",
            think=False,
            num_predict=NUM_PREDICT,
            temperature=0.0,
        )

    @staticmethod
    def _assign_fact_ids(result: ReadingResult) -> None:
        counter = 0
        for section in result.sections:
            for statement in section.statements:
                if statement.is_fact:
                    counter += 1
                    statement.fact_id = f"F{counter}"
        # 公式解释里写的"第 n 个公式"改成事实编号，便于引用
        formula_facts = [
            statement
            for section in result.sections
            if section.kind == "formula"
            for statement in section.statements
            if statement.is_fact
        ]
        for section in result.sections:
            for statement in section.statements:
                if statement.label != LABEL_INFERENCE:
                    continue
                note = statement.note or ""
                matched = re.match(r"对应第 (\d+) 个公式", note)
                if matched:
                    index = int(matched.group(1)) - 1
                    if 0 <= index < len(formula_facts):
                        # refs 已经指明依据，note 再写一遍"解释 F14"是重复信息
                        statement.refs = [formula_facts[index].fact_id]
                        statement.note = ""


# --------------------------------------------------------------------------- #
# 章节与公式抽取
# --------------------------------------------------------------------------- #


#: 提示词里的占位说明（模型偶尔会原样抄回来）
_PLACEHOLDER = re.compile(r"<[^>]*>|公式序号|用一句中文说明|它在式子里大概代表什么|中文，一句话")


def _is_placeholder(text: str) -> bool:
    """判断是否是"照抄提示词占位符"的伪解释。

    实测：qwen3:4b 会把 JSON 示例里的说明文字当成正文抄回来，产出
    ``这个式子在算什么（中文，一句话）``。这类内容必须拦掉——它看起来像解释，
    实际什么都没说。
    """
    return bool(_PLACEHOLDER.search(text or ""))


def _duplicates(summary: str, joined: str) -> bool:
    """summary 与 items 是否在说同一件事（避免读者读两遍）。"""
    left = re.sub(r"[^\w\u4e00-\u9fff]", "", (summary or "").lower())
    right = re.sub(r"[^\w\u4e00-\u9fff]", "", (joined or "").lower())
    if not left or not right:
        return False
    if left == right:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    return len(shorter) >= 8 and shorter in longer


def select_sections(sections: Sequence[Any], limit: int) -> list[Any]:
    """挑出最值得解读的章节（保持原文顺序）。"""
    scored: list[tuple[int, int, Any]] = []
    for index, section in enumerate(sections):
        heading = str(getattr(section, "heading", "") or "").strip().lower()
        text = str(getattr(section, "text", "") or "")
        if any(marker in heading for marker in _SKIP_HEADINGS):
            continue
        if len(text.strip()) < 400:
            continue
        score = sum(1 for keyword in _SECTION_PRIORITY if keyword in heading)
        scored.append((score, index, section))

    # 优先级高的在前；同分按原文顺序，保证"引言总在结论之前"
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = [item[2] for item in scored[: max(1, limit)]]
    order = {id(section): index for index, section in enumerate(sections)}
    chosen.sort(key=lambda section: order.get(id(section), 0))
    return chosen


def extract_formulas(sections: Sequence[Any], limit: int = MAX_FORMULAS) -> list[tuple[str, int]]:
    """从正文行里挑出疑似公式行。

    保守策略：宁可漏，不要误把带等号的正文句子当公式——公式解释是要给读者看的，
    拿错句子去解释比不解释更糟。
    """
    found: list[tuple[str, int]] = []
    seen: set[str] = set()

    for section in sections:
        page = getattr(section, "page_start", None)
        for line in str(getattr(section, "text", "") or "").splitlines():
            candidate = _WS.sub(" ", line).strip()
            if not _looks_like_formula(candidate):
                continue
            key = candidate.lower()
            if key in seen:
                continue
            seen.add(key)
            found.append((candidate, int(page) if isinstance(page, int) else 0))
            if len(found) >= limit:
                return found
    return found


def _looks_like_formula(line: str) -> bool:
    """判断一行是否像公式。

    实测教训：只要求"含 =、词不多"会把 ``layers, produce outputs of dimension
    dmodel = 512.`` 这类正文句子当成公式。这些内容会以"事实"身份进入报告
    （附页码与引文），比不抽取更糟。因此加了功能词与否决条件：
    真公式的左值很短、几乎不含 the/of/and 这类词。
    """
    if not (6 <= len(line) <= 160):
        return False
    if "=" not in line:
        return False

    left, _, right = line.partition("=")
    if not left.strip() or not right.strip():
        return False
    if len(left.strip()) > 45:
        return False
    # 公式被分页/换行拆开后，续行常以 where / and / then 开头
    if _CONTINUATION.match(line):
        return False
    # 形如 "dff = 2048." 只是参数取值，不是可解释的式子
    if _PLAIN_NUMBER.match(right.strip()):
        return False
    if _PROSE_WORDS.search(line):
        return False
    if left.count(" ") > 6:
        return False

    words = len(_WORD.findall(line))
    if words > 8:
        return False
    return bool(_MATH_HINT.search(line)) or words <= 3


def _stats(result: ReadingResult) -> dict[str, Any]:
    statements = result.all_statements()
    return {
        "sections": len(result.sections),
        "statements": len(statements),
        "facts": sum(1 for item in statements if item.is_fact),
        "inferences": sum(1 for item in statements if item.label == LABEL_INFERENCE),
        "citations": sum(len(item.citations) for item in statements),
        "sections_failed": sum(1 for section in result.sections if section.error),
    }
