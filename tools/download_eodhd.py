#!/usr/bin/env python3
"""EODHD 日线下载（宏观状态变量，如 DXY.INDX）→ 三时间戳 curated parquet。

用法:
    EODHD_API_KEY=... python tools/download_eodhd.py DXY.INDX [--field adjusted_close]

产物: data/curated/macro/eodhd/<SYMBOL>.parquet（MACRO_SCHEMA 四列 + value）
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from engine.data.macro import eodhd_eod_to_frame, validate_macro_frame
from engine.data.paths import CURATED_DIR
from engine.data.store import update_manifest, write_parquet_deterministic


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("--field", default="adjusted_close")
    ap.add_argument("--from-date", default="2003-01-01")
    args = ap.parse_args()

    key = os.environ.get("EODHD_API_KEY")
    if not key:
        print("✗ 需要 EODHD_API_KEY 环境变量", file=sys.stderr)
        return 1

    r = httpx.get(
        f"https://eodhd.com/api/eod/{args.symbol}",
        params={"api_token": key, "fmt": "json", "from": args.from_date},
        timeout=60.0,
    )
    r.raise_for_status()
    rows = r.json()

    ingested = int(datetime.now(UTC).timestamp() * 1000)
    df = eodhd_eod_to_frame(rows, args.field, ingested)
    validate_macro_frame(df)

    out = CURATED_DIR / "macro" / "eodhd" / f"{args.symbol}.parquet"
    write_parquet_deterministic(df, out)
    mh = update_manifest({f"macro/eodhd/{args.symbol}": out})
    print(f"{args.symbol}: {df.height} 行 → {out}\nmanifest_hash = {mh}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
