"""curated tick 数据质量检查（缺口、单调性、点差合理性、DST 对齐）。

M2 起市场开放判定来自 engine.clock 的正式会话日历（symbols/<SYM>.yaml 的
futures_anchor.maintenance_break 声明维护窗口 + 美国假日日历），替换 M1 的
UTC 近似规则。周末/维护窗口/假日随美国 DST 漂移由 tz database 处理，
周末边界的缺口误报由此消除。

缺口判定：相邻 tick 间隔 > GAP_THRESHOLD_MS 为候选；候选区间内按日历
计算的"流动分钟数"（开放时间去掉每个收盘前 60 分钟的流动性衰减宽容带，
见 engine.clock.market_hours.PRECLOSE_BAND_MIN）超过阈值才计为缺口，
gap_minutes_total 也按流动分钟数累计——闭市时段不再冒充数据缺口。

已知局限：跨月份分区边界的缺口不可见（逐月独立检查，M1 起如此）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import cache

import polars as pl

from engine.clock import MarketHours, OpenMinuteIndex, load_symbol_clock

GAP_THRESHOLD_MS = 5 * 60 * 1000  # 流动时段内 >5 分钟无 tick 记为缺口


@dataclass(frozen=True)
class MonthQA:
    symbol: str
    year: int
    month: int
    n_ticks: int
    monotonic: bool
    coverage_pct: float          # 开放分钟中有 tick 的比例
    n_gaps: int
    gap_minutes_total: float     # 缺口内流动分钟数合计（不含闭市/宽容带时间）
    gaps: list[tuple[str, str]]  # (start_iso, end_iso)
    spread_p50: float | None
    spread_p99: float | None
    n_negative_spread: int
    price_min: float | None
    price_max: float | None
    quiet_hour_utc: int | None   # tick 最少的整点（应随美国 DST 在 21/22 间切换）


@cache
def _market_hours(symbol: str) -> MarketHours:
    return load_symbol_clock(symbol).market_hours


def _month_bounds_ms(year: int, month: int) -> tuple[int, int]:
    t0 = datetime(year, month, 1, tzinfo=UTC)
    t1 = datetime(year + 1, 1, 1, tzinfo=UTC) if month == 12 \
        else datetime(year, month + 1, 1, tzinfo=UTC)
    return int(t0.timestamp() * 1000), int(t1.timestamp() * 1000)


def month_qa(df: pl.DataFrame, symbol: str, year: int, month: int,
             price_sane: tuple[float, float] = (100.0, 10_000.0)) -> MonthQA:
    if df.height == 0:
        return MonthQA(symbol, year, month, 0, True, 0.0, 0, 0.0, [],
                       None, None, 0, None, None, None)

    hours = _market_hours(symbol)
    ts = df["ts_utc_ms"]
    monotonic = bool((ts.diff().drop_nulls() >= 0).all())

    spread = (df["ask"] - df["bid"])
    n_neg = int((spread < 0).sum())
    mid = ((df["bid"] + df["ask"]) / 2)

    # —— 缺口检测：候选 = 相邻 tick 间隔 > 阈值；按日历折算流动分钟数 ——
    prev = ts.shift(1)
    gap_df = (
        df.with_columns(prev_ts=prev)
        .filter((pl.col("ts_utc_ms") - pl.col("prev_ts")) > GAP_THRESHOLD_MS)
        .select("prev_ts", "ts_utc_ms")
    )
    gaps: list[tuple[str, str]] = []
    gap_ms_total = 0
    for start, end in gap_df.iter_rows():
        liquid_ms = hours.liquid_ms_between(start, end)
        if liquid_ms <= GAP_THRESHOLD_MS:
            continue
        gaps.append((
            datetime.fromtimestamp(start / 1000, tz=UTC).isoformat(),
            datetime.fromtimestamp(end / 1000, tz=UTC).isoformat(),
        ))
        gap_ms_total += liquid_ms

    # —— 覆盖率：开放分钟中有 tick 的比例 ——
    m0, m1 = _month_bounds_ms(year, month)
    index = OpenMinuteIndex(hours, m0, m1)
    minute_starts = ((ts // 60_000) * 60_000).unique()
    open_minutes_with_ticks = sum(1 for m in minute_starts.to_list() if index.is_open(m))
    total_open_minutes = hours.open_ms_between(m0, m1) // 60_000
    coverage = open_minutes_with_ticks / total_open_minutes if total_open_minutes else 0.0

    # —— 安静小时（维护休市定位，用于 DST 对齐目测）——
    hour_counts = (
        df.with_columns(h=((pl.col("ts_utc_ms") // 3_600_000) % 24).cast(pl.Int32))
        .group_by("h").len().sort("len")
    )
    quiet = int(hour_counts["h"][0]) if hour_counts.height == 24 else None

    return MonthQA(
        symbol=symbol, year=year, month=month, n_ticks=df.height,
        monotonic=monotonic,
        coverage_pct=round(100 * coverage, 2),
        n_gaps=len(gaps),
        gap_minutes_total=round(gap_ms_total / 60_000, 1),
        gaps=gaps,
        spread_p50=round(float(spread.quantile(0.5)), 5),
        spread_p99=round(float(spread.quantile(0.99)), 5),
        n_negative_spread=n_neg,
        price_min=round(float(mid.min()), 3),
        price_max=round(float(mid.max()), 3),
        quiet_hour_utc=quiet,
    )


def qa_to_dict(qa: MonthQA) -> dict:
    return asdict(qa)


def check_price_sanity(qa: MonthQA, lo: float, hi: float) -> list[str]:
    """价格范围检查——divisor 配错时价格会差千倍，一眼可见。"""
    problems = []
    if qa.price_min is not None and qa.price_min < lo:
        problems.append(f"price_min={qa.price_min} < {lo}（divisor 配置可疑）")
    if qa.price_max is not None and qa.price_max > hi:
        problems.append(f"price_max={qa.price_max} > {hi}（divisor 配置可疑）")
    if qa.n_negative_spread:
        problems.append(f"{qa.n_negative_spread} 条负点差")
    if not qa.monotonic:
        problems.append("时间戳非单调")
    return problems
