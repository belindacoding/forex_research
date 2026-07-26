"""时间基元（PROJECT_SPEC.md §7.9）。

铁律：所有时间戳先转 UTC，再转市场时区，全部经 tz database（zoneinfo）。
本模块是 engine/clock 其余部分的唯一时间换算入口——
不允许在别处手写 UTC 偏移或 DST 规则。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def utc_ms_to_dt(ts_utc_ms: int) -> datetime:
    """epoch ms → tz-aware UTC datetime。"""
    return datetime.fromtimestamp(ts_utc_ms / 1000, tz=UTC)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def dt_to_utc_ms(dt: datetime) -> int:
    if dt.tzinfo is None:
        raise ValueError(f"拒绝 naive datetime: {dt!r}（必须 tz-aware）")
    # 不走 float timestamp()：epoch ms 量级下 double 会丢失毫秒精度
    return (dt - _EPOCH) // timedelta(milliseconds=1)


def parse_hhmm(s: str) -> time:
    """'15:00' 或 '13:29:00' → time。"""
    parts = [int(p) for p in s.strip().split(":")]
    if len(parts) == 2:
        return time(parts[0], parts[1])
    if len(parts) == 3:
        return time(parts[0], parts[1], parts[2])
    raise ValueError(f"无法解析时刻: {s!r}")


def parse_wall_tz(s: str) -> tuple[time, ZoneInfo]:
    """'15:00 Europe/London' → (time(15,0), ZoneInfo)。"""
    wall, _, tzname = s.strip().partition(" ")
    if not tzname:
        raise ValueError(f"schedule 必须带 tz database 时区名: {s!r}")
    return parse_hhmm(wall), ZoneInfo(tzname.strip())


def parse_window_tz(s: str) -> tuple[time, time, ZoneInfo]:
    """'17:00-18:00 America/New_York' → (t0, t1, ZoneInfo)。"""
    window, _, tzname = s.strip().partition(" ")
    if not tzname:
        raise ValueError(f"window 必须带 tz database 时区名: {s!r}")
    a, _, b = window.partition("-")
    return parse_hhmm(a), parse_hhmm(b), ZoneInfo(tzname.strip())


def wall_to_utc(d: date, wall: time, tz: ZoneInfo) -> datetime:
    """市场时区某日的墙上时刻 → UTC instant（DST 由 zoneinfo 处理）。

    注意：交易日历用到的墙上时刻（整点/半点的开收盘）不会落在 DST
    跳变缺口（当地 01:00–03:00）内，fold 歧义在此场景不出现。
    """
    return datetime.combine(d, wall, tzinfo=tz).astimezone(UTC)


def next_weekday_occurrence(ts_utc: datetime, wall: time, tz: ZoneInfo) -> datetime:
    """下一个（含当下瞬间）落在工作日（当地周一至周五）的墙上时刻，返回 UTC。"""
    local_date = ts_utc.astimezone(tz).date()
    for i in range(9):  # 最长连休（周末+假日）内必有工作日
        d = local_date + timedelta(days=i)
        if d.weekday() >= 5:
            continue
        cand = wall_to_utc(d, wall, tz)
        if cand >= ts_utc:
            return cand
    raise RuntimeError("9 天内未找到工作日 occurrence（不可能）")


def prev_weekday_occurrence(ts_utc: datetime, wall: time, tz: ZoneInfo) -> datetime:
    """上一个（含当下瞬间）落在工作日的墙上时刻，返回 UTC。"""
    local_date = ts_utc.astimezone(tz).date()
    for i in range(9):
        d = local_date - timedelta(days=i)
        if d.weekday() >= 5:
            continue
        cand = wall_to_utc(d, wall, tz)
        if cand <= ts_utc:
            return cand
    raise RuntimeError("9 天内未找到工作日 occurrence（不可能）")
