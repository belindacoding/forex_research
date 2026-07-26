"""Strategy 协议与 BarContext（PROJECT_SPEC.md §7.2）。

策略是纯函数式的：on_bar(ctx, state) -> (intents, new_state)。禁止访问
全局状态、时钟、文件、网络——ctx 里给什么才能用什么：

- hist：有界只读，物理上只含已收盘 bar（未收盘 bar 不在视图里）
- session：M2 时钟层的 SessionFlags（布尔 + 分钟数，无任何时刻字段）
- events：{event_id: 距下次发生分钟数}（未核实事件不可见）
- 时间只有 ts_utc_ms——裸的 server hour 在类型上就拿不到
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence

from engine.backtest.intents import Intent
from engine.clock.sessions import SessionFlags


@dataclass(frozen=True)
class Bar:
    """一根已收盘 bar。OHLC 取 Bid（MT5 口径）；ask_close 供点差参考。"""
    ts_open_ms: int
    ts_close_ms: int          # 收盘边界（开区间右端；bar 覆盖 [open, close)）
    open: float
    high: float
    low: float
    close: float
    ask_close: float
    n_ticks: int


class HistoryView:
    """有界只读历史：hist[0]=当前已收盘 bar，hist[1]=前一根……
    视图内物理上不存在未来行情（未收盘 bar 不进来）。"""

    def __init__(self, maxlen: int) -> None:
        self._bars: list[Bar] = []
        self._maxlen = maxlen

    def _append(self, bar: Bar) -> None:          # 仅引擎调用
        self._bars.append(bar)
        if len(self._bars) > self._maxlen:
            del self._bars[0]

    def __len__(self) -> int:
        return len(self._bars)

    def __getitem__(self, i: int) -> Bar:
        if i < 0:
            raise IndexError("HistoryView 只接受非负索引（0=当前已收盘 bar）")
        return self._bars[-1 - i]


@dataclass(frozen=True)
class PositionSnapshot:
    tag: str
    direction: int
    volume_steps: int
    open_price_ticks: int
    sl_price_ticks: int | None
    tp_price_ticks: int | None
    unrealized_micro_usd: int
    swap_accrued_micro_usd: int


@dataclass(frozen=True)
class AccountSnapshot:
    balance_micro_usd: int      # 初始资金 + 已实现净盈亏
    equity_micro_usd: int       # balance + 浮动盈亏（v1 未含未平仓 swap 计提，M4 收紧）
    free_margin_micro_usd: int


@dataclass(frozen=True)
class BarContext:
    symbol: str
    ts_utc_ms: int              # 已收盘 bar 的收盘时刻
    hist: HistoryView
    positions: tuple[PositionSnapshot, ...]
    account: AccountSnapshot
    session: SessionFlags
    events: Mapping[str, float]
    # M5：宏观特征（runner 从 raw 按 available_at ≤ bar_ts 统一重建，
    # §7.4）。策略只能看到发布时点之前已可得的值——修订值不可见；
    # 特征尚无可得值时键不存在
    features: Mapping[str, float] = field(default_factory=dict)


class Strategy(Protocol):
    params: Mapping[str, Any]
    declared_state: Mapping[str, Any]

    def on_bar(self, ctx: BarContext, state: dict) -> tuple[Sequence[Intent], dict]:
        ...
