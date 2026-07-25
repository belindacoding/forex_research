"""从 symbols/<SYM>.yaml 装配时钟层（会话日历、事件日历、市场开放判定）。"""

from __future__ import annotations

from functools import cache
from pathlib import Path

import yaml

from engine.clock.events import EventCalendar
from engine.clock.market_hours import MarketHours
from engine.clock.sessions import SessionCalendar
from engine.clock.timebase import parse_window_tz

SYMBOLS_DIR = Path(__file__).resolve().parents[2] / "symbols"


class SymbolClock:
    """一个品种的完整时钟层。"""

    def __init__(self, symbol: str, sessions: SessionCalendar,
                 events: EventCalendar, market_hours: MarketHours) -> None:
        self.symbol = symbol
        self.sessions = sessions
        self.events = events
        self.market_hours = market_hours

    @classmethod
    def from_yaml(cls, path: Path) -> "SymbolClock":
        cfg = yaml.safe_load(path.read_text())
        symbol = cfg["symbol"]
        sessions = SessionCalendar.from_config(cfg.get("sessions", []))
        events = EventCalendar.from_config(cfg.get("structural_events", []))

        anchor = cfg.get("futures_anchor") or {}
        window = anchor.get("maintenance_break")
        if not window:
            raise ValueError(
                f"{path}: futures_anchor.maintenance_break 缺失——"
                "维护窗口必须来自配置声明，不得使用内置默认值")
        b0, b1, tz = parse_window_tz(window)
        return cls(symbol, sessions, events, MarketHours(tz, b0, b1))


@cache
def load_symbol_clock(symbol: str) -> SymbolClock:
    path = SYMBOLS_DIR / f"{symbol}.yaml"
    if not path.exists():
        raise FileNotFoundError(
            f"symbols/{symbol}.yaml 不存在——时钟层配置必须显式声明，不得推断")
    return SymbolClock.from_yaml(path)
