"""真实引用图：参考文献（references）与被引（citations）。

数据来源
--------
OpenAlex work 对象自带 ``referenced_works``（该文引用了谁）与
``cited_by_api_url``（谁引用了该文）。这是**真实引用边**，不是模型推断。

能力边界（必须如实返回，不虚构）
--------------------------------
- 只有能解析到 OpenAlex work ID 的论文才查得到引用边；
  本地论文若没有 DOI / OpenAlex ID，返回 ``available=False`` 并说明原因；
- 被引列表按 OpenAlex 分页，默认最多取 ``limit`` 条，不假装全量；
- 每条边记录 ``source``（openalex）、``fetched_at``、``direction``（out/in），
  前端可区分"该文引用"与"引用该文"；
- 网络失败返回明确错误，不返回空列表冒充"没有引用"。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

API_URL = "https://api.openalex.org/works"
USER_AGENT = "PaperFlow/1.0 (mailto:paperflow@example.com)"
# OpenAlex work ID 形如 W2963403868；允许短 ID 便于测试与旧数据
_OPENALEX_ID_RE = re.compile(r"\b(W\d{1,})\b")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _extract_work_id(value: str) -> str | None:
    """从 URL / 'W123' / DOI 里提取 OpenAlex work ID。"""
    text = str(value or "").strip()
    match = _OPENALEX_ID_RE.search(text)
    return match.group(1) if match else None


def _short_work(work: dict[str, Any]) -> dict[str, Any]:
    """裁剪成引用边需要的字段，不返回整份 work。"""
    work_id = _extract_work_id(str(work.get("id") or "")) or ""
    source = (work.get("primary_location") or {}).get("source") or {}
    return {
        "openalex_id": work_id,
        "title": str(work.get("title") or work.get("display_name") or "")[:300],
        "year": work.get("publication_year"),
        "doi": work.get("doi"),
        "venue": source.get("display_name"),
        "cited_by_count": work.get("cited_by_count"),
        "url": work.get("id"),
    }


def _fetch(client: Any, work_id: str, select: str) -> dict[str, Any]:
    response = client.get(
        f"{API_URL}/{work_id}",
        params={"select": select},
        headers={"User-Agent": USER_AGENT},
    )
    response.raise_for_status()
    return response.json()


def _fetch_batch(client: Any, ids: list[str], select: str) -> list[dict[str, Any]]:
    """按 filter=openalex_id:W1|W2 批量取元数据（每次最多 50）。"""
    rows: list[dict[str, Any]] = []
    for start in range(0, len(ids), 50):
        chunk = ids[start: start + 50]
        response = client.get(
            API_URL,
            params={
                "filter": f"openalex_id:{'|'.join(chunk)}",
                "select": select,
                "per-page": 50,
            },
            headers={"User-Agent": USER_AGENT},
        )
        response.raise_for_status()
        rows.extend(response.json().get("results") or [])
    return rows


def build_citation_graph(
    identifier: str,
    *,
    direction: str = "both",
    limit: int = 20,
    client: Any = None,
) -> dict[str, Any]:
    """查询指定论文的引用图。

    Args:
        identifier: OpenAlex work ID / URL / DOI / arXiv 编号（DOI 会先解析成 work）。
        direction: ``out``（该文引用的）、``in``（引用该文的）、``both``。
        limit: 每个方向最多返回多少条。

    Returns:
        ``{"available": bool, "reason": str, "node": {...}, "references": [...],
        "citations": [...], "fetched_at": str, "source": "openalex"}``
    """
    if direction not in ("out", "in", "both"):
        raise ValueError("direction 只能是 out / in / both")

    import requests

    client = client or requests.Session()
    fetched_at = _now()

    work_id = _extract_work_id(identifier)
    try:
        if work_id is None:
            # 非 OpenAlex ID：用 DOI / arXiv 反查
            filter_key = "doi" if str(identifier).startswith("10.") else "title.search"
            response = client.get(
                API_URL,
                params={"filter": f"{filter_key}:{identifier}", "per-page": 1, "select": "id,title"},
                headers={"User-Agent": USER_AGENT},
            )
            response.raise_for_status()
            results = response.json().get("results") or []
            if not results:
                return {
                    "available": False,
                    "reason": "在 OpenAlex 中未找到该论文，无法建立引用边（不虚构）",
                    "node": None, "references": [], "citations": [],
                    "fetched_at": fetched_at, "source": "openalex",
                }
            work_id = _extract_work_id(str(results[0].get("id") or ""))

        root = _fetch(client, work_id, "id,doi,title,publication_year,referenced_works,cited_by_count,primary_location")
    except Exception as exc:  # noqa: BLE001 - 网络失败必须明确返回
        return {
            "available": False,
            "reason": f"引用数据获取失败：{type(exc).__name__}: {str(exc)[:160]}",
            "node": None, "references": [], "citations": [],
            "fetched_at": fetched_at, "source": "openalex",
        }

    references: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    errors: list[str] = []

    if direction in ("out", "both"):
        ref_ids = [_extract_work_id(url) for url in (root.get("referenced_works") or [])]
        ref_ids = [item for item in ref_ids if item][:limit]
        if ref_ids:
            try:
                for work in _fetch_batch(client, ref_ids, "id,doi,title,publication_year,cited_by_count,primary_location"):
                    edge = _short_work(work)
                    edge.update({"direction": "out", "source": "openalex", "fetched_at": fetched_at})
                    references.append(edge)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"参考文献获取失败：{type(exc).__name__}")

    if direction in ("in", "both"):
        try:
            response = client.get(
                API_URL,
                params={
                    "filter": f"cites:{work_id}",
                    "per-page": min(limit, 50),
                    "select": "id,doi,title,publication_year,cited_by_count,primary_location",
                    "sort": "cited_by_count:desc",
                },
                headers={"User-Agent": USER_AGENT},
            )
            response.raise_for_status()
            for work in (response.json().get("results") or [])[:limit]:
                edge = _short_work(work)
                edge.update({"direction": "in", "source": "openalex", "fetched_at": fetched_at})
                citations.append(edge)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"被引列表获取失败：{type(exc).__name__}")

    node = _short_work(root)
    return {
        "available": True,
        "reason": "" if not errors else "；".join(errors),
        "node": node,
        "references": references,
        "citations": citations,
        "reference_total": len(root.get("referenced_works") or []),
        "citation_total": root.get("cited_by_count"),
        "fetched_at": fetched_at,
        "source": "openalex",
    }


__all__ = ["build_citation_graph"]
