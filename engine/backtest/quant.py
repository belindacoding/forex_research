"""整数量化域（PROJECT_SPEC.md §7.3.9）。

decisions/trades 产物中价格存 price_ticks（int64）、手数存 volume_steps
（int64）、风险存 size_r_micro（int64）、金额存 micro_usd（int64）。
parity 比对只在整数域进行，杜绝跨语言浮点差异。本模块是 float ↔ 整数域
的唯一换算入口。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

MICRO = 1_000_000
_EPS = 1e-9


def round_half_away(x: float) -> int:
    """就近取整，.5 远离零——与 MQL5 MathRound 同口径。
    Python 内建 round 是 banker's rounding（98.5→98），MQL5 是 98.5→99，
    parity 整数域两侧必须同一舍入规则（Codex 审查 2026-07-25）。"""
    return math.floor(x + 0.5) if x >= 0 else -math.floor(-x + 0.5)


@dataclass(frozen=True)
class Quantizer:
    tick_size: float
    lot_step: float

    def price_to_ticks(self, price: float) -> int:
        """价格 → tick 数（就近取整，.5 远离零；与 MQL5 MathRound 一致）。"""
        return round_half_away(price / self.tick_size)

    def ticks_to_price(self, ticks: int) -> float:
        return ticks * self.tick_size

    def normalize_price(self, price: float) -> float:
        """价格规格化到 tick_size（§7.3.5）。"""
        return self.price_to_ticks(price) * self.tick_size

    def lots_to_steps_floor(self, lots: float) -> int:
        """手数向下取整到 lot_step（§7.3.5）。_EPS 抵消 float 除法误差，
        使 0.07/0.01 这类精确商不被错误地下取整。"""
        return int(math.floor(lots / self.lot_step + _EPS))

    def steps_to_lots(self, steps: int) -> float:
        return steps * self.lot_step


def to_micro(x: float) -> int:
    """USD / R 值 → micro 整数（就近取整，.5 远离零，与价格域同口径）。"""
    return round_half_away(x * MICRO)
