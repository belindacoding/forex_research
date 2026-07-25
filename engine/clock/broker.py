"""broker server 时区换算（引擎内部专用，不进入策略上下文）。

PROJECT_SPEC.md §7.9：broker server tz 只能来自配置声明，**不得推断**。
用途限于 MT5 parity（报告解析、custom symbol 对齐）与数据对齐；
策略侧只见 SessionFlags / 事件分钟数，永远接触不到 server time。

FTMO 等常见 MT5 broker 的 server time 是"GMT+2/+3 且跟随美国 DST"，
这不是任何 IANA 时区——它等价于 America/New_York + 7 小时（收盘对齐
17:00 ET）。因此配置支持两种声明方式：

    BrokerClock(tz_name="Europe/Helsinki")          # 真实 IANA 时区
    BrokerClock(ny_offset_hours=7)                  # NY+7（美式 DST 切换）

两者必须显式二选一；不提供任何"从数据猜时区"的入口。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from engine.clock.timebase import dt_to_utc_ms, utc_ms_to_dt

_NY = ZoneInfo("America/New_York")


class BrokerClock:
    def __init__(self, tz_name: str | None = None,
                 ny_offset_hours: int | None = None) -> None:
        if (tz_name is None) == (ny_offset_hours is None):
            raise ValueError("必须且只能声明 tz_name 或 ny_offset_hours 之一（不得推断）")
        self._tz = ZoneInfo(tz_name) if tz_name else None
        self._ny_offset = timedelta(hours=ny_offset_hours) if ny_offset_hours is not None else None

    def server_naive_to_utc_ms(self, server_dt_naive: datetime,
                               fold: int = 0) -> int:
        """MT5 报告里的 naive server 时间 → UTC epoch ms。

        DST 回拨小时内的 naive server 时间**本质上有歧义**（同一墙上时刻
        对应两个 UTC 瞬间）。fold=0 取第一次出现（夏令时侧），fold=1 取
        第二次。解析 MT5 报告时应先用 server_naive_is_ambiguous() 检测，
        歧义时刻由调用方按成交序列单调性消歧——不要静默取默认值。
        """
        if server_dt_naive.tzinfo is not None:
            raise ValueError("server 时间应为 naive（MT5 报告原样），不要预先附加时区")
        if self._tz is not None:
            return dt_to_utc_ms(server_dt_naive.replace(tzinfo=self._tz, fold=fold))
        ny_wall = server_dt_naive - self._ny_offset
        return dt_to_utc_ms(ny_wall.replace(tzinfo=_NY, fold=fold))

    def server_naive_is_ambiguous(self, server_dt_naive: datetime) -> bool:
        """该 naive server 时刻是否落在 DST 回拨的重复小时内。"""
        return (self.server_naive_to_utc_ms(server_dt_naive, fold=0)
                != self.server_naive_to_utc_ms(server_dt_naive, fold=1))

    def utc_ms_to_server_naive(self, ts_utc_ms: int) -> datetime:
        """UTC epoch ms → naive server 时间（写 MT5 config / 对账用）。"""
        ts = utc_ms_to_dt(ts_utc_ms)
        if self._tz is not None:
            return ts.astimezone(self._tz).replace(tzinfo=None)
        return (ts.astimezone(_NY) + self._ny_offset).replace(tzinfo=None)
