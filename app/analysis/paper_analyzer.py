"""论文分析器：在既有 ``PaperAnalyzer`` 基础上增加「结构化抽取」。

保留 vs 新增
------------
- **保留** ``analyze(title, abstract) -> str``：原方法、原提示词（``prompts/paper_analysis.txt``）、
  原返回类型都不变，既有调用方（demo 图 ``graph/nodes.py``）不受影响。
- **新增** ``analyze_structured(parsed) -> PaperAnalysis``：以解析后的全文为输入，
  用 Qwen 抽取 10 个结构化字段，输出经 Pydantic 校验。

为什么新增而不是改造原方法
--------------------------
原方法只吃「标题 + 摘要」，返回自由文本，且没有 JSON 约束。
结构化抽取需要全文、JSON 约束解码、Schema 校验与失败重试——
换输入、换输出、换错误处理，属于新职责；硬塞进原方法会破坏其既有契约。

稳定性设计
----------
1. ``format="json"`` 让 Ollama 做约束解码；``think=False`` 关闭 Qwen3 思维链
   （思维链文本会破坏 JSON 解析）。
2. 即便这样，仍会偶发 ````` ```json ```` 包裹、前后缀说明、``...`` 残留，
   因此再做三层清洗：去思维链 → 去代码围栏 → 截取首个 ``{`` 到末个 ``}``。
3. JSON 非法或 Schema 校验失败 → **带错误信息重试**（默认 1 次），
   而不是把半成品当结果返回。
4. 输出被截断（``done_reason=length``）会记入 ``warnings``，提示可能不完整。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import ValidationError

from app.llm.client import OllamaClient, OllamaError

from .pdf_parser import build_llm_context
from .schemas import PaperAnalysis, ParsedPaper

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STRUCTURED_PROMPT_PATH = PROJECT_ROOT / "prompts" / "paper_structured_analysis.txt"
LEGACY_PROMPT_PATH = PROJECT_ROOT / "prompts" / "paper_analysis.txt"

#: 提示词版本。字段或规则调整时必须递增，便于区分不同版本产出的分析结果。
PROMPT_VERSION = "structured-v1"

#: JSON 上下文占位符（用 replace 而非 format，避免 JSON 骨架中的花括号被当作占位符）
CONTEXT_PLACEHOLDER = "<<PAPER_CONTEXT>>"

#: 输出 token 上限：10 个字段的 JSON 约 1200~1800 token，留余量
DEFAULT_NUM_PREDICT = 2560

_THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.IGNORECASE | re.DOTALL)
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


class StructuredAnalysisError(RuntimeError):
    """结构化抽取失败（已耗尽重试）。"""

    def __init__(self, message: str, raw_output: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.raw_output = raw_output


#: 分析上下文字符预算上限。超过它会让整条提示词超出 8192 token 上下文，
#: 被 Ollama 静默截断（实测 64k 字符时 prompt_eval=8194，低于 32k 时的 8743）。
#: 取 20000 是给提示词模板留余量——OllamaClient 的输入守卫约在 26.4k 字符触发。
MAX_CONTEXT_CHARS = 20000


def default_context_chars() -> int:
    """分析上下文字符预算（Phase 4 O-11：可通过环境变量做 A/B）。

    A/B 实测（阶段 4，语料 = Attention + UNIALIGN gold）：

    - 24000 字符（≈6792 tok）：prefill 8.5s；证据精确率 0.778 / 可定位 0.944 / 未定位 1
    - 16000 字符（≈4300 tok）：prefill ≈5.3s；**证据精确率 0.889 / 可定位 1.000 / 未定位 0**；
      Attention 分析 93s → 58.6s（-37%）

    上下文按"摘要→引言→方法→实验→结论"优先级分配预算，16k 砍掉的是低优先级
    章节（Related Work/附录）——它们在实测里是注意力噪声，砍掉后引文质量反而更高。
    样本仅 2 篇，故保留 ``PAPERFLOW_ANALYSIS_CONTEXT_CHARS`` 覆盖入口（可改回 24000）。
    """
    import os

    raw = os.environ.get("PAPERFLOW_ANALYSIS_CONTEXT_CHARS", "").strip()
    if raw.isdigit() and int(raw) >= 4000:
        # 上限保护：此前只校验下限（>=4000），设成 64000 时整条提示词超出 8192 token
        # 上下文，被 Ollama **静默截断**——模型输出偏离 schema，而调用方只看到
        # "模型答错了"（实测 64k 字符时 prompt_eval=8194，低于 32k 时的 8743）。
        # 留出提示词模板的余量，取 20000（OllamaClient 的输入守卫约在 26.4k 字符触发）。
        return min(int(raw), MAX_CONTEXT_CHARS)
    return 16000


def strip_model_noise(raw: str) -> str:
    """去掉思维链与 Markdown 代码围栏，得到干净的候选 JSON 文本。"""
    text = raw or ""
    text = _THINK_RE.sub("", text)
    text = text.strip()
    text = _FENCE_RE.sub("", text).strip()
    return text


def extract_json_object(text: str) -> str:
    """从可能夹带说明文字的输出中截取最外层 JSON 对象。

    先尝试整体解析；失败则取第一个 ``{`` 到最后一个 ``}``。
    """
    candidate = text.strip()
    if candidate.startswith("{") and candidate.endswith("}"):
        return candidate

    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end > start:
        return candidate[start : end + 1]
    return candidate


class PaperAnalyzer:
    def __init__(
        self,
        client: OllamaClient | None = None,
        model: str | None = None,
        prompt_path: Path | None = None,
    ) -> None:
        if client is not None:
            self.client = client
        elif model:
            # 显式指定模型名时仍走本地 Ollama（保持旧行为）
            self.client = OllamaClient(model=model)
        else:
            # 多模型层：按任务解析（默认本地 qwen3:4b；用户绑定云端才走云端）
            from app.llm.model_router import get_model_router

            self.client = get_model_router().client_for("analysis")

        # 原方法使用的提示词（保持既有行为）
        self.prompt_template = LEGACY_PROMPT_PATH.read_text(encoding="utf-8")

        # 结构化抽取使用的提示词
        self.structured_prompt_path = prompt_path or STRUCTURED_PROMPT_PATH
        self.structured_prompt = self.structured_prompt_path.read_text(encoding="utf-8")

    @property
    def model(self) -> str:
        """当前实际模型名（缓存签名与结果元数据使用）。"""
        return str(getattr(self.client, "model", "") or "")

    @property
    def provider(self) -> str:
        return str(getattr(self.client, "provider", "ollama") or "ollama")

    @property
    def config_id(self) -> str | None:
        return getattr(self.client, "config_id", None)

    # ---------------------------- 原有能力（保持不变） ---------------------------- #

    def analyze(self, title: str, abstract: str) -> str:
        """基于标题 + 摘要的自由文本分析（沿用原提示词与调用方式）。"""
        prompt = self.prompt_template.format(title=title, abstract=abstract)
        return self.client.generate(prompt)

    # ---------------------------- 新增：结构化抽取 ---------------------------- #

    def build_prompt(self, parsed: ParsedPaper, context_chars: int = 24000) -> str:
        """构造结构化抽取提示词（含页码标记的正文上下文）。"""
        context = build_llm_context(parsed, max_chars=context_chars)
        return self.structured_prompt.replace(CONTEXT_PLACEHOLDER, context)

    def analyze_structured(
        self,
        parsed: ParsedPaper,
        max_retries: int = 1,
        context_chars: int | None = None,
        num_predict: int = DEFAULT_NUM_PREDICT,
    ) -> PaperAnalysis:
        """抽取 10 个结构化字段。

        Args:
            parsed: 解析结果（含章节与页码）。
            max_retries: JSON/Schema 失败后的额外重试次数。
            context_chars: 送入模型的上下文字符上限；None 时取
                ``PAPERFLOW_ANALYSIS_CONTEXT_CHARS``（默认 24000）。
            num_predict: 输出 token 上限。

        Raises:
            StructuredAnalysisError: 重试耗尽仍无法得到合法结果。
            OllamaError: 模型服务不可用/超时。
        """
        prompt = self.build_prompt(parsed, context_chars=context_chars or default_context_chars())
        last_error = ""
        last_raw = ""

        for attempt in range(max_retries + 1):
            current_prompt = prompt if attempt == 0 else self._repair_prompt(prompt, last_raw, last_error)

            response = self.client.generate_detail(
                current_prompt,
                format="json",
                think=False,
                num_predict=num_predict,
                temperature=0.0,
            )
            last_raw = response.text or ""

            try:
                payload = self._load_payload(last_raw)
                analysis = PaperAnalysis.from_llm_payload(
                    payload,
                    paper_id=parsed.paper_id,
                    title=parsed.title,
                    model=self.client.model,
                    prompt_version=PROMPT_VERSION,
                )
            except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue

            if response.truncated:
                analysis.warnings.append(
                    "模型输出达到 token 上限，结果可能不完整（可提高 num_predict 后重试）"
                )
            if attempt > 0:
                analysis.warnings.append(f"第 {attempt + 1} 次尝试才得到合法 JSON")
            return analysis

        raise StructuredAnalysisError(
            f"结构化抽取失败（重试 {max_retries} 次）：{last_error}", raw_output=last_raw
        )

    # ---------------------------- 内部实现 ---------------------------- #

    def _load_payload(self, raw: str) -> dict:
        """清洗并解析模型输出为 dict，同时做最小结构检查。"""
        cleaned = strip_model_noise(raw)
        json_text = extract_json_object(cleaned)
        payload = json.loads(json_text)

        if not isinstance(payload, dict):
            raise ValueError(f"顶层 JSON 不是对象，而是 {type(payload).__name__}")

        # 全部字段都缺失，说明模型基本没按格式输出
        if not any(key in payload for key in ("research_problem", "methodology", "contributions")):
            raise ValueError("输出中缺少关键字段，疑似未按要求输出结构化 JSON")
        return payload

    @staticmethod
    def _repair_prompt(original: str, previous_output: str, error: str) -> str:
        """重试提示：给出失败原因与上次输出片段，要求只输出合法 JSON。"""
        snippet = (previous_output or "")[:1200]
        return (
            "你上一次的输出未能通过校验，错误信息如下：\n"
            f"{error}\n\n"
            "上一次输出的片段：\n"
            f"{snippet}\n\n"
            "请严格只输出一个合法 JSON 对象，包含全部 10 个字段，"
            "不要输出任何解释、不要使用 Markdown 代码块。\n\n"
            "原始任务与论文片段如下：\n"
            f"{original}"
        )
