#!/usr/bin/env python3
"""Dukascopy tick 数据断点续传下载器（M1 交付物，data-ingestor 角色经此 CLI 写 data/raw/）。

用法:
    python tools/download_dukascopy.py XAUUSD --start 2004-01-01 [--end 2026-07-25] [--workers 8]

行为:
- raw 文件落盘 data/raw/dukascopy/<SYM>/<YYYY>/<MM>/<DD>/<HH>h_ticks.bi5（月份 1-based；
  Dukascopy URL 的月份是 0-based，转换只发生在 _url() 内部——这是该数据源最经典的坑）
- 已存在的文件跳过（断点续传）；404/空响应写 0 字节标记文件，重跑不再请求
- 跳过必然闭市的小时：周六全天、周日 20:00 UTC 前
- 下载完成后用 --curate 生成 curated parquet 并更新 manifest
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from engine.data.paths import RAW_DIR, raw_bi5_path

# 品种元数据：divisor（bi5 整数点 → 价格）与数据起始日。新品种在此登记。
SYMBOL_META = {
    "XAUUSD": {"divisor": 1_000.0, "start": date(2003, 5, 5)},
    "XAGUSD": {"divisor": 1_000.0, "start": date(2003, 5, 5)},
    "EURUSD": {"divisor": 100_000.0, "start": date(2003, 5, 5)},
    "USDJPY": {"divisor": 1_000.0, "start": date(2003, 5, 5)},
}

BASE = "https://datafeed.dukascopy.com/datafeed"
_local = threading.local()


def _client() -> httpx.Client:
    if not hasattr(_local, "client"):
        _local.client = httpx.Client(timeout=30.0, headers={"User-Agent": "crucible-research/0.1"})
    return _local.client


def _url(symbol: str, y: int, m: int, d: int, h: int) -> str:
    return f"{BASE}/{symbol}/{y:04d}/{m - 1:02d}/{d:02d}/{h:02d}h_ticks.bi5"  # 月份 0-based！


def iter_hours(start: date, end: date):
    """生成需要请求的 (y, m, d, h)，跳过必然闭市的小时。"""
    day = start
    while day <= end:
        wd = day.weekday()
        if wd == 5:                      # 周六
            day += timedelta(days=1)
            continue
        for h in range(24):
            if wd == 6 and h < 20:       # 周日开盘前（留宽容量，实际 ~22:00 UTC 开）
                continue
            yield day.year, day.month, day.day, h
        day += timedelta(days=1)


def fetch_hour(symbol: str, y: int, m: int, d: int, h: int, raw_dir: Path,
               retries: int = 5) -> tuple[str, int]:
    """下载单个小时文件。返回 (状态, 字节数)。状态: ok|empty|skip"""
    target = raw_bi5_path(raw_dir, symbol, y, m, d, h)
    if target.exists():
        return "skip", target.stat().st_size
    url = _url(symbol, y, m, d, h)
    for attempt in range(retries):
        try:
            r = _client().get(url)
            if r.status_code == 404 or (r.status_code == 200 and not r.content):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()           # 空标记：该小时无数据，重跑不再请求
                return "empty", 0
            r.raise_for_status()
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(r.content)
            tmp.rename(target)           # 原子落盘，中断不会留半截文件
            return "ok", len(r.content)
        except (httpx.HTTPError, OSError):
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", default=None)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--raw-dir", type=Path, default=RAW_DIR)
    ap.add_argument("--curate", action="store_true", help="下载完成后生成 curated parquet")
    args = ap.parse_args()

    meta = SYMBOL_META.get(args.symbol)
    if not meta:
        print(f"✗ 未登记的品种 {args.symbol}，先在 SYMBOL_META 补充 divisor", file=sys.stderr)
        return 1

    start = max(date.fromisoformat(args.start), meta["start"])
    end = date.fromisoformat(args.end) if args.end else (datetime.now(UTC).date() - timedelta(days=1))

    hours = list(iter_hours(start, end))
    print(f"{args.symbol} {start} → {end}：{len(hours)} 个小时文件待检查")

    stats = {"ok": 0, "empty": 0, "skip": 0, "bytes": 0}
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(fetch_hour, args.symbol, *hm, args.raw_dir): hm for hm in hours}
        for i, fut in enumerate(as_completed(futures), 1):
            status, size = fut.result()
            stats[status] += 1
            stats["bytes"] += size
            if i % 2000 == 0 or i == len(hours):
                el = time.time() - t0
                print(f"  [{i}/{len(hours)}] ok={stats['ok']} empty={stats['empty']} "
                      f"skip={stats['skip']} {stats['bytes'] / 1e6:.0f}MB {el:.0f}s", flush=True)

    print(f"完成：新下载 {stats['ok']}，空 {stats['empty']}，续传跳过 {stats['skip']}，"
          f"共 {stats['bytes'] / 1e6:.1f} MB")

    if args.curate:
        from tools.curate_dukascopy import curate
        return curate(args.symbol, start.year, end.year, raw_dir=args.raw_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
