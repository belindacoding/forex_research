#!/usr/bin/env python3
"""raw bi5 → curated parquet（按 symbol/year/month 分区）+ manifest 更新。

确定性：同样的 raw 输入必须产生逐字节相同的 parquet（M1 验收）。
tick 数据的 available_at ≡ event_time（实时公开报价），故 tick parquet 只存
ts_utc_ms，三时间戳契约的完整四列适用于宏观数据（engine/data/macro.py）。

用法:
    python tools/curate_dukascopy.py XAUUSD --from-year 2004 --to-year 2026
"""

from __future__ import annotations

import argparse
import sys
from calendar import monthrange
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import polars as pl

from engine.data.bi5 import TICK_SCHEMA, decode_bi5, hour_utc
from engine.data.paths import CURATED_DIR, RAW_DIR, curated_tick_path, raw_bi5_path
from engine.data.store import update_manifest, write_parquet_deterministic


def curate_month(symbol: str, year: int, month: int, divisor: float,
                 raw_dir: Path = RAW_DIR) -> pl.DataFrame | None:
    """解码一个月的全部小时文件。无任何数据返回 None。"""
    frames = []
    for d in range(1, monthrange(year, month)[1] + 1):
        for h in range(24):
            p = raw_bi5_path(raw_dir, symbol, year, month, d, h)
            if not p.exists() or p.stat().st_size == 0:
                continue
            frames.append(decode_bi5(p.read_bytes(), hour_utc(year, month, d, h), divisor))
    if not frames:
        return None
    df = pl.concat(frames).sort("ts_utc_ms")
    if df.height == 0:
        return None
    return df.cast(TICK_SCHEMA)


def curate(symbol: str, from_year: int, to_year: int,
           raw_dir: Path = RAW_DIR, curated_dir: Path = CURATED_DIR,
           manifest_path: Path | None = None) -> int:
    from tools.download_dukascopy import SYMBOL_META
    divisor = SYMBOL_META[symbol]["divisor"]

    written: dict[str, Path] = {}
    for y in range(from_year, to_year + 1):
        for m in range(1, 13):
            df = curate_month(symbol, y, m, divisor, raw_dir)
            if df is None:
                continue
            out = curated_tick_path(curated_dir, symbol, y, m)
            write_parquet_deterministic(df, out)
            written[f"{symbol}/{y}/{m:02d}"] = out
            print(f"  {out.relative_to(curated_dir.parent)}  {df.height:,} ticks", flush=True)

    if not written:
        print("✗ 没有可 curate 的数据", file=sys.stderr)
        return 1

    kwargs = {"path": manifest_path} if manifest_path else {}
    mh = update_manifest(written, **kwargs)
    print(f"manifest_hash = {mh}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("--from-year", type=int, required=True)
    ap.add_argument("--to-year", type=int, required=True)
    args = ap.parse_args()
    return curate(args.symbol, args.from_year, args.to_year)


if __name__ == "__main__":
    raise SystemExit(main())
