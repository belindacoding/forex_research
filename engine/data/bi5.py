"""Dukascopy .bi5 tick 文件解码。

格式：LZMA(alone) 压缩，每条记录 20 字节大端：
    uint32  ms_offset   （小时内毫秒偏移）
    uint32  ask_points  （整数点，price = points / divisor）
    uint32  bid_points
    float32 ask_vol
    float32 bid_vol

divisor 因品种而异（FX 主流 1e5，JPY 交叉与金属 1e3），由调用方
从 SYMBOL_META 传入——解码器本身不猜。
"""

from __future__ import annotations

import lzma
from datetime import UTC, datetime

import numpy as np
import polars as pl

_RECORD_DTYPE = np.dtype([
    ("ms", ">u4"),
    ("ask", ">u4"),
    ("bid", ">u4"),
    ("ask_vol", ">f4"),
    ("bid_vol", ">f4"),
])

TICK_SCHEMA = {
    "ts_utc_ms": pl.Int64,
    "bid": pl.Float64,
    "ask": pl.Float64,
    "bid_vol": pl.Float32,
    "ask_vol": pl.Float32,
}


def decode_bi5(raw: bytes, hour_start_utc: datetime, divisor: float) -> pl.DataFrame:
    """解码单个 bi5 小时文件为 tick DataFrame。空输入返回空 frame。"""
    if hour_start_utc.tzinfo is None or hour_start_utc.utcoffset().total_seconds() != 0:
        raise ValueError("hour_start_utc 必须是 UTC aware datetime")
    if not raw:
        return pl.DataFrame(schema=TICK_SCHEMA)

    data = lzma.decompress(raw)
    if len(data) % _RECORD_DTYPE.itemsize:
        raise ValueError(f"bi5 长度 {len(data)} 不是 {_RECORD_DTYPE.itemsize} 的倍数")
    rec = np.frombuffer(data, dtype=_RECORD_DTYPE)

    base_ms = int(hour_start_utc.timestamp() * 1000)
    return pl.DataFrame(
        {
            "ts_utc_ms": base_ms + rec["ms"].astype(np.int64),
            "bid": rec["bid"].astype(np.float64) / divisor,
            "ask": rec["ask"].astype(np.float64) / divisor,
            "bid_vol": rec["bid_vol"].astype(np.float32),
            "ask_vol": rec["ask_vol"].astype(np.float32),
        },
        schema=TICK_SCHEMA,
    )


def hour_utc(year: int, month: int, day: int, hour: int) -> datetime:
    return datetime(year, month, day, hour, tzinfo=UTC)
