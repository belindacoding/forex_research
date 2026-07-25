#!/usr/bin/env python3
"""FRED/ALFRED point-in-time 下载（如 DFII10 实际利率）→ 三时间戳 curated parquet。

ALFRED 返回带 realtime_start/realtime_end 的修订历史，available_at 取
realtime_start 次日（保守），修订历史完整保留——引擎按 available_at ≤ t
过滤，杜绝"用最新修订值回填历史"（PROJECT_SPEC.md §7.4）。

用法:
    FRED_API_KEY=... python tools/download_fred.py DFII10
（API key 免费申请：https://fred.stlouisfed.org/docs/api/api_key.html）
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from engine.data.macro import alfred_observations_to_frame, validate_macro_frame
from engine.data.paths import CURATED_DIR
from engine.data.store import update_manifest, write_parquet_deterministic


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("series")
    args = ap.parse_args()

    key = os.environ.get("FRED_API_KEY")
    if not key:
        print("✗ 需要 FRED_API_KEY 环境变量（免费申请，见本文件 docstring）", file=sys.stderr)
        return 1

    # ALFRED 限单次请求 ≤2000 个 vintage → 按 realtime 区间 5 年分窗，
    # 窗口边界截断的 vintage 由 merge_clipped_vintages 合并
    obs = []
    this_year = datetime.now(UTC).year
    windows = []
    start = "1776-07-04"
    for y in range(2000, this_year + 1, 5):
        windows.append((start, f"{y + 4}-12-31"))
        start = f"{y + 5}-01-01"
    windows[-1] = (windows[-1][0], "9999-12-31")

    for rs, re_ in windows:
        offset = 0
        while True:
            r = httpx.get(
                "https://api.stlouisfed.org/fred/series/observations",
                params={
                    "series_id": args.series, "api_key": key, "file_type": "json",
                    "realtime_start": rs, "realtime_end": re_,
                    "limit": 100_000, "offset": offset,
                },
                timeout=120.0,
            )
            if r.status_code == 400 and (
                "does not exist in ALFRED" in r.text or "no data" in r.text.lower()
            ):
                break  # 该窗口早于序列进入 ALFRED
            r.raise_for_status()
            batch = r.json()["observations"]
            obs.extend(batch)
            if len(batch) < 100_000:
                break
            offset += len(batch)

    from engine.data.macro import merge_clipped_vintages
    obs = merge_clipped_vintages(obs)

    ingested = int(datetime.now(UTC).timestamp() * 1000)
    df = alfred_observations_to_frame(obs, ingested)
    validate_macro_frame(df)

    out = CURATED_DIR / "macro" / "fred" / f"{args.series}.parquet"
    write_parquet_deterministic(df, out)
    mh = update_manifest({f"macro/fred/{args.series}": out})
    print(f"{args.series}: {df.height} 行（含修订历史）→ {out}\nmanifest_hash = {mh}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
