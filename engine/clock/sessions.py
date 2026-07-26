"""会话日历（PROJECT_SPEC.md §7.1 sessions / §7.2 BarContext.session）。

每个时段独立布尔标志 + 距开/收分钟数。重叠时段多个标志同时为真，
**不存在"唯一当前时段"**。时段以各自市场时区的墙上时间定义（工作日生效），
UTC 映射随该时区 DST 漂移。

策略侧只见 SessionFlags——只有布尔与分钟数，没有任何时刻/小时字段，
裸的 server hour 在接口设计上拿不到。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from types import MappingProxyType
from typing import Mapping
from zoneinfo import ZoneInfo

from engine.clock.timebase import (
    next_weekday_occurrence,
    parse_hhmm,
    prev_weekday_occurrence,
    utc_ms_to_dt,
    wall_to_utc,
)


@dataclass(frozen=True)
class SessionSpec:
    session_id: str
    tz: ZoneInfo
    open_wall: time
    close_wall: time

    def __post_init__(self) -> None:
        if not (self.open_wall < self.close_wall):
            raise ValueError(
                f"session {self.session_id!r}: 暂只支持不跨午夜的时段定义 "
                f"(open={self.open_wall}, close={self.close_wall})")


@dataclass(frozen=True)
class SessionState:
    """单个时段在某一时刻的状态。active 时前两个字段有值，否则后两个有值。"""
    active: bool
    minutes_since_open: float | None = None   # active：距本次开盘
    minutes_to_close: float | None = None     # active：距本次收盘
    minutes_to_open: float | None = None      # 非 active：距下次开盘
    minutes_since_close: float | None = None  # 非 active：距上次收盘


@dataclass(frozen=True)
class SessionFlags:
    """每时段一个 SessionState；重叠时段多个 active 同时为真。"""
    states: Mapping[str, SessionState]

    def __getitem__(self, session_id: str) -> SessionState:
        return self.states[session_id]

    def active_ids(self) -> tuple[str, ...]:
        return tuple(k for k, v in self.states.items() if v.active)


class SessionCalendar:
    def __init__(self, specs: list[SessionSpec]) -> None:
        ids = [s.session_id for s in specs]
        if len(ids) != len(set(ids)):
            raise ValueError(f"session id 重复: {ids}")
        self.specs = tuple(specs)

    @classmethod
    def from_config(cls, sessions: list[dict]) -> "SessionCalendar":
        """symbols/<SYM>.yaml 的 sessions 列表 → SessionCalendar。"""
        return cls([
            SessionSpec(
                session_id=s["id"],
                tz=ZoneInfo(s["tz"]),
                open_wall=parse_hhmm(s["open"]),
                close_wall=parse_hhmm(s["close"]),
            )
            for s in sessions
        ])

    def flags(self, ts_utc_ms: int) -> SessionFlags:
        ts = utc_ms_to_dt(ts_utc_ms)
        states: dict[str, SessionState] = {}
        for spec in self.specs:
            local = ts.astimezone(spec.tz)
            d = local.date()
            active = (d.weekday() < 5
                      and spec.open_wall <= local.time() < spec.close_wall)
            if active:
                open_utc = wall_to_utc(d, spec.open_wall, spec.tz)
                close_utc = wall_to_utc(d, spec.close_wall, spec.tz)
                states[spec.session_id] = SessionState(
                    active=True,
                    minutes_since_open=(ts - open_utc).total_seconds() / 60,
                    minutes_to_close=(close_utc - ts).total_seconds() / 60,
                )
            else:
                nxt = next_weekday_occurrence(ts, spec.open_wall, spec.tz)
                prv = prev_weekday_occurrence(ts, spec.close_wall, spec.tz)
                states[spec.session_id] = SessionState(
                    active=False,
                    minutes_to_open=(nxt - ts).total_seconds() / 60,
                    minutes_since_close=(ts - prv).total_seconds() / 60,
                )
        return SessionFlags(states=MappingProxyType(states))
