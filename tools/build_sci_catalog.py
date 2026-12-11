"""把 JCR / 中科院分区 CSV 转成可追溯的项目内目录（SCI 分区）。

为什么保留原始 CSV 而不是手写映射
--------------------------------
分区是"目录条目 + 目录年份"的确定性事实，不是对单篇论文的主观评级。
本脚本只做三件事：

1. 校验 CSV 表头与行数（防止拿到错文件/截断文件）；
2. 把源文件复制到 ``resources/sci/``（**入库**，换机器可用）；
3. 生成 ``resources/sci/sci_catalog_<year>.json`` 元数据：版本、适用年份、
   源文件名与 **SHA256**、条目数、字段说明。

判定引擎（`app/discovery/sci.py`）运行时直接读入库的 CSV 建索引，不二次转换。
目录更新后需调用 ``app.discovery.sci.reload_registry()``（重启服务自动生效）。

用法::

    python tools/build_sci_catalog.py
    python tools/build_sci_catalog.py --jcr data/sci/raw/JCR2025-UTF8.csv \
        --cas data/sci/raw/FQBJCR2025-UTF8.csv --year 2025 --check

``--check`` 只校验现有入库文件与元数据哈希是否一致，不写文件。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RESOURCE_DIR = ROOT / "resources" / "sci"

JCR_REQUIRED = {
    "Journal",
    "ISSN",
    "EISSN",
    "Web of Science",
    "IF(2025)",
    "Category_1",
    "IF Quartile(2025)_1",
}
CAS_REQUIRED = {
    "Journal",
    "年份",
    "ISSN/EISSN",
    "Web of Science",
    "大类",
    "大类分区",
    "Top",
    "小类1",
    "小类1分区",
}

SOURCE_PAGES = {
    "jcr": "https://www.webofscience.com/wos/jcr",
    "cas": "https://www.fenqubiao.com/",
}


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_header(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            return next(reader)
        except StopIteration as exc:
            raise ValueError(f"CSV 为空：{path}") from exc


def _count_rows(path: Path) -> int:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return sum(1 for _ in csv.DictReader(handle))


def validate(path: Path, required: set[str], label: str) -> int:
    if not path.exists():
        raise FileNotFoundError(f"{label} 源 CSV 不存在：{path}")
    header = set(_read_header(path))
    missing = required - header
    if missing:
        raise ValueError(f"{label} 表头缺少字段：{sorted(missing)}（文件：{path}）")
    count = _count_rows(path)
    if count < 1000:
        raise ValueError(f"{label} 只有 {count} 行，疑似截断或错文件：{path}")
    return count


def build(args: argparse.Namespace) -> Path:
    year = args.year
    jcr_path = Path(args.jcr)
    cas_path = Path(args.cas)
    jcr_rows = validate(jcr_path, JCR_REQUIRED, "JCR")
    cas_rows = validate(cas_path, CAS_REQUIRED, "中科院分区")

    RESOURCE_DIR.mkdir(parents=True, exist_ok=True)
    stored: dict[str, Any] = {}
    for system, source in (("jcr", jcr_path), ("cas", cas_path)):
        target = RESOURCE_DIR / f"{system}_{year}.csv"
        if source.resolve() != target.resolve():
            shutil.copy2(source, target)
        stored[system] = {
            "year": year,
            "source_file": target.name,
            "source_file_sha256": sha256_of(target),
            "source_page": SOURCE_PAGES[system],
            "entry_count": jcr_rows if system == "jcr" else cas_rows,
            "original_name": source.name,
        }

    meta = {
        "catalog_version": f"SCI-{year}",
        "title": f"{year} 年 SCI 期刊分区目录（JCR + 中科院）",
        "publisher": "Clarivate JCR / 中科院文献情报中心分区表（由用户提供原始 CSV）",
        "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "applicable_from": year,
        "applicable_to": year,
        "systems": stored,
        "notes": [
            "JCR 分区来自 IF Quartile 字段（Q1~Q4），N/A 不参与判定；一篇期刊可按多个 WoS 类别给出不同分区。",
            "中科院分区来自 FQB 分区表：大类分区为 1~4 区，Top 表示 Top 期刊；小类分区同理。",
            "两套体系口径不同（JCR 按类别，中科院有大类/小类），不可混为一谈；结果分别给出。",
            "等级来自目录条目匹配，不对单篇论文做主观评级；无法确认时返回 UNKNOWN/NOT_LISTED。",
            "原始 CSV 随项目入库，元数据记录 SHA256，可逐字节复核来源。",
        ],
    }
    out_path = RESOURCE_DIR / f"sci_catalog_{year}.json"
    out_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_path


def check(args: argparse.Namespace) -> None:
    year = args.year
    meta_path = RESOURCE_DIR / f"sci_catalog_{year}.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"元数据不存在：{meta_path}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for system, info in meta["systems"].items():
        path = RESOURCE_DIR / info["source_file"]
        actual = sha256_of(path)
        if actual != info["source_file_sha256"]:
            raise ValueError(f"{system} 源文件哈希不匹配：{path}")
        count = _count_rows(path)
        if count != info["entry_count"]:
            raise ValueError(f"{system} 行数不匹配：{count} != {info['entry_count']}")
        print(f"[OK] {system}: {info['source_file']} {count} 行 sha256={actual[:16]}…")


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 SCI 分区目录")
    parser.add_argument("--jcr", default=str(ROOT / "data" / "sci" / "raw" / "JCR2025-UTF8.csv"))
    parser.add_argument("--cas", default=str(ROOT / "data" / "sci" / "raw" / "FQBJCR2025-UTF8.csv"))
    parser.add_argument("--year", type=int, default=2025)
    parser.add_argument("--check", action="store_true", help="只校验已有目录，不写文件")
    args = parser.parse_args()

    if args.check:
        check(args)
        print("[OK] 目录校验通过")
        return 0

    out = build(args)
    print(f"[OK] 目录已生成：{out}")
    for system, info in json.loads(out.read_text(encoding="utf-8"))["systems"].items():
        print(f"  {system}: {info['source_file']} {info['entry_count']} 行 sha256={info['source_file_sha256'][:16]}…")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
