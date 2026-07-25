"""curated tick 数据质量检查（M1 验收：缺口、单调性、点差合理性、DST 对齐）。

注意：M1 阶段还没有 engine/clock（M2 交付），这里的"市场开放"判定用
保守近似（UTC 规则），并在报告中注明。M2 之后 QA 切换到正式会话日历。

近似开放规则（金属 OTC，UTC）：
- 周六全天关闭
- 周日 22:00 前关闭
- 周五 22:00 后关闭
- 每日 21:00–23:00 视为"维护窗口宽容带"（COMEX 休市 17:00–18:00 ET 随
  美国 DST 在 21/22:00 UTC 间漂移），此窗口内的缺口不计为异常
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime

import polars as pl

GAP_THRESHOLD_MS = 5 * 60 * 1000  # 开放时段内 >5 分钟无 tick 记为缺口


@dataclass(frozen=True)
class MonthQA:
    symbol: str
    year: int
    month: int
    n_ticks: int
    monotonic: bool
    coverage_pct: float          # 开放分钟中有 tick 的比例
    n_gaps: int
    gap_minutes_total: float
    gaps: list[tuple[str, str]]  # (start_iso, end_iso)，已过滤维护宽容带
    spread_p50: float | None
    spread_p99: float | None
    n_negative_spread: int
    price_min: float | None
    price_max: float | None
    quiet_hour_utc: int | None   # tick 最少的整点（应随美国 DST 在 21/22 间切换）


def _is_open_approx(ts_ms: int) -> bool:
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=UTC)
    wd, h = dt.weekday(), dt.hour
    if wd == 5:                       # 周六
        return False
    if wd == 6 and h < 22:            # 周日开盘前
        return False
    if wd == 4 and h >= 22:           # 周五收盘后
        return False
    return True


def _in_maintenance_band(ts_ms: int) -> bool:
    h = datetime.fromtimestamp(ts_ms / 1000, tz=UTC).hour
    return h in (21, 22)


def month_qa(df: pl.DataFrame, symbol: str, year: int, month: int,
             price_sane: tuple[float, float] = (100.0, 10_000.0)) -> MonthQA:
    if df.height == 0:
        return MonthQA(symbol, year, month, 0, True, 0.0, 0, 0.0, [],
                       None, None, 0, None, None, None)

    ts = df["ts_utc_ms"]
    monotonic = bool((ts.diff().drop_nulls() >= 0).all())

    spread = (df["ask"] - df["bid"])
    n_neg = int((spread < 0).sum())
    mid = ((df["bid"] + df["ask"]) / 2)

    # —— 缺口检测：相邻 tick 间隔 > 阈值，且区间起点处于近似开放时段、不在维护宽容带 ——
    prev = ts.shift(1)
    gap_df = (
        df.with_columns(prev_ts=prev)
        .filter((pl.col("ts_utc_ms") - pl.col("prev_ts")) > GAP_THRESHOLD_MS)
        .select("prev_ts", "ts_utc_ms")
    )
    gaps: list[tuple[str, str]] = []
    gap_ms_total = 0
    for start, end in gap_df.iter_rows():
        if not _is_open_approx(start) or _in_maintenance_band(start):
            continue
        gaps.append((
            datetime.fromtimestamp(start / 1000, tz=UTC).isoformat(),
            datetime.fromtimestamp(end / 1000, tz=UTC).isoformat(),
        ))
        gap_ms_total += end - start

    # —— 覆盖率：开放分钟中有 tick 的比例 ——
    minute = (ts // 60_000).unique()
    open_minutes_with_ticks = sum(1 for m in minute.to_list() if _is_open_approx(m * 60_000))
    total_open_minutes = _count_open_minutes(year, month)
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


def _count_open_minutes(year: int, month: int) -> int:
    from calendar import monthrange
    n_days = monthrange(year, month)[1]
    total = 0
    for d in range(1, n_days + 1):
        for h in range(24):
            base = int(datetime(year, month, d, h, tzinfo=UTC).timestamp() * 1000)
            if _is_open_approx(base) and not _in_maintenance_band(base):
                total += 60
    return total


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
