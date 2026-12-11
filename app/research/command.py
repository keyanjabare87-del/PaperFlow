"""自然语言指令解析：跳过/重试/改参数/取消/继续/解释。

确定性规则实现，不调用模型。解析结果只给出**预览**；真正执行仍走 service 的
对应方法并写 decisions 审计。识别不了时返回 ask_user，不猜用户意图。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class CommandResult:
    action: str
    step_id: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    preview: str = ""
    needs_confirm: bool = False
    confidence: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "step_id": self.step_id,
            "params": self.params,
            "reason": self.reason,
            "preview": self.preview,
            "needs_confirm": self.needs_confirm,
            "confidence": round(self.confidence, 2),
        }


_PARAM_NAMES: dict[str, str] = {
    "查询词": "query", "检索式": "query", "关键词": "query", "query": "query",
    "问题": "question", "question": "question",
    "年份": "year_from", "起始年份": "year_from", "year_from": "year_from",
    "数量": "limit", "条数": "limit", "limit": "limit",
    "论文": "paper_id", "paper_id": "paper_id",
}


def _resolve_step(text: str, steps: list[dict[str, Any]]) -> tuple[str, str]:
    """从文本解析步骤；返回 (step_id, 说明)。"""
    for step in steps:
        if step["step_id"] in text:
            return step["step_id"], step["objective"]
    match = re.search(r"第\s*(\d+)\s*步", text)
    if match:
        ordinal = int(match.group(1))
        # 用户说的是第 N 步（1-based），存储里的 ordinal 从 0 开始
        for step in steps:
            if int(step.get("ordinal", 0)) + 1 == ordinal:
                return step["step_id"], step["objective"]
        return "", f"会话中没有第 {ordinal} 步"
    return "", "未指明步骤"


def interpret_command(text: str, session: dict[str, Any]) -> CommandResult:
    """解析用户自然语言指令；不执行任何动作。"""
    raw = (text or "").strip()
    steps = session.get("steps") or []
    if not raw:
        return CommandResult("ask_user", preview="请输入指令，例如：跳过第 2 步 / 重试第 1 步 / 取消")

    if re.search(r"取消|停止执行|别执行了", raw):
        return CommandResult(
            "cancel", needs_confirm=True, confidence=0.9,
            preview="将取消当前会话的后续执行；已完成的步骤不会回滚",
        )
    if re.search(r"继续|恢复|从检查点", raw):
        return CommandResult(
            "resume", confidence=0.85,
            preview="将从最近的安全检查点继续执行尚未完成的步骤",
        )
    if re.search(r"批准|同意执行|确认计划", raw):
        return CommandResult("approve", confidence=0.9, preview="将批准当前计划（尚未执行的步骤）")
    if re.search(r"解释|为什么这么做|依据是什么", raw):
        return CommandResult("explain", confidence=0.85, preview="将展示每一步的目标、理由与用户决策记录")

    match = re.search(r"跳过(.+)$", raw)
    if match:
        step_id, objective = _resolve_step(match.group(1), steps)
        if not step_id:
            return CommandResult("ask_user", reason=objective, preview="请明确要跳过的步骤，例如：跳过第 2 步")
        return CommandResult(
            "skip", step_id=step_id, reason=objective[:200], confidence=0.9,
            needs_confirm=True, preview=f"将跳过步骤「{objective[:80]}」",
        )

    match = re.search(r"重试(.+)$", raw)
    if match:
        step_id, objective = _resolve_step(match.group(1), steps)
        if not step_id:
            return CommandResult("ask_user", reason=objective, preview="请明确要重试的步骤，例如：重试第 1 步")
        return CommandResult(
            "retry", step_id=step_id, reason=objective[:200], confidence=0.9,
            preview=f"将重新执行步骤「{objective[:80]}」；副作用步骤仍需单独确认",
        )

    match = re.search(r"(?:把|将)?第?\s*(\d+)\s*步.{0,12}?([^\s，,。]+?)\s*(?:改成|改为|设为|=)\s*(.+)$", raw)
    if match:
        ordinal = int(match.group(1))
        raw_key = match.group(2).strip("的")
        value = match.group(3).strip().strip("。")
        step_id, objective = _resolve_step(f"第 {ordinal} 步", steps)
        if not step_id:
            return CommandResult("ask_user", reason=objective, preview="请明确要修改的步骤")
        key = _PARAM_NAMES.get(raw_key)
        if not key:
            return CommandResult(
                "ask_user", reason=f"不支持修改参数「{raw_key}」",
                preview="可修改：查询词 / 问题 / 年份 / 数量 / 论文",
            )
        parsed: Any = value
        if key in ("year_from", "limit"):
            if not value.isdigit():
                return CommandResult("ask_user", reason=f"{raw_key} 必须是整数", preview=f"例如：把第 {ordinal} 步的数量改成 10")
            parsed = int(value)
        return CommandResult(
            "modify_params", step_id=step_id,
            params={"step_id": step_id, "params": {key: parsed}},
            reason=objective[:200], confidence=0.85,
            preview=f"将步骤「{objective[:60]}」的 {raw_key} 改为「{value[:80]}」",
        )

    return CommandResult(
        "ask_user", confidence=0.0,
        preview="支持：跳过第 N 步 / 重试第 N 步 / 把第 N 步的查询词改成 X / 暂停 / 继续 / 取消 / 解释",
    )


__all__ = ["CommandResult", "interpret_command"]
