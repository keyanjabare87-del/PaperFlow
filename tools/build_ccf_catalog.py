"""从 CCF 官方《推荐国际学术会议和期刊目录》PDF 生成结构化目录数据。

支持目录版本
------------
- CCF-2019（第五版），适用 2019–2021 年发表的论文
- CCF-2022（第六版），适用 2022–2025 年发表的论文
- CCF-2026（第七版），现行目录

为什么必须用官方 PDF
--------------------
CCF 等级是"目录条目 + 目录版本"的匹配结果，不是对单篇论文的主观评级。
手写常量会漂移、无法追溯。这里直接解析官方发布件，并记录版本、源 URL、
源文件 SHA256、每条目的简称/全称/类型/领域/等级/出版社/官网。

归属模型
--------
按 **坐标时间线** 归属，而不是"按页"：

- 事件：章节标题（期刊/会议）、领域括注、等级标题（一、A 类）
- 每个表格按其上边缘 y 归入当时生效的 章节/领域/等级

三版 PDF 版式不同（2026 版把领域括注单独成块，且可能与章节标题不同页），
坐标时间线对三版都成立。

用法::

    python tools/build_ccf_catalog.py --pdf backups/ccf/ccf-7th.pdf   --out resources/ccf/ccf_catalog_2026.json
    python tools/build_ccf_catalog.py --pdf backups/ccf/ccf-2022.pdf  --out resources/ccf/ccf_catalog_2022.json
    python tools/build_ccf_catalog.py --pdf backups/ccf/ccf-2019.pdf  --out resources/ccf/ccf_catalog_2019.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import fitz  # PyMuPDF

ROOT = Path(__file__).resolve().parents[1]

#: 各版本的官方发布页（记录在生成物里，便于复核）
SOURCE_PAGES = {
    "2019": "https://www.ccf.org.cn/c/2019-04-25/663625.shtml",
    "2022": "https://www.ccf.org.cn/Academic_Evaluation/By_category/2023-03-08/787209.shtml",
    "2026": "https://www.ccf.org.cn/Academic_Evaluation/By_category/",
}

#: 版本 → 适用发表年份区间（含起含止；None 表示至今）
APPLICABLE = {
    "2019": (2019, 2021),
    "2022": (2022, 2025),
    "2026": (2026, None),
}

SECTION_RE = re.compile(r"推荐国际学术(期刊|刊物|会议)")
CLASS_RE = re.compile(r"^[一二三]\s*、\s*([ABC])\s*类")
CATEGORY_RE = re.compile(r"[（(]([^）)]{2,40})[）)]")
TITLE_YEAR_RE = re.compile(r"目录\s*[（(](\d{4})\s*年")
SKIP_HEADER_CELLS = {
    "序号",
    "刊物简称",
    "会议简称",
    "期刊简称",
    "刊物全称",
    "会议全称",
    "期刊全称",
    "出版社",
    "网址",
}
#: 明显不是"领域"的括注
NOT_CATEGORY = re.compile(r"\d{4}\s*年|第\s*\d+\s*版|正式版|公示|说明|注[:：]")

#: CCF 官方目录里的领域名（白名单）。
#: 目录中还会出现"（原 IEEE Virtual Reality）"这类改名注记，若不设白名单，
#: 它们会被误当成新领域（实测曾出现"原CASA""原Springer"等假类别）。
KNOWN_CATEGORIES = {
    "人工智能",
    "计算机体系结构/并行与分布计算/存储系统",
    "计算机网络",
    "网络与信息安全",
    "软件工程/系统软件/程序设计语言",
    "数据库/数据挖掘/内容检索",
    "计算机科学理论",
    "计算机图形学与多媒体",
    "人机交互与普适计算",
    "交叉/综合/新兴",
    "VLSI",
}

#: 条目里的改名注记，例如「IEEE VIS（原 IEEE Virtual Reality）」
ORIGINAL_ALIAS_RE = re.compile(r"[（(]\s*原\s*([^）)]{2,60})\s*[）)]")


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


#: PDF 换行会把 "Eurographics" 断成 "Eurographi cs"（连字符换行）
_HYPHEN_BREAK_RE = re.compile(r"^([A-Za-z0-9&]+)\s([a-z])$")


def _fix_hyphenation(text: str) -> str:
    value = _clean(text)
    match = _HYPHEN_BREAK_RE.match(value)
    return match.group(1) + match.group(2) if match else value


def _looks_like_category(text: str) -> bool:
    value = _clean(text)
    if not value or NOT_CATEGORY.search(value) or value.isdigit():
        return False
    return True


def parse_pdf(pdf_path: Path) -> tuple[list[dict], dict, str]:
    doc = fitz.open(pdf_path)
    entries: list[dict] = []
    stats = {
        "pages": doc.page_count,
        "tables": 0,
        "skipped_rows": 0,
        "duplicate_entries": 0,
        "entries_without_abbr": 0,
        "tables_without_context": 0,
        "rejected_categories": 0,
    }
    seen: set[tuple[str, str, str]] = set()

    # 跨页继承的上下文
    kind = ""
    category = ""
    rank = ""

    for page in doc:
        events: list[tuple[float, str, object]] = []

        for block in page.get_text("blocks"):
            y0 = block[1]
            stripped = _clean(block[4])
            if not stripped:
                continue
            class_match = CLASS_RE.match(stripped)
            if class_match:
                events.append((y0, "class", class_match.group(1)))
                continue
            section_match = SECTION_RE.search(stripped)
            if section_match:
                kind = "journal" if section_match.group(1) in ("期刊", "刊物") else "conference"
                events.append((y0, "kind", kind))
                continue
            cat_match = CATEGORY_RE.search(stripped)
            if cat_match:
                candidate = _clean(cat_match.group(1)).replace("／", "/")
                if candidate in KNOWN_CATEGORIES:
                    category = candidate
                    events.append((y0, "category", category))
                elif _looks_like_category(candidate):
                    stats["rejected_categories"] += 1
                continue

        for table in page.find_tables().tables:
            stats["tables"] += 1
            events.append((table.bbox[1], "table", table))

        events.sort(key=lambda item: item[0])

        for _y, event_type, payload in events:
            if event_type == "class":
                rank = str(payload)
                continue
            if event_type == "kind":
                kind = str(payload)
                continue
            if event_type == "category":
                category = str(payload)
                continue

            table = payload
            if not kind or not category:
                stats["tables_without_context"] += 1
            pending: dict | None = None
            for row in table.extract():
                cells = [_clean(cell) for cell in row]
                if not cells or not any(cells):
                    continue
                if cells[0] in SKIP_HEADER_CELLS:
                    continue
                number = cells[0]
                abbr = cells[1] if len(cells) > 1 else ""
                name = cells[2] if len(cells) > 2 else ""
                publisher = cells[3] if len(cells) > 3 else ""
                url = cells[4] if len(cells) > 4 else ""

                # 换行续行：序号与简称列为空，但全称/出版社/网址还在
                if not number and not abbr and name and pending is not None:
                    pending["full_name"] = f"{pending['full_name']} {name}".strip()
                    if not pending["publisher"] and publisher:
                        pending["publisher"] = publisher
                    if not pending["source_url"] and url:
                        pending["source_url"] = url
                    continue

                if not name or rank not in {"A", "B", "C"} or not kind:
                    stats["skipped_rows"] += 1
                    continue
                if not abbr:
                    # 有些期刊没有独立缩写，PDF 里简称列是空的（名称本身即全称）。
                    abbr = name
                    stats["entries_without_abbr"] += 1

                aliases = [
                    _clean(item) for item in ORIGINAL_ALIAS_RE.findall(f"{name} {cells[3] if len(cells) > 3 else ''}")
                ]
                pending = {
                    "type": kind,
                    "abbr": _fix_hyphenation(abbr),
                    "full_name": name,
                    "aliases": aliases,
                    "category": category,
                    "rank": rank,
                    "publisher": publisher,
                    "source_url": url,
                }
                key = (kind, pending["abbr"], pending["category"])
                if key in seen:
                    stats["duplicate_entries"] += 1
                    pending = None
                    continue
                seen.add(key)
                entries.append(pending)

    version = "unknown"
    try:
        head = doc[0].get_text()
        year_match = TITLE_YEAR_RE.search(head)
        if year_match:
            version = year_match.group(1)
    except Exception:  # noqa: BLE001 - 版本推断失败不阻塞
        pass
    doc.close()
    return entries, stats, version


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pdf", required=True, help="CCF 官方目录 PDF 路径")
    parser.add_argument("--out", required=True, help="输出 JSON 路径")
    parser.add_argument("--version", default=None, help="目录版本年份（缺省从 PDF 标题推断）")
    args = parser.parse_args()

    pdf_path = Path(args.pdf)
    if not pdf_path.exists():
        print(f"缺少目录 PDF：{pdf_path}")
        return 2

    entries, stats, detected = parse_pdf(pdf_path)
    version = args.version or detected
    applicable_from, applicable_to = APPLICABLE.get(version, (None, None))

    payload = {
        "catalog_version": f"CCF-{version}",
        "title": f"中国计算机学会推荐国际学术会议和期刊目录（{version} 年）",
        "publisher": "中国计算机学会（CCF）",
        "source_page": SOURCE_PAGES.get(version, ""),
        "source_file_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
        "source_file_name": pdf_path.name,
        "applicable_from": applicable_from,
        "applicable_to": applicable_to,
        "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "notes": [
            "会议论文仅指 Full/Regular paper；Workshop/Short/Demo 等不在目录考虑范围。",
            "等级来自目录条目与目录版本匹配，不针对单篇论文做主观评级。",
            "同名缩写若在不同领域等级不同，以条目所在领域为准（category 字段）。",
            "适用年份用于把论文发表年份与目录版本绑定；越界年份不得默认判为 A。",
        ],
        "entry_count": len(entries),
        "parse_stats": stats,
        "entries": entries,
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    by_rank: dict[str, int] = defaultdict(int)
    by_type: dict[str, int] = defaultdict(int)
    for item in entries:
        by_rank[item["rank"]] += 1
        by_type[item["type"]] += 1
    print(f"版本 CCF-{version}（适用 {applicable_from}–{applicable_to or '至今'}）")
    print(f"条目 {len(entries)} | 等级 {dict(by_rank)} | 类型 {dict(by_type)}")
    print(f"解析统计 {stats}")
    print("written", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
