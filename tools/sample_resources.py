"""资源采样器（Phase 7 场景 D）：按间隔采样 CPU/RAM/GPU，写 JSONL。

用法：python tools/sample_resources.py --out data/eval/phase7/d_resources.jsonl --seconds 240
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--seconds", type=float, default=240)
    parser.add_argument("--interval", type=float, default=1.5)
    args = parser.parse_args()

    from app.core.resources import snapshot

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with out.open("w", encoding="utf-8") as fh:
        while time.time() - started < args.seconds:
            fh.write(json.dumps({"ts": round(time.time() - started, 1), **snapshot()},
                                ensure_ascii=False) + "\n")
            fh.flush()
            time.sleep(args.interval)
    print(f"sampled {args.seconds}s -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
