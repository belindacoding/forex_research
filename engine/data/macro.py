"""宏观/外部数据的三时间戳契约（PROJECT_SPEC.md §7.4）与纯转换函数。

每条外部数据记录强制四列：
    event_time    事实所属/发生时刻（UTC ms）
    available_at  市场参与者最早可获得该值的时刻（UTC ms）——回测唯一合法过滤时间
    ingested_at   我们下载它的时刻（UTC ms）
    vintage       修订版本标识（字符串）

转换函数是纯函数（raw json → DataFrame），HTTP 由 tools/ 层负责——便于离线测试。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import polars as pl

MACRO_SCHEMA = {
    "event_time": pl.Int64,
    "available_at": pl.Int64,
    "ingested_at": pl.Int64,
    "vintage": pl.Utf8,
    "value": pl.Float64,
}


def _date_ms(d: str) -> int:
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=UTC).timestamp() * 1000)


def eodhd_eod_to_frame(rows: list[dict], field: str, ingested_at_ms: int) -> pl.DataFrame:
    """EODHD 日线 → 三时间戳 frame。

    EODHD 无修订版本概念，vintage 固定为 "eod"。
    available_at 保守取交易日次日 00:00 UTC（§7.4：无法确定精确可得时刻时
    取"当日收盘后"的保守值）。
    """
    out = {k: [] for k in MACRO_SCHEMA}
    for r in rows:
        et = _date_ms(r["date"])
        out["event_time"].append(et)
        out["available_at"].append(et + int(timedelta(days=1).total_seconds() * 1000))
        out["ingested_at"].append(ingested_at_ms)
        out["vintage"].append("eod")
        out["value"].append(float(r[field]) if r[field] is not None else None)
    return pl.DataFrame(out, schema=MACRO_SCHEMA).sort("event_time")


def alfred_observations_to_frame(observations: list[dict], ingested_at_ms: int) -> pl.DataFrame:
    """ALFRED point-in-time 观测 → 三时间戳 frame。

    ALFRED 每条观测带 realtime_start/realtime_end（该数值生效的公布窗口）：
    - event_time   = 观测所属日期（date）
    - available_at = realtime_start 当日 00:00 UTC 后的次日 00:00（保守：
                     FRED 发布具体钟点不可靠，取 realtime_start 次日）
    - vintage      = realtime_start
    同一 event_time 可有多行（历次修订），引擎按 available_at ≤ t 过滤后
    取 vintage 最大的一行——修订历史完整保留。
    """
    out = {k: [] for k in MACRO_SCHEMA}
    for o in observations:
        if o["value"] in (".", "", None):  # FRED 缺测标记
            continue
        rs = o["realtime_start"]
        out["event_time"].append(_date_ms(o["date"]))
        out["available_at"].append(_date_ms(rs) + 86_400_000)
        out["ingested_at"].append(ingested_at_ms)
        out["vintage"].append(rs)
        out["value"].append(float(o["value"]))
    return pl.DataFrame(out, schema=MACRO_SCHEMA).sort(["event_time", "vintage"])


def merge_clipped_vintages(observations: list[dict]) -> list[dict]:
    """合并 ALFRED 分窗请求在窗口边界截断的 vintage。

    ALFRED 单次请求限 2000 个 vintage，必须按 realtime 区间分窗拉取；
    跨窗口存续的观测会在每个窗口各返回一行，realtime_start 被截断到
    窗口起点。合并规则：同一 (date, value) 且前一行的 realtime_end
    与后一行的 realtime_start 相邻（±1 天）→ 视为同一 vintage，
    realtime_start 取最早值。

    已知局限：若某观测恰在窗口边界当天被修订回完全相同的值，会被
    误并为一条——对状态变量研究无实质影响，记录在此以示知情。
    """
    from datetime import date as _date

    def _d(s: str) -> _date:
        return _date.fromisoformat(s)

    obs = sorted(observations, key=lambda o: (o["date"], o["realtime_start"]))
    out: list[dict] = []
    for o in obs:
        if out:
            p = out[-1]
            if (p["date"] == o["date"] and p["value"] == o["value"]
                    and (_d(o["realtime_start"]) - _d(p["realtime_end"])).days <= 1):
                p["realtime_end"] = o["realtime_end"]
                continue
        out.append(dict(o))
    return out


def validate_macro_frame(df: pl.DataFrame) -> None:
    """契约校验：四列齐全、available_at ≥ event_time。"""
    missing = set(MACRO_SCHEMA) - set(df.columns)
    if missing:
        raise ValueError(f"缺少三时间戳契约列: {sorted(missing)}")
    bad = df.filter(pl.col("available_at") < pl.col("event_time")).height
    if bad:
        raise ValueError(f"{bad} 行 available_at 早于 event_time（未来函数隐患）")
