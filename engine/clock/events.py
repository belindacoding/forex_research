"""结构性事件日历（PROJECT_SPEC.md §7.9）。

从 symbols/<SYM>.yaml 的 structural_events 生成。策略侧只允许用
minutes_to_event()——返回分钟数，不返回任何时刻，裸的 server hour
在接口设计上拿不到。

事件按其 schedule 声明的市场时区墙上时间发生（如 "15:00 Europe/London"），
只落在该时区的工作日（周一至周五）；UTC 映射经 tz database，随该市场
自己的 DST 规则漂移——这正是美欧 DST 错位窗口的正确性来源。

已知近似：暂未叠加各市场本地假日（如英国银行假日的 LBMA 停拍），
后续接宏观事件日历时收紧。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from zoneinfo import ZoneInfo

from engine.clock.timebase import next_weekday_occurrence, parse_wall_tz, utc_ms_to_dt


@dataclass(frozen=True)
class EventSpec:
    event_id: str
    wall: time
    tz: ZoneInfo
    kind: str


class EventCalendar:
    def __init__(self, specs: list[EventSpec]) -> None:
        self._specs = {s.event_id: s for s in specs}
        if len(self._specs) != len(specs):
            raise ValueError("event id 重复")

    @classmethod
    def from_config(cls, structural_events: list[dict]) -> "EventCalendar":
        """symbols/<SYM>.yaml 的 structural_events 列表 → EventCalendar。"""
        specs = []
        for e in structural_events:
            wall, tz = parse_wall_tz(e["schedule"])
            specs.append(EventSpec(event_id=e["id"], wall=wall, tz=tz,
                                   kind=e.get("kind", "")))
        return cls(specs)

    @property
    def event_ids(self) -> tuple[str, ...]:
        return tuple(self._specs)

    def minutes_to_event(self, ts_utc_ms: int, event_id: str) -> float:
        """距事件下一次发生的分钟数（≥0；恰在事件时刻时为 0）。"""
        spec = self._specs.get(event_id)
        if spec is None:
            raise KeyError(f"未知事件 id: {event_id!r}（可用: {list(self._specs)}）")
        ts = utc_ms_to_dt(ts_utc_ms)
        nxt = next_weekday_occurrence(ts, spec.wall, spec.tz)
        return (nxt - ts).total_seconds() / 60

    def flags(self, ts_utc_ms: int) -> dict[str, float]:
        """全部事件的 {event_id: 距下次发生分钟数}（BarContext.events 的原料）。"""
        return {eid: self.minutes_to_event(ts_utc_ms, eid) for eid in self._specs}
