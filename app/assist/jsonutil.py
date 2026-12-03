"""模型 JSON 输出的容错解析。

三个模块（问答 / 深读 / 比较）都要做同一件事：剥掉思维链、从噪声里抠出 JSON、
失败时返回 None 而不是抛异常。集中一处，避免三份实现各自漂移。
"""

from __future__ import annotations

import json
from typing import Any

from app.analysis.paper_analyzer import extract_json_object, strip_model_noise


def parse_json_object(raw: str) -> dict[str, Any] | None:
    """把模型输出解析成 dict；失败返回 None。

    复用 ``app.analysis.paper_analyzer`` 的清洗逻辑（阶段 3 为 qwen3 的
    ```` 污染做过实测），不重写正则。
    """
    if not raw:
        return None
    try:
        data = json.loads(extract_json_object(strip_model_noise(raw)) or "")
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def parse_json_list(raw: str, key: str) -> list[Any]:
    """取出 ``{key: [...]}`` 里的列表；结构不对时返回空列表。"""
    payload = parse_json_object(raw)
    if not payload:
        return []
    value = payload.get(key)
    return value if isinstance(value, list) else []
