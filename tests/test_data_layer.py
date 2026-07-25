"""M1 数据层测试：bi5 解码、确定性存储、manifest、QA、三时间戳契约、下载器逻辑。"""

import lzma
import struct
from datetime import UTC, datetime, date

import polars as pl
import pytest

from engine.data.bi5 import decode_bi5, hour_utc
from engine.data.macro import (
    alfred_observations_to_frame,
    eodhd_eod_to_frame,
    validate_macro_frame,
)
from engine.data.qa import check_price_sanity, month_qa
from engine.data.store import file_hash, update_manifest, write_parquet_deterministic
from tools.download_dukascopy import SYMBOL_META, _url, iter_hours


# ---------- bi5 解码 ----------

def _make_bi5(records: list[tuple[int, int, int, float, float]]) -> bytes:
    raw = b"".join(struct.pack(">IIIff", *r) for r in records)
    return lzma.compress(raw, format=lzma.FORMAT_ALONE)


def test_decode_bi5_roundtrip():
    hour = hour_utc(2024, 1, 15, 10)
    # XAUUSD divisor=1000：2030123 → 2030.123
    raw = _make_bi5([
        (0, 2030_123, 2030_050, 1.5, 2.0),
        (3_599_999, 2031_000, 2030_900, 0.5, 0.7),
    ])
    df = decode_bi5(raw, hour, divisor=1_000.0)
    assert df.height == 2
    assert df["ts_utc_ms"][0] == int(hour.timestamp() * 1000)
    assert df["ts_utc_ms"][1] == int(hour.timestamp() * 1000) + 3_599_999
    assert df["ask"][0] == pytest.approx(2030.123)
    assert df["bid"][0] == pytest.approx(2030.050)
    assert df["bid_vol"][1] == pytest.approx(0.7)


def test_decode_bi5_empty():
    assert decode_bi5(b"", hour_utc(2024, 1, 15, 10), 1000.0).height == 0


def test_decode_bi5_rejects_naive_datetime():
    with pytest.raises(ValueError):
        decode_bi5(b"", datetime(2024, 1, 15, 10), 1000.0)


# ---------- 确定性存储与 manifest ----------

def test_parquet_deterministic_and_manifest(tmp_path):
    df = pl.DataFrame({"ts_utc_ms": [1, 2, 3], "bid": [1.0, 2.0, 3.0]})
    p1, p2 = tmp_path / "a.parquet", tmp_path / "b.parquet"
    write_parquet_deterministic(df, p1)
    write_parquet_deterministic(df, p2)
    assert p1.read_bytes() == p2.read_bytes(), "同输入必须逐字节一致（M1 验收）"

    m = tmp_path / "manifest.json"
    h1 = update_manifest({"a": p1}, path=m, base_dir=tmp_path)
    h2 = update_manifest({"a": p1}, path=m, base_dir=tmp_path)
    assert h1 == h2, "重复登记同一文件 manifest_hash 不变"
    h3 = update_manifest({"b": p2}, path=m, base_dir=tmp_path)
    assert h3 != h1, "新增文件改变 manifest_hash"
    assert file_hash(p1) == file_hash(p2)


# ---------- QA ----------

def _ticks(ts_list, bid=2000.0, ask=2000.5):
    n = len(ts_list)
    return pl.DataFrame({
        "ts_utc_ms": ts_list,
        "bid": [bid] * n, "ask": [ask] * n,
        "bid_vol": [1.0] * n, "ask_vol": [1.0] * n,
    })


def test_qa_detects_gap_in_open_hours():
    # 2024-01-16 是周二，10:00 UTC 开放时段；制造 30 分钟空洞
    base = int(datetime(2024, 1, 16, 10, tzinfo=UTC).timestamp() * 1000)
    ts = list(range(base, base + 5 * 60_000, 10_000))          # 10:00–10:05 密集
    ts += list(range(base + 35 * 60_000, base + 40 * 60_000, 10_000))  # 10:35 恢复
    qa = month_qa(_ticks(ts), "XAUUSD", 2024, 1)
    assert qa.n_gaps == 1
    assert qa.gap_minutes_total == pytest.approx(30.0, abs=0.5)


def test_qa_tolerates_maintenance_band_gap():
    # 21:30 UTC 起的缺口在维护宽容带内，不计
    base = int(datetime(2024, 1, 16, 21, 30, tzinfo=UTC).timestamp() * 1000)
    ts = [base, base + 40 * 60_000]
    qa = month_qa(_ticks(ts), "XAUUSD", 2024, 1)
    assert qa.n_gaps == 0


def test_qa_flags_negative_spread_and_nonmonotonic():
    base = int(datetime(2024, 1, 16, 10, tzinfo=UTC).timestamp() * 1000)
    df = pl.DataFrame({
        "ts_utc_ms": [base + 1000, base],          # 非单调
        "bid": [2000.0, 2000.0], "ask": [1999.0, 2000.5],  # 一条负点差
        "bid_vol": [1.0, 1.0], "ask_vol": [1.0, 1.0],
    })
    qa = month_qa(df, "XAUUSD", 2024, 1)
    problems = check_price_sanity(qa, 100, 10_000)
    assert not qa.monotonic
    assert qa.n_negative_spread == 1
    assert any("负点差" in p for p in problems) and any("非单调" in p for p in problems)


def test_qa_price_sanity_catches_wrong_divisor():
    base = int(datetime(2024, 1, 16, 10, tzinfo=UTC).timestamp() * 1000)
    qa = month_qa(_ticks([base], bid=2.030, ask=2.031), "XAUUSD", 2024, 1)  # 除多了 1000 倍
    assert any("divisor" in p for p in check_price_sanity(qa, 100, 10_000))


# ---------- 三时间戳契约 ----------

def test_eodhd_frame_contract():
    rows = [{"date": "2024-01-15", "adjusted_close": 102.5},
            {"date": "2024-01-16", "adjusted_close": 103.0}]
    df = eodhd_eod_to_frame(rows, "adjusted_close", ingested_at_ms=1_700_000_000_000)
    validate_macro_frame(df)
    # available_at = 次日 00:00 UTC（保守）
    assert df["available_at"][0] - df["event_time"][0] == 86_400_000


def test_alfred_keeps_revision_history():
    obs = [
        {"date": "2024-01-15", "value": "1.80", "realtime_start": "2024-01-16", "realtime_end": "2024-02-14"},
        {"date": "2024-01-15", "value": "1.85", "realtime_start": "2024-02-15", "realtime_end": "9999-12-31"},
        {"date": "2024-01-16", "value": ".",    "realtime_start": "2024-01-17", "realtime_end": "9999-12-31"},
    ]
    df = alfred_observations_to_frame(obs, ingested_at_ms=0)
    validate_macro_frame(df)
    assert df.height == 2, "缺测（.）被剔除，修订历史两行都保留"
    assert set(df["vintage"].to_list()) == {"2024-01-16", "2024-02-15"}


def test_merge_clipped_vintages():
    from engine.data.macro import merge_clipped_vintages
    obs = [
        # 同一 vintage 被窗口边界切成两段（值相同、realtime 相邻）→ 合并
        {"date": "2024-01-15", "value": "1.80", "realtime_start": "2024-01-16", "realtime_end": "2024-12-31"},
        {"date": "2024-01-15", "value": "1.80", "realtime_start": "2025-01-01", "realtime_end": "2025-02-14"},
        # 真实修订（值不同）→ 保留
        {"date": "2024-01-15", "value": "1.85", "realtime_start": "2025-02-15", "realtime_end": "9999-12-31"},
    ]
    merged = merge_clipped_vintages(obs)
    assert len(merged) == 2
    assert merged[0]["realtime_start"] == "2024-01-16"
    assert merged[0]["realtime_end"] == "2025-02-14"
    assert merged[1]["value"] == "1.85"


def test_validate_macro_frame_rejects_future_leak():
    df = pl.DataFrame({
        "event_time": [100], "available_at": [50],   # 早于 event_time → 未来函数隐患
        "ingested_at": [0], "vintage": ["x"], "value": [1.0],
    })
    with pytest.raises(ValueError, match="available_at"):
        validate_macro_frame(df)


# ---------- 下载器逻辑 ----------

def test_dukascopy_url_month_is_zero_based():
    assert _url("XAUUSD", 2024, 1, 15, 10) == \
        "https://datafeed.dukascopy.com/datafeed/XAUUSD/2024/00/15/10h_ticks.bi5"
    assert "/2024/11/" in _url("XAUUSD", 2024, 12, 1, 0)


def test_iter_hours_skips_closed():
    hours = list(iter_hours(date(2024, 1, 13), date(2024, 1, 14)))  # 周六、周日
    assert all(h[2] != 13 for h in hours), "周六全跳"
    sunday_hours = [h[3] for h in hours if h[2] == 14]
    assert min(sunday_hours) == 20, "周日 20:00 UTC 前跳过"


def test_symbol_meta_has_xauusd():
    assert SYMBOL_META["XAUUSD"]["divisor"] == 1_000.0
    assert SYMBOL_META["XAUUSD"]["start"] == date(2003, 5, 5)
