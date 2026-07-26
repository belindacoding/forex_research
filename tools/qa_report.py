#!/usr/bin/env python3
"""curated tick 数据质量报告（M1 验收：每月缺口覆盖率 + 全部缺口区间）。

用法:
    python tools/qa_report.py XAUUSD [--json data/curated/_qa/XAUUSD.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import polars as pl

from engine.data.paths import CURATED_DIR
from engine.data.qa import check_price_sanity, month_qa, qa_to_dict


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("--json", type=Path, default=None)
    ap.add_argument("--price-lo", type=float, default=100.0)
    ap.add_argument("--price-hi", type=float, default=10_000.0)
    args = ap.parse_args()

    root = CURATED_DIR / "ticks" / args.symbol
    files = sorted(root.rglob("*.parquet"))
    if not files:
        print(f"✗ {root} 下没有 curated 数据", file=sys.stderr)
        return 1

    results, problems_total = [], 0
    print(f"{'月份':<9}{'ticks':>12}{'覆盖率%':>9}{'缺口数':>7}{'缺口分钟':>9}"
          f"{'p50点差':>9}{'安静小时UTC':>12}")
    for f in files:
        y, m = int(f.parent.name), int(f.stem)
        qa = month_qa(pl.read_parquet(f), args.symbol, y, m)
        problems = check_price_sanity(qa, args.price_lo, args.price_hi)
        problems_total += len(problems)
        results.append({**qa_to_dict(qa), "problems": problems})
        print(f"{y}-{m:02d}  {qa.n_ticks:>12,}{qa.coverage_pct:>9}{qa.n_gaps:>7}"
              f"{qa.gap_minutes_total:>9}{qa.spread_p50 if qa.spread_p50 is not None else '-':>9}"
              f"{qa.quiet_hour_utc if qa.quiet_hour_utc is not None else '-':>12}")
        for p in problems:
            print(f"         ⚠ {p}")
        for g0, g1 in qa.gaps:
            print(f"         gap {g0} → {g1}")

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(results, ensure_ascii=False, indent=1))
        print(f"\nJSON 报告: {args.json}")

    print(f"\n{'✓ 无硬性问题' if problems_total == 0 else f'⚠ {problems_total} 个硬性问题'}"
          f"（缺口明细见上；开放判定来自 engine.clock 正式日历——周末/维护窗口/"
          f"美国假日随 DST 漂移，缺口按闭市外的流动分钟数折算）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
