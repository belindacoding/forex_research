#!/usr/bin/env python3
"""导出 curated tick 样本到 MT5 的 MQL5\\Files\\crucible_ticks.csv（M2.5）。

价格在导出时用引擎 Quantizer 预量化到 registry 的 tick_size——custom
symbol 是 digits=2，若把 3 位小数原样交给 MT5 会发生不受我们控制的二次
舍入；量化必须只发生一次、且发生在引擎侧（与回测同一 round 语义）。

用法:
    uv run python tools/mt5/export_ticks.py XAUUSD 2025-06-02 2025-06-04
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import polars as pl

from engine.backtest.quant import Quantizer
from engine.data.paths import CURATED_DIR
from engine.registry import load_symbol

MT5_FILES = (Path.home() / "Library/Application Support/net.metaquotes.wine.metatrader5"
             / "drive_c/Program Files/MetaTrader 5/MQL5/Files")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("start")             # YYYY-MM-DD（含）
    ap.add_argument("end")               # YYYY-MM-DD（不含）
    ap.add_argument("--out", type=Path, default=MT5_FILES / "crucible_ticks.csv")
    args = ap.parse_args()

    spec = load_symbol(Path("symbols") / f"{args.symbol}.yaml")
    q = Quantizer(spec.tick_size, spec.lot_step)
    t0 = int(datetime.fromisoformat(args.start).replace(tzinfo=UTC).timestamp() * 1000)
    t1 = int(datetime.fromisoformat(args.end).replace(tzinfo=UTC).timestamp() * 1000)

    months = set()
    cur = datetime.fromisoformat(args.start)
    end = datetime.fromisoformat(args.end)
    while cur <= end:
        months.add((cur.year, cur.month))
        cur = (cur.replace(day=1) + timedelta(days=32)).replace(day=1)

    frames = []
    for y, m in sorted(months):
        f = CURATED_DIR / "ticks" / args.symbol / f"{y:04d}" / f"{m:02d}.parquet"
        if f.exists():
            frames.append(pl.read_parquet(f, columns=["ts_utc_ms", "bid", "ask"]))
    if not frames:
        print("✗ 区间内无 curated 数据", file=sys.stderr)
        return 1

    df = (pl.concat(frames)
          .filter((pl.col("ts_utc_ms") >= t0) & (pl.col("ts_utc_ms") < t1))
          .sort("ts_utc_ms")
          .with_columns(
              bid=(pl.col("bid") / spec.tick_size).round(0) * spec.tick_size,
              ask=(pl.col("ask") / spec.tick_size).round(0) * spec.tick_size,
          ))
    assert q.normalize_price(float(df["bid"][0])) == float(df["bid"][0])
    args.out.parent.mkdir(parents=True, exist_ok=True)
    df.write_csv(args.out, include_header=False,
                 float_precision=max(0, len(str(spec.tick_size).split(".")[-1])))
    print(f"✓ {df.height} ticks（tick_size={spec.tick_size} 已量化）→ {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
