"""验证 paper-search-mcp 的召回结果能被 PaperFlow 现有判定链路消费。

这个脚本**不改动项目任何运行时代码**，只做三件事：

1. 用 MCP 的 Python API 直接调用 ``search_papers``（等价于 MCP 工具调用，
   但省掉 stdio 子进程，便于验证数据契约）；
2. 把返回的原始字段归一成项目 ``PaperMetadata.to_dict()`` 的形状；
3. 把归一后的 dict 喂给 ``evaluate_ccf`` / ``evaluate_sci``，确认判定可用。

用法::

    python tools/verify_mcp_pipeline.py --query "graph neural network" --limit 5

注意
----
- 该脚本使用 MCP venv 里的包，只需要读它的 site-packages，不需要激活 venv；
- 不写生产数据，不调用 LLM；
- 若 MCP 源返回 429/超时，脚本会报告该源失败并继续（与项目现有策略一致）。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

MCP_VENV = PROJECT_ROOT / ".workbuddy-ai" / "venvs" / "paper-search-mcp"
MCP_SITE = MCP_VENV / "Lib" / "site-packages"
if MCP_SITE.exists():
    sys.path.insert(0, str(MCP_SITE))


def normalize_from_mcp(raw: dict[str, Any]) -> dict[str, Any]:
    """把 MCP 返回的任意字段形状归一成项目 CCF/SCI 判定需要的 dict。

    项目判定只关心：``title`` / ``year`` / ``publication`` / ``venue_hint`` /
    ``issn`` / ``eissn``。MCP 不同源的字段名不统一，这里做保守映射，
    不猜测、不编造缺失字段。
    """
    def first(*keys: str) -> Any:
        for key in keys:
            value = raw.get(key)
            if value not in (None, "", [], {}):
                return value
        return None

    # 注意：MCP 的 `source` 是**数据源名**（arxiv/openalex），不是期刊名。
    # 绝不能把它映射成 publication——那会把「arXiv 预印本」误判成期刊 "arxiv"。
    publication = first("publication", "venue", "journal", "container_title")
    if isinstance(publication, dict):
        publication = publication.get("display_name") or publication.get("name")
    # MCP 0.1.4 的实际返回没有期刊字段，只保留 published_date 等；
    # 因此这里刻意不猜测 venue，缺失就交给项目的 LLM 抽取器从原文补。
    venue_hint = first("venue_hint", "comment", "journal_ref")

    return {
        "title": str(first("title", "name") or ""),
        "year": first("year", "publication_year", "published_year"),
        "publication": str(publication) if publication else None,
        "venue_hint": str(venue_hint) if venue_hint else None,
        "issn": first("issn", "print_issn"),
        "eissn": first("eissn", "online_issn"),
        "doi": first("doi", "external_ids"),
        "source": "paper-search-mcp",
    }


async def call_mcp_search(query: str, limit: int, sources: list[str]) -> list[dict[str, Any]]:
    """直接调用 MCP server 注册的 search_papers 工具函数。"""
    from paper_search_mcp import server

    result = await server.search_papers(
        query=query,
        sources=",".join(sources) if sources else "all",
        max_results_per_source=limit,
    )
    if isinstance(result, dict):
        rows = result.get("papers") or result.get("results") or []
    else:
        rows = result
    return [dict(row) for row in rows if isinstance(row, dict)]


def main() -> int:
    parser = argparse.ArgumentParser(description="验证 MCP 召回 -> 项目判定链路")
    parser.add_argument("--query", default="graph neural network")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--sources", default="", help="逗号分隔；留空用默认源")
    args = parser.parse_args()

    sources = [item.strip() for item in args.sources.split(",") if item.strip()]

    try:
        rows = asyncio.run(call_mcp_search(args.query, args.limit, sources))
    except Exception as exc:  # noqa: BLE001 - 诊断脚本要把异常说清楚
        print(f"MCP 检索失败：{type(exc).__name__}: {exc}")
        return 1

    print(f"MCP 召回 {len(rows)} 条")
    if not rows:
        print("没有结果，无法验证数据契约")
        return 1

    from app.discovery.ccf import evaluate_paper as evaluate_ccf
    from app.discovery.sci import evaluate_paper as evaluate_sci

    ok = 0
    for index, raw in enumerate(rows, 1):
        paper = normalize_from_mcp(raw)
        try:
            ccf = evaluate_ccf(paper)
            sci = evaluate_sci(paper)
        except Exception as exc:  # noqa: BLE001
            print(f"  [{index}] 判定异常：{type(exc).__name__}: {exc}")
            continue
        ok += 1
        jcr = sci.get("jcr") or {}
        cas = sci.get("cas") or {}
        print(
            f"  [{index}] {paper['title'][:48].ljust(50)} "
            f"venue={str(paper['publication'] or '—')[:34].ljust(36)} "
            f"CCF={ccf.get('status')} JCR={jcr.get('status')} CAS={cas.get('status')}"
        )

    missing_venue = sum(1 for row in rows if not normalize_from_mcp(row)["publication"])
    print("\n" + "=" * 64)
    print(f"数据契约验证：{ok}/{len(rows)} 条成功进入 CCF + SCI 判定")
    print(
        f"期刊字段覆盖：{len(rows) - missing_venue}/{len(rows)} 条有 venue"
    )
    if missing_venue:
        print(
            "注意：paper-search-mcp 0.1.4（含 GitHub 最新版）不返回 venue/journal/comment，"
            "source 字段只是数据源名。缺 venue 的候选由项目自己的 LLM 抽取器从原文补。"
        )
    print("=" * 64)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
