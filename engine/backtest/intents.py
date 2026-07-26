"""Strategy Intent 与决策/成交记录（PROJECT_SPEC.md §7.2、§7.3.9）。

Intent 用 R 计量，不用手数——手数换算、取整与拒单全部在引擎侧，
策略无法通过放大仓位"改善"指标。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Union


@dataclass(frozen=True)
class Open:
    direction: Literal[1, -1]
    size_r: float
    sl_price: float
    tp_price: float | None
    tag: str

    def __post_init__(self) -> None:
        # Literal 无运行时约束——策略侧传 direction=2 会把 PnL 直接放大，
        # 必须在构造时拒绝（Codex 审查 2026-07-25）
        if self.direction not in (1, -1):
            raise ValueError(f"direction 必须为 +1/-1: {self.direction!r}")
        if not (math.isfinite(self.size_r) and self.size_r > 0):
            raise ValueError(f"size_r 必须为正有限数: {self.size_r!r}")
        if not (math.isfinite(self.sl_price) and self.sl_price > 0):
            raise ValueError(f"sl_price 必须为正有限数: {self.sl_price!r}")
        if self.tp_price is not None and not (
                math.isfinite(self.tp_price) and self.tp_price > 0):
            raise ValueError(f"tp_price 必须为正有限数或 None: {self.tp_price!r}")
        if not self.tag:
            raise ValueError("tag 不得为空")


@dataclass(frozen=True)
class Close:
    tag: str
    fraction: float = 1.0

    def __post_init__(self) -> None:
        if not (math.isfinite(self.fraction) and 0.0 < self.fraction <= 1.0):
            raise ValueError(f"fraction 必须在 (0, 1]: {self.fraction!r}")


@dataclass(frozen=True)
class Modify:
    tag: str
    sl_price: float | None
    tp_price: float | None

    def __post_init__(self) -> None:
        for name in ("sl_price", "tp_price"):
            v = getattr(self, name)
            if v is not None and not (math.isfinite(v) and v > 0):
                raise ValueError(f"{name} 必须为正有限数或 None: {v!r}")


Intent = Union[Open, Close, Modify]


@dataclass(frozen=True)
class Decision:
    """决策序列一行（整数量化域）。被拒的 Intent 也是决策序列的一部分，
    参与 parity 比对（§7.3.6）。"""
    ts_utc_ms: int
    seq: int
    action: Literal["open", "close", "modify", "reject"]
    tag: str
    direction: int                # +1/-1；不适用时 0
    size_r_micro: int
    sl_price_ticks: int | None
    tp_price_ticks: int | None
    reject_reason: str | None = None


@dataclass(frozen=True)
class TradeRecord:
    """已平仓交易一行（整数量化域）。pnl_micro_usd 为纯价格盈亏；
    commission/swap 单列（与 MT5 报告口径一致），净盈亏 = pnl − commission + swap。"""
    open_ts_utc_ms: int
    close_ts_utc_ms: int
    tag: str
    direction: int
    volume_steps: int
    open_price_ticks: int
    close_price_ticks: int
    sl_price_ticks: int | None
    tp_price_ticks: int | None
    commission_micro_usd: int
    swap_micro_usd: int
    pnl_micro_usd: int
