#!/usr/bin/env python3
"""声明 holdout 锁定边界（§8.3；data-ingestor 角色经本 CLI 执行）。

把 {locked_from_ts_utc_ms, locked_partitions, declared_on} 写进
data/manifest.json 的 holdout 块。边界只能向后推移（滚动收紧）；
锁定分区从 manifest 已登记的 tick 分区推导。

用法：
    declare_holdout.py XAUUSD --locked-from 2025-08-01
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from engine.stats.holdout import HoldoutError, declare_holdout   # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("--locked-from", required=True,
                    help="锁定起始日（ISO，通常 = 今天 − 12 个月）")
    ap.add_argument("--manifest", default=str(REPO / "data" / "manifest.json"))
    args = ap.parse_args()

    path = Path(args.manifest)
    if not path.exists():
        print(f"✗ manifest 不存在: {path}", file=sys.stderr)
        return 1
    manifest = json.loads(path.read_text())
    try:
        block = declare_holdout(manifest, args.symbol,
                                date.fromisoformat(args.locked_from),
                                declared_on=date.today())
    except HoldoutError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, sort_keys=True, indent=1, ensure_ascii=False)
        f.write("\n")
    print(json.dumps({args.symbol: block}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
