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

VECTORIZED_VERSION = "vec-1.2.0"   # 1.2.0: 逐腿 ceil、Signal 数值校验、整数域作差

ExitReason = Literal["sl", "tp", "timeout", "end_of_data"]


@dataclass(frozen=True)
class Signal:
    bar_idx: int              # 信号产生的 bar（决策 bar）；入场在 bar_idx+1 开盘
    direction: int            # +1/-1
    sl_price: float
    tp_price: float | None

    def __post_init__(self) -> None:
        import math
        if self.direction not in (1, -1):
            raise ValueError(f"direction 必须 ±1: {self.direction}")
        if self.bar_idx < 0:
            raise ValueError(f"bar_idx 不得为负: {self.bar_idx}")
        # NaN SL 会让所有触发比较为假：亏损单变 timeout（Codex 五审）
        if not (math.isfinite(self.sl_price) and self.sl_price > 0):
            raise ValueError(f"sl_price 必须为正有限数: {self.sl_price!r}")
        if self.tp_price is not None and not (
                math.isfinite(self.tp_price) and self.tp_price > 0):
            raise ValueError(f"tp_price 必须为正有限数或 None: {self.tp_price!r}")


@dataclass(frozen=True)
class SignalOutcome:
    signal: Signal
    entry_price: float | None     # None = 无下一根 bar，未入场
    exit_price: float | None
    exit_reason: ExitReason | None
    holding_bars: int
    pnl_ticks: int                # 方向化价差（未计佣金/swap；筛选层口径）


def roundturn_cost_ticks(cost: "CostConfig", tick_value: float,
                         sigma_ticks_upper: float) -> int:
    """从 CostConfig 换算筛选层的悲观往返成本上界（tick 数，向上取整）：
    双侧佣金折 tick + 入场市价滑点 + 出场取 max(market, stop) 滑点——
    timeout 出场是市价单，固定 market+stop 会低估 market>stop 的配置
    （Codex 四审 2026-07-25）。σ 必须为非负上界。"""
    import math
    if not (math.isfinite(sigma_ticks_upper) and sigma_ticks_upper >= 0):
        raise ValueError(f"sigma_ticks_upper 必须为非负有限数: {sigma_ticks_upper!r}")
    commission_ticks = 2.0 * cost.commission_per_side_usd_per_lot / tick_value
    k_in = cost.slippage_k["market"]
    k_out = max(cost.slippage_k["market"], cost.slippage_k["stop"])
    # 逐腿 ceil——事件引擎对每次成交各自 ceil(k×σ)，合并后 ceil 一次会
    # 低估（k=.1/.1, σ=1：合并=1，真实两腿=2；Codex 五审 2026-07-25）
    return (math.ceil(commission_ticks)
            + math.ceil(k_in * sigma_ticks_upper)
            + math.ceil(k_out * sigma_ticks_upper))


def simulate_signals(bars: Sequence[Bar], signals: Sequence[Signal],
                     tick_size: float, spread_ticks_pessimistic: int,
                     max_hold_bars: int, *,
                     cost_ticks_roundturn: int,
                     holding_cost_ticks_per_bar: float) -> list[SignalOutcome]:
    """成本参数**必填**（显式 0 也要写出来——默认零成本会静默放进假阳性，
    Codex 三审 2026-07-25）：cost_ticks_roundturn = 往返成本上界（可用
    roundturn_cost_ticks 从 CostConfig 换算）；holding_cost_ticks_per_bar =
    持有成本线性上界（swap 折算）。成本一律向上取整（悲观）。"""
    import math
    if tick_size <= 0:
        raise ValueError(f"tick_size 必须为正: {tick_size}")
    if spread_ticks_pessimistic < 0 or cost_ticks_roundturn < 0 \
            or holding_cost_ticks_per_bar < 0:
        raise ValueError("成本参数不得为负（负成本 = 价格改善作弊路径）")
    if max_hold_bars < 1:
        raise ValueError("max_hold_bars 必须 ≥ 1")
    out = []
    for sig in signals:                     # 数值校验在 Signal 构造时完成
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

        # 整数量化域相减：先各自量化到 tick 再作差——浮点差值直接除
        # tick_size 会把 ±0.5 tick 的价差因二进制噪声舍成 0
        # （Codex 四审 2026-07-25）
        from engine.backtest.quant import round_half_away
        gross = sig.direction * (round_half_away(exit_price / tick_size)
                                 - round_half_away(entry / tick_size))
        pnl_ticks = gross - cost_ticks_roundturn \
            - math.ceil(holding_cost_ticks_per_bar * held)   # 持有成本悲观向上
        out.append(SignalOutcome(sig, entry, exit_price, reason, held, pnl_ticks))
    return out
