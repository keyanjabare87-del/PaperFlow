"""基于证据的问答（复用现有 RAG 规则与校验器）。

流程与 ``app/rag/qa_chain.py`` 一致，但有四处必要改动：

1. **证据带 paper_id**：检索结果能精确指向论文，而不只是一个文件名；
2. **支持限定单篇**：``paper_ids`` 过滤（深度阅读场景）；
3. **逐条打标签**：事实必须过校验，推断/建议不得携带 quote；
4. **用项目统一客户端**：``app.llm.OllamaClient`` 带重复循环防护，而
   ``qa_chain`` 里的 ``ChatOllama`` 没有（阶段 6 实测 qwen3:4b 会陷入重复生成并被
   Ollama 以 HTTP 500 中止）。

提示词直接复用 ``app.rag.qa_prompt.RAG_SYSTEM_PROMPT``，不另写一份——两套规则
必然漂移，而"哪一套在生效"很难被发现。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from app.rag.qa_prompt import RAG_SYSTEM_PROMPT
from app.rag.retriever import build_evidence_context

from .citation import validate_claims
from .jsonutil import parse_json_object
from .retrieval import EvidenceRetriever, merge_evidence
from .schemas import LABEL_FACT, Evidence, Statement

#: 追加在 RAG 系统提示词之后的标签规则
LABEL_RULES = """
【本节的额外规则：事实与推断必须分开】
1. 每条结论都要有 "label" 字段，取值只能是 "fact" 或 "inference"。
2. label="fact" 表示这句话能在给出的 Evidence 里找到对应原文，
   必须同时给出 evidence_ids 与 quotes，且 quote 是证据中的连续原文。
3. label="inference" 表示这是你基于事实做出的解读、归纳或比较。
   **不要给 inference 配 quotes**——带了引用就等于在冒充原文。
4. 无法从证据得出的事实，一律不要输出。宁可少答，不可编造。
5. 如果证据只能支持部分回答，就只回答那部分，并在 insufficient_reason 里
   说明缺什么。
6. "未来工作/计划"（plan to / future work / 计划扩展）不是已完成的事实。
   引用这类内容必须标为 inference；如果问题问的是"怎么做的"，而论文只给了计划，
   应当作证据不足，不要写成 fact。
7. fact 里出现的数值（层数、头数、BLEU、准确率等）必须能在 quote 原文中找到，
   不要换算、不要四舍五入、不要补全。
"""

#: 证据不足时的固定说法（需求要求"明确回答"）
INSUFFICIENT = "论文中未找到依据"

#: 输出 token 上限
NUM_PREDICT = 1400


@dataclass
class Answer:
    """一次问答的结果。"""

    question: str
    answerable: bool
    statements: list[Statement] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""
    error: str = ""
    #: 错误类别：``""``（无错误）/ ``"model"``（模型调用失败）/ ``"parse"``（输出不是合法 JSON）。
    #: API 层靠它区分"服务不可用"与"输出格式异常"——两者此前都被报成
    #: "无法连接 Ollama"，把格式问题误导成服务故障。
    error_kind: str = ""
    #: 模型层归一化错误码（``LLMError.code``），供 API 层映射为语义化错误
    error_code: str = ""
    paper_ids: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0

    @property
    def facts(self) -> list[Statement]:
        return [item for item in self.statements if item.is_fact]

    @property
    def inferences(self) -> list[Statement]:
        return [item for item in self.statements if not item.is_fact]

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "answerable": self.answerable,
            "statements": [item.to_dict() for item in self.statements],
            "evidence": [item.to_dict() for item in self.evidence],
            "rejected": list(self.rejected),
            "reason": self.reason,
            "error": self.error,
            "paper_ids": list(self.paper_ids),
            "validation": {
                "facts": len(self.facts),
                "inferences": len(self.inferences),
                "rejected": len(self.rejected),
                "exact_citations": sum(1 for item in self.statements for c in item.citations if c.exact),
                "normalized_citations": sum(
                    1 for item in self.statements for c in item.citations if not c.exact
                ),
            },
            "elapsed_seconds": round(self.elapsed_seconds, 2),
        }


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def _plain(text: str) -> str:
    import re

    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", (text or "").lower())


def _drop_question_echoes(
    statements: Sequence[Statement], question: str
) -> tuple[list[Statement], list[dict[str, Any]]]:
    """去掉只是复述问题的推断。

    实测：问「ImageNet 准确率是多少」，模型会回一条 ``inference`` 把问题抄一遍。
    这条内容会被渲染进"未被采信的推断"，让一次本该干净拒答看起来像答了半截。
    """
    kept: list[Statement] = []
    dropped: list[dict[str, Any]] = []
    target = _plain(question)
    for statement in statements:
        text = _plain(statement.text)
        # 事实也要检查：实测模型会把问句原样回填，并附一段"相关的"引文，
        # 于是它通过了引用校验——引文确实存在，但根本不是这个问题的答案。
        if statement.label == LABEL_FACT:
            if target and text == target:
                dropped.append(
                    {
                        "label": "事实",
                        "text": statement.text[:120],
                        "reason": "复述了问题本身，引文与该问句不构成支持关系",
                    }
                )
                continue
            kept.append(statement)
            continue
        if target and (
            text == target
            or (len(text) <= len(target) + 6 and (text in target or target in text))
        ):
            dropped.append(
                {
                    "label": "推断",
                    "text": statement.text[:120],
                    "reason": "复述了问题本身，未提供任何信息",
                }
            )
            continue
        kept.append(statement)
    return kept, dropped


class QAService:
    """证据约束问答。"""

    def __init__(
        self,
        retriever: EvidenceRetriever | None = None,
        client: Any = None,
        *,
        db_path: str | None = None,
        chroma_dir: str | None = None,
    ) -> None:
        self.retriever = retriever or EvidenceRetriever(db_path=db_path, chroma_dir=chroma_dir)
        self._client = client
        # 中文→英文检索短语的进程内缓存（O-04）：键为原问题，值为翻译结果
        self._translation_cache: dict[str, str] = {}

    @property
    def client(self) -> Any:
        if self._client is None:
            from app.llm.model_router import get_model_router

            self._client = get_model_router().client_for("qa")
        return self._client

    # ---------------------------- 主流程 ---------------------------- #

    def ask(
        self,
        question: str,
        *,
        paper_ids: Sequence[str] | None = None,
        k: int = 6,
        min_score: float = 0.0,
    ) -> Answer:
        """回答问题；证据不足时明确返回"论文中未找到依据"。"""
        started = time.monotonic()
        scope = [str(item) for item in paper_ids] if paper_ids else []
        from app.llm.usage import current_caller

        caller_token = current_caller.set("qa")
        try:
            return self._ask_inner(
                question, scope, started=started, k=k, min_score=min_score
            )
        finally:
            current_caller.reset(caller_token)

    def _ask_inner(
        self,
        question: str,
        scope: list[str],
        *,
        started: float,
        k: int,
        min_score: float,
    ) -> Answer:

        if not (question or "").strip():
            return Answer(
                question="",
                answerable=False,
                reason="问题为空",
                paper_ids=scope,
                elapsed_seconds=time.monotonic() - started,
            )

        evidence = self._collect_evidence(
            question, k=k, paper_ids=scope, min_score=min_score
        )
        if not evidence:
            reason = INSUFFICIENT
            if self.retriever.last_error:
                reason = f"{INSUFFICIENT}（检索失败：{self.retriever.last_error}）"
            elif scope:
                reason = f"{INSUFFICIENT}（在指定论文中未检索到相关原文）"
            return Answer(
                question=question,
                answerable=False,
                reason=reason,
                paper_ids=scope,
                elapsed_seconds=time.monotonic() - started,
            )

        prompt = self._build_prompt(question, evidence)
        try:
            raw = self.client.generate(
                prompt,
                format="json",
                think=False,
                num_predict=NUM_PREDICT,
                temperature=0.0,
            )
        except Exception as exc:
            return Answer(
                question=question,
                answerable=False,
                evidence=evidence,
                error=f"{type(exc).__name__}: {exc}",
                error_kind="model",
                error_code=str(getattr(exc, "code", "") or ""),
                reason=f"{INSUFFICIENT}（模型调用失败，未生成任何结论）",
                paper_ids=scope,
                elapsed_seconds=time.monotonic() - started,
            )

        payload = parse_json_object(raw)
        if payload is None:
            return Answer(
                question=question,
                answerable=False,
                evidence=evidence,
                error="模型输出不是合法 JSON",
                error_kind="parse",
                reason=f"{INSUFFICIENT}（模型输出格式异常，已拒绝输出未校验结论）",
                paper_ids=scope,
                elapsed_seconds=time.monotonic() - started,
            )

        statements, rejected = validate_claims(payload.get("claims") or [], evidence)
        # 把"复述问题"的推断剔掉：它不含任何信息，却会让"未找到依据"的报告
        # 看起来像答了一半（实测：问 ImageNet 准确率，模型回了一句问题本身）
        statements, echoes = _drop_question_echoes(statements, question)
        rejected.extend(echoes)
        facts = [item for item in statements if item.is_fact]
        answerable = bool(facts)

        reason = ""
        if not answerable:
            model_reason = str(payload.get("insufficient_reason") or "").strip()
            if statements:
                reason = (
                    f"{INSUFFICIENT}（模型仅给出 {len(statements)} 条推断，"
                    "没有一条事实能对应原文；推断已单独标注，不作为结论）"
                )
            else:
                detail = model_reason.rstrip("。. ")
                reason = (
                    f"{INSUFFICIENT}（{detail}）" if detail
                    else f"{INSUFFICIENT}（证据不足以支持任何事实性结论）"
                )
            if rejected:
                reason += f"；另有 {len(rejected)} 条被排除"

        return Answer(
            question=question,
            answerable=answerable,
            statements=statements,
            evidence=evidence,
            rejected=rejected,
            reason=reason,
            paper_ids=scope,
            elapsed_seconds=time.monotonic() - started,
        )

    # ---------------------------- 检索 ---------------------------- #

    def _collect_evidence(
        self,
        question: str,
        *,
        k: int,
        paper_ids: Sequence[str] | None,
        min_score: float,
    ) -> list[Evidence]:
        """检索证据；中文问题额外用一次英文检索并合并。

        为什么需要：语料是英文论文，嵌入模型对中文问句的匹配很弱。实测
        「训练使用的是什么优化器？」检索不到第 7 页的 Adam 段落，
        而同一问题翻译成 "optimizer used for training" 就能命中。
        代价是一次很短的模型调用（约 3~5s），只在问句含中文时发生。
        """
        primary = self.retriever.collect(question, k=k, paper_ids=paper_ids, min_score=min_score)
        if not _has_cjk(question):
            return primary

        translated = self._translate_query(question)
        if not translated:
            return primary

        secondary = self.retriever.collect(
            translated, k=k, paper_ids=paper_ids, min_score=min_score
        )
        if not secondary:
            return primary
        return merge_evidence([primary, secondary], k=k)

    def _translate_query(self, question: str) -> str:
        """把中文问句压成英文检索短语（不做问答，只做检索键）。

        Phase 4（O-04）：带 LRU 缓存。实测翻译调用 0.5–3s 且结果高度确定
        （temperature=0），同一问题重复提问（前端重试/多轮场景很常见）
        不应再付一次模型往返。
        """
        cached = self._translation_cache.get(question)
        if cached is not None:
            return cached
        prompt = (
            "把中文问题转换成检索英文学术论文用的英文关键词短语。\n"
            "输出 JSON：{\"query\": \"<英文关键词短语，不超过 20 个词>\"}\n"
            "query 里只能有英文单词，不要写解释，不要保留中文。\n\n"
            f"问题：{question}"
        )
        try:
            # 必须用 format=json：纯文本模式下 qwen3 会把思维链一起输出
            # （实测："首先，用户要求将中文问题转换…"），拿不到可用的检索键。
            raw = self.client.generate(
                prompt, format="json", think=False, num_predict=120, temperature=0.0
            )
        except Exception:
            return ""
        payload = parse_json_object(raw) or {}
        text = " ".join(str(payload.get("query") or "").split())
        if not text or _has_cjk(text) or len(text) > 160:
            return ""
        if len(self._translation_cache) >= 256:
            self._translation_cache.clear()  # 简单防膨胀；命中率场景下几乎不触发
        self._translation_cache[question] = text
        return text

    # ---------------------------- 提示词 ---------------------------- #

    def _build_prompt(self, question: str, evidence: Sequence[Evidence]) -> str:
        context = build_evidence_context([item.as_rag_item() for item in evidence])
        scope = ""
        if evidence:
            titles = sorted({item.title for item in evidence if item.title})
            if len(titles) == 1:
                scope = f"\n注意：本次证据全部来自同一篇论文《{titles[0]}》。\n"
        return (
            f"{RAG_SYSTEM_PROMPT}\n{LABEL_RULES}\n{scope}"
            f"\n用户问题：\n{question}\n\n"
            f"检索到的证据：\n{context}\n"
            "\n请严格根据这些证据回答，并为每条结论标注 label。"
        )
