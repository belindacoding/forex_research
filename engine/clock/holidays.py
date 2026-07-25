"""美国假日日历（CME 贵金属口径，先覆盖全闭市与提前收市的主要日期）。

口径说明（与 data/curated 真实 tick 对照校准，2026-07 完成）：

- 全闭市（当日 00:00–18:00 ET 无交易，18:00 ET 恢复；若次日为周末则不恢复）：
  元旦、Good Friday、圣诞。周六不补假；周日补下周一；圣诞落周六补前一个周五
  （2021-12-24 tick 数据为零，已验证）。
- 提前收市（约 13:00 ET 收，18:00 ET 恢复）：MLK、总统日、阵亡将士纪念日、
  Juneteenth（CME 自 2022 年起）、独立日、劳动节、感恩节。
  实测 Dukascopy feed 在这些日子的停摆时刻在 13:00–15:00 ET 间浮动，
  取最早观测值 13:00 作为日历收盘——把午后判为闭市只会忽略多余 tick，
  不会制造缺口误报；反向（判开实闭）才会。
- 提前收市（约 13:45 ET）：感恩节次日、平安夜（工作日时；实测 2012–2025
  停摆时刻稳定在 13:44–13:45 ET）。

已知近似（记录在案，不视为 bug）：
- Dukascopy 是 OTC 现货金，美国假日午后 LP 报价的确切停止时刻逐年浮动；
- CME 官方假日表偶有一次性调整（如 Good Friday 遇 NFP 的缩短时段），未覆盖。
"""

from __future__ import annotations

from datetime import date, time, timedelta
from functools import cache

EARLY_CLOSE_US = time(13, 0)     # 13:00 ET（六大美国假日，取最早观测）
EARLY_CLOSE_EVE = time(13, 45)   # 13:45 ET（感恩节次日、平安夜）

JUNETEENTH_FIRST_YEAR = 2022     # CME 自 2022 年起观察 Juneteenth


def easter_sunday(year: int) -> date:
    """复活节（Anonymous Gregorian algorithm）。"""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (n - 1))


def last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    d = nxt - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed_full_close(d: date) -> date | None:
    """固定日期全闭市假日的补假：周日→下周一；周六→不补（元旦）；None=当日即工作日。"""
    if d.weekday() == 6:
        return d + timedelta(days=1)
    if d.weekday() == 5:
        return None
    return d


@cache
def us_metal_holidays(year: int) -> tuple[frozenset[date], dict[date, time]]:
    """返回 (full_close_dates, {early_close_date: close_time_et})。"""
    full: set[date] = set()
    early: dict[date, time] = {}

    # —— 全闭市 ——
    new_year = _observed_full_close(date(year, 1, 1))
    if new_year:
        full.add(new_year)
    full.add(easter_sunday(year) - timedelta(days=2))          # Good Friday

    xmas = date(year, 12, 25)
    if xmas.weekday() == 5:                                    # 落周六 → 补前一个周五
        full.add(xmas - timedelta(days=1))                     # （2021 tick 数据已验证）
    else:
        obs = _observed_full_close(xmas)
        if obs:
            full.add(obs)

    # —— 提前收市（13:00 ET）——
    early[nth_weekday(year, 1, 0, 3)] = EARLY_CLOSE_US         # MLK
    early[nth_weekday(year, 2, 0, 3)] = EARLY_CLOSE_US         # Presidents Day
    early[last_weekday(year, 5, 0)] = EARLY_CLOSE_US           # Memorial Day
    if year >= JUNETEENTH_FIRST_YEAR:
        j = date(year, 6, 19)
        obs = j - timedelta(days=1) if j.weekday() == 5 else _observed_full_close(j)
        if obs:
            early[obs] = EARLY_CLOSE_US                        # Juneteenth
    j4 = date(year, 7, 4)
    obs = j4 - timedelta(days=1) if j4.weekday() == 5 else _observed_full_close(j4)
    if obs:
        early[obs] = EARLY_CLOSE_US                            # Independence Day
    early[nth_weekday(year, 9, 0, 1)] = EARLY_CLOSE_US         # Labor Day
    thanksgiving = nth_weekday(year, 11, 3, 4)
    early[thanksgiving] = EARLY_CLOSE_US

    # —— 提前收市（13:45 ET）——
    early[thanksgiving + timedelta(days=1)] = EARLY_CLOSE_EVE  # 感恩节次日
    xmas_eve = date(year, 12, 24)
    if xmas_eve.weekday() < 5 and xmas_eve not in full:
        early[xmas_eve] = EARLY_CLOSE_EVE                      # 平安夜

    early = {d: t for d, t in early.items() if d not in full and d.weekday() < 5}
    return frozenset(full), early
