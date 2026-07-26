"""市场开放/闭市判定（COMEX 锚定的 OTC 贵金属周结构）。

周结构（全部以市场时区墙上时间定义，UTC 映射随 DST 漂移由 zoneinfo 处理）：

- 周日 break_end（18:00 ET）开盘 → 周五 break_start（17:00 ET）收盘
- 周一至周四每日 break_start–break_end（17:00–18:00 ET）维护窗口
- 美国假日见 holidays.py：全闭市日 00:00–18:00 ET 无交易；
  提前收市日午后（early_close–18:00 ET）无交易
- 全闭市日若落在周一，前一个周日晚间不开盘（晚间时段属于次日交易日；
  2017-12-25 圣诞的 tick 数据已验证此行为）

判定规则（date/time 均为市场时区当地值）：

- 晚间时段 [break_end, 24:00)：开放 iff 次日是工作日且非全闭市日
- 日间时段 [00:00, 当日收盘时刻)：开放 iff 当日是工作日且非全闭市日；
  收盘时刻 = early_close（若提前收市日）否则 break_start
- [当日收盘, break_end)：闭市
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from engine.clock.holidays import us_metal_holidays
from engine.clock.timebase import dt_to_utc_ms, utc_ms_to_dt, wall_to_utc

PRECLOSE_BAND_MIN = 60  # QA 用：每个收盘/维护窗口前的流动性衰减宽容带（分钟）


class MarketHours:
    """单一市场时区 + 每日维护窗口 + 美国假日的开放判定。

    tz 与维护窗口来自 symbols/<SYM>.yaml 的 futures_anchor.maintenance_break
    （配置声明，不推断）。
    """

    def __init__(self, tz: ZoneInfo, break_start: time, break_end: time) -> None:
        if not (break_start < break_end):
            raise ValueError("维护窗口 break_start 必须早于 break_end")
        self.tz = tz
        self.break_start = break_start
        self.break_end = break_end

    # ---------- 假日 ----------

    def is_full_close(self, d: date) -> bool:
        return d in us_metal_holidays(d.year)[0]

    def early_close_time(self, d: date) -> time | None:
        return us_metal_holidays(d.year)[1].get(d)

    def day_close_time(self, d: date) -> time:
        return self.early_close_time(d) or self.break_start

    # ---------- 点查询 ----------

    def _day_session_open(self, d: date) -> bool:
        return d.weekday() < 5 and not self.is_full_close(d)

    def _evening_session_open(self, d: date) -> bool:
        nxt = d + timedelta(days=1)
        return nxt.weekday() < 5 and not self.is_full_close(nxt)

    def is_open(self, ts_utc_ms: int) -> bool:
        local = utc_ms_to_dt(ts_utc_ms).astimezone(self.tz)
        d, t = local.date(), local.time()
        if t >= self.break_end:
            return self._evening_session_open(d)
        if t < self.day_close_time(d):
            return self._day_session_open(d)
        return False

    # ---------- 区间 ----------

    @lru_cache(maxsize=4096)
    def _day_intervals_ms(self, d: date) -> tuple[tuple[int, int], ...]:
        """当地日期 d 产生的开放区间（UTC ms），未与相邻日合并。"""
        out = []
        if self._day_session_open(d):
            a = wall_to_utc(d, time(0, 0), self.tz)
            b = wall_to_utc(d, self.day_close_time(d), self.tz)
            out.append((dt_to_utc_ms(a), dt_to_utc_ms(b)))
        if self._evening_session_open(d):
            a = wall_to_utc(d, self.break_end, self.tz)
            b = wall_to_utc(d + timedelta(days=1), time(0, 0), self.tz)
            out.append((dt_to_utc_ms(a), dt_to_utc_ms(b)))
        return tuple(out)

    def _merged_intervals_ms(self, t0_ms: int, t1_ms: int) -> list[tuple[int, int]]:
        """与 [t0, t1) 相交的**完整**开放区间（跨午夜合并，不做窗口截断）——
        区间右端点保证是真实收盘时刻。"""
        d = (utc_ms_to_dt(t0_ms).astimezone(self.tz).date() - timedelta(days=1))
        end_d = utc_ms_to_dt(t1_ms).astimezone(self.tz).date() + timedelta(days=1)
        merged: list[list[int]] = []
        while d <= end_d:
            for a, b in self._day_intervals_ms(d):
                if merged and a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            d += timedelta(days=1)
        # 末区间可能恰好触及扫描边界（周中晚间时段结束于次日 00:00 并与
        # 次日日间时段相连）——继续扫描直到右端是真实收盘
        while merged and merged[-1][1] >= dt_to_utc_ms(
                wall_to_utc(end_d + timedelta(days=1), time(0, 0), self.tz)):
            end_d += timedelta(days=1)
            for a, b in self._day_intervals_ms(end_d):
                if merged and a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
        return [(a, b) for a, b in merged if b > t0_ms and a < t1_ms]

    def open_intervals_ms(self, t0_ms: int, t1_ms: int) -> list[tuple[int, int]]:
        """[t0, t1) 内的开放区间，跨午夜相邻区间已合并。"""
        return [(max(a, t0_ms), min(b, t1_ms))
                for a, b in self._merged_intervals_ms(t0_ms, t1_ms)]

    def liquid_intervals_ms(self, t0_ms: int, t1_ms: int,
                            preclose_min: int = PRECLOSE_BAND_MIN) -> list[tuple[int, int]]:
        """开放区间去掉每个收盘前 preclose_min 分钟的衰减宽容带（QA 用）。

        基于未截断的完整区间裁剪：每个完整区间的右端点都是真实收盘
        （维护窗口/提前收市/周五收盘），从右端裁 preclose_min 后再与
        查询窗口求交——完全落在宽容带内的查询窗口因此正确得到空集。
        """
        pad = preclose_min * 60_000
        out = []
        for a, b in self._merged_intervals_ms(t0_ms, t1_ms):
            a2, b2 = max(a, t0_ms), min(b - pad, t1_ms)
            if b2 > a2:
                out.append((a2, b2))
        return out

    def open_ms_between(self, t0_ms: int, t1_ms: int) -> int:
        return sum(b - a for a, b in self.open_intervals_ms(t0_ms, t1_ms))

    def liquid_ms_between(self, t0_ms: int, t1_ms: int,
                          preclose_min: int = PRECLOSE_BAND_MIN) -> int:
        return sum(b - a for a, b in self.liquid_intervals_ms(t0_ms, t1_ms, preclose_min))

    # ---------- 维护窗口（QA 交叉验证用）----------

    def break_window_utc_ms(self, d: date) -> tuple[int, int]:
        """当地日期 d 的维护窗口 [break_start, break_end) 的 UTC ms 区间。"""
        return (dt_to_utc_ms(wall_to_utc(d, self.break_start, self.tz)),
                dt_to_utc_ms(wall_to_utc(d, self.break_end, self.tz)))


class OpenMinuteIndex:
    """把一段时间的开放区间预展开成有序边界数组，供逐分钟成员查询（QA 覆盖率用）。"""

    def __init__(self, hours: MarketHours, t0_ms: int, t1_ms: int) -> None:
        self._bounds: list[int] = []
        for a, b in hours.open_intervals_ms(t0_ms, t1_ms):
            self._bounds.extend((a, b))

    def is_open(self, ts_ms: int) -> bool:
        return bisect_right(self._bounds, ts_ms) % 2 == 1
