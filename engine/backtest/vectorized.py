"""S3 向量化筛选层（PROJECT_SPEC.md §7.3.3 bar 级语义 + 悲观成本上界）。

用途：S2/S3 阶段对大量参数变体做快速筛选。bar 级精度低于 tick 级引擎，
因此所有歧义一律取悲观侧：

- 入场：信号 bar 的**下一根** bar 开盘（§7.3.1 同构），买入价 =
  open_bid + spread_ticks_pessimistic（点差悲观上界，进 config）
- SL/TP 同 bar 均被触及 → **按 SL 成交**（§7.3.3 bar 级规则）
- SL 按 gap 悲观：开盘即穿越 SL 时按开盘价成交，不是 SL 价（§7.3.4）
- TP 只按 limit 价成交
- 超过 max_hold_bars 未触发 → 按该 bar 收盘平仓（Bid）

通过筛选的候选必须回到 tick 级引擎复核，本层结论不允许直接进入 S4+。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Sequence

from engine.backtest.strategy import Bar

VECTORIZED_VERSION = "vec-1.1.0"   # 1.1.0: 悲观成本上界参数 + 输入校验

ExitReason = Literal["sl", "tp", "timeout", "end_of_data"]


@dataclass(frozen=True)
class Signal:
    bar_idx: int              # 信号产生的 bar（决策 bar）；入场在 bar_idx+1 开盘
    direction: int            # +1/-1
    sl_price: float
    tp_price: float | None


@dataclass(frozen=True)
class SignalOutcome:
    signal: Signal
    entry_price: float | None     # None = 无下一根 bar，未入场
    exit_price: float | None
    exit_reason: ExitReason | None
    holding_bars: int
    pnl_ticks: int                # 方向化价差（未计佣金/swap；筛选层口径）


def simulate_signals(bars: Sequence[Bar], signals: Sequence[Signal],
                     tick_size: float, spread_ticks_pessimistic: int,
                     max_hold_bars: int,
                     cost_ticks_roundturn: int = 0,
                     holding_cost_ticks_per_bar: float = 0.0) -> list[SignalOutcome]:
    """cost_ticks_roundturn：每笔往返的悲观成本上界（佣金+滑点折算成 tick，
    调用方按 registry/CostConfig 换算）；holding_cost_ticks_per_bar：持有
    成本线性上界（swap 折算）。两者从 pnl_ticks 中扣除——筛选层必须带
    悲观成本，零成本筛选会放进大量假阳性（Codex 审查 2026-07-25）。"""
    if spread_ticks_pessimistic < 0 or cost_ticks_roundturn < 0 \
            or holding_cost_ticks_per_bar < 0:
        raise ValueError("成本参数不得为负（负成本 = 价格改善作弊路径）")
    if max_hold_bars < 1:
        raise ValueError("max_hold_bars 必须 ≥ 1")
    out = []
    for sig in signals:
        if sig.direction not in (1, -1):
            raise ValueError(f"direction 必须 ±1: {sig.direction}")
        if sig.bar_idx < 0:
            raise ValueError(f"bar_idx 不得为负: {sig.bar_idx}")
        entry_idx = sig.bar_idx + 1
        if entry_idx >= len(bars):
            out.append(SignalOutcome(sig, None, None, None, 0, 0))
            continue
        spread = spread_ticks_pessimistic * tick_size
        # bars 的 OHLC 是 Bid；买按 Ask ≈ Bid + 悲观点差
        entry = bars[entry_idx].open + (spread if sig.direction > 0 else 0.0)

        exit_price: float | None = None
        reason: ExitReason | None = None
        held = 0
        for i in range(entry_idx, min(entry_idx + max_hold_bars, len(bars))):
            b = bars[i]
            held = i - entry_idx + 1
            if sig.direction > 0:
                # 触发判定用 Bid（多头平仓侧）
                sl_hit = b.low <= sig.sl_price
                tp_hit = sig.tp_price is not None and b.high >= sig.tp_price
                if sl_hit:                                    # 同 bar 双触 → SL（悲观）
                    exit_price = min(b.open, sig.sl_price)    # 开盘 gap 穿越按开盘
                    reason = "sl"
                    break
                if tp_hit:
                    exit_price = sig.tp_price                 # limit 只按 limit 价
                    reason = "tp"
                    break
            else:
                # 空头触发判定用 Ask ≈ Bid + 悲观点差
                sl_hit = b.high + spread >= sig.sl_price
                tp_hit = sig.tp_price is not None and b.low + spread <= sig.tp_price
                if sl_hit:
                    exit_price = max(b.open + spread, sig.sl_price)
                    reason = "sl"
                    break
                if tp_hit:
                    exit_price = sig.tp_price
                    reason = "tp"
                    break
        if reason is None:
            last = min(entry_idx + max_hold_bars, len(bars)) - 1
            held = last - entry_idx + 1
            exit_price = bars[last].close if sig.direction > 0 else bars[last].close + spread
            reason = "timeout" if entry_idx + max_hold_bars <= len(bars) else "end_of_data"

        gross = round(sig.direction * (exit_price - entry) / tick_size)
        pnl_ticks = gross - cost_ticks_roundturn \
            - round(holding_cost_ticks_per_bar * held)
        out.append(SignalOutcome(sig, entry, exit_price, reason, held, pnl_ticks))
    return out
