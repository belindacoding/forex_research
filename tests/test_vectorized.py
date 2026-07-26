"""M3 S3 向量化筛选层测试——含验收金测试：SL/TP 同 bar 悲观处理（§7.3.3）。"""

from engine.backtest.strategy import Bar
from engine.backtest.vectorized import Signal, simulate_signals

TS = 0.01  # tick_size


def _bar(i: int, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(ts_open_ms=i * 60_000, ts_close_ms=(i + 1) * 60_000,
               open=o, high=h, low=l, close=c, ask_close=c + 0.05, n_ticks=10)


def _run(bars, sig, spread=5, max_hold=100, cost=0, hold_cost=0.0):
    # 成本参数必填：单测显式给 0（生产侧用 roundturn_cost_ticks 换算上界）
    return simulate_signals(bars, [sig], TS, spread, max_hold,
                            cost_ticks_roundturn=cost,
                            holding_cost_ticks_per_bar=hold_cost)[0]


def test_same_bar_sl_and_tp_pessimistic_sl():
    """同一根 bar 内 SL 与 TP 均被触及 → 按 SL 成交（M3 验收金测试）。"""
    bars = [
        _bar(0, 2000.0, 2000.5, 1999.8, 2000.2),          # 信号 bar
        _bar(1, 2000.2, 2002.0, 1998.0, 2001.0),          # 高触 TP、低触 SL
    ]
    sig = Signal(bar_idx=0, direction=1, sl_price=1999.0, tp_price=2001.5)
    r = _run(bars, sig)
    assert r.exit_reason == "sl"
    assert r.exit_price == 1999.0                          # 开盘未穿越 → 按 SL 价
    assert r.holding_bars == 1


def test_gap_open_through_sl_fills_at_open():
    bars = [
        _bar(0, 2000.0, 2000.5, 1999.8, 2000.2),
        _bar(1, 1997.0, 1998.0, 1996.5, 1997.5),          # 开盘即低于 SL
    ]
    sig = Signal(bar_idx=0, direction=1, sl_price=1999.0, tp_price=None)
    r = _run(bars, sig)
    assert r.exit_reason == "sl"
    assert r.exit_price == 1997.0                          # gap：按开盘，非 SL 价


def test_tp_fills_at_limit_price_only():
    bars = [
        _bar(0, 2000.0, 2000.5, 1999.8, 2000.2),
        _bar(1, 2000.2, 2003.0, 2000.1, 2002.5),          # 高远超 TP
    ]
    sig = Signal(bar_idx=0, direction=1, sl_price=1999.0, tp_price=2001.0)
    r = _run(bars, sig)
    assert r.exit_reason == "tp"
    assert r.exit_price == 2001.0                          # limit 只按 limit 价


def test_entry_next_bar_open_with_pessimistic_spread():
    bars = [
        _bar(0, 2000.0, 2000.5, 1999.8, 2000.2),
        _bar(1, 2000.2, 2000.6, 2000.0, 2000.4),
        _bar(2, 2000.4, 2000.8, 2000.2, 2000.6),
    ]
    sig = Signal(bar_idx=0, direction=1, sl_price=1999.0, tp_price=None)
    r = _run(bars, sig, spread=5, max_hold=2)
    assert r.entry_price == 2000.2 + 5 * TS                # 下一根开盘 Bid + 悲观点差
    assert r.exit_reason == "timeout"
    assert r.exit_price == 2000.6                          # 多头超时按 Bid 收盘
    # pnl = (2000.6 − 2000.25)/0.01 = +35 ticks
    assert r.pnl_ticks == 35


def test_signal_on_last_bar_not_entered():
    bars = [_bar(0, 2000.0, 2000.5, 1999.8, 2000.2)]
    r = _run(bars, Signal(bar_idx=0, direction=1, sl_price=1999.0, tp_price=None))
    assert r.entry_price is None and r.exit_reason is None


def test_pessimistic_costs_subtracted_and_validation():
    import pytest
    from engine.backtest.vectorized import roundturn_cost_ticks
    from engine.cost import CostConfig
    bars = [
        _bar(0, 2000.0, 2000.5, 1999.8, 2000.2),
        _bar(1, 2000.2, 2000.6, 2000.0, 2000.4),
        _bar(2, 2000.4, 2000.8, 2000.2, 2000.6),
    ]
    sig = Signal(bar_idx=0, direction=1, sl_price=1999.0, tp_price=None)
    r = _run(bars, sig, max_hold=2, cost=10, hold_cost=1.5)
    # 毛利 35 ticks − 往返 10 − 持有 ceil(1.5×2)=3 → 22
    assert r.pnl_ticks == 22
    # 持有成本悲观向上取整：0.5×1 bar 扣 1 tick，不是 0
    r2 = _run(bars, Signal(0, 1, 1999.0, 2000.5), max_hold=2,
              cost=0, hold_cost=0.5)
    assert r2.exit_reason == "tp" and r2.holding_bars == 1
    gross = round((2000.5 - (2000.2 + 5 * TS)) / TS)
    assert r2.pnl_ticks == gross - 1
    # CostConfig → 悲观往返上界换算（向上取整）
    cc = CostConfig(commission_per_side_usd_per_lot=3.5,
                    slippage_k={"market": 0.5, "stop": 1.0})
    assert roundturn_cost_ticks(cc, tick_value=1.0, sigma_ticks_upper=10.0) == 22
    with pytest.raises(ValueError, match="不得为负"):
        _run(bars, sig, spread=-1)
    with pytest.raises(ValueError, match="max_hold_bars"):
        _run(bars, sig, max_hold=0)
    with pytest.raises(ValueError, match="tick_size"):
        simulate_signals(bars, [sig], -0.01, 5, 2,
                         cost_ticks_roundturn=0, holding_cost_ticks_per_bar=0.0)
    with pytest.raises(ValueError, match="bar_idx"):
        _run(bars, Signal(-1, 1, 1999.0, None))


def test_per_leg_ceil_and_nan_signal():
    """逐腿 ceil：k=.1/.1、σ=1 → 1+1=2（合并 ceil 会得 1，低估）；
    NaN SL 在 Signal 构造时拒绝（会把亏损单变 timeout）。"""
    import pytest
    from engine.backtest.vectorized import roundturn_cost_ticks
    from engine.cost import CostConfig
    cc = CostConfig(0.0, {"market": 0.1, "stop": 0.1})
    assert roundturn_cost_ticks(cc, 1.0, 1.0) == 2
    with pytest.raises(ValueError, match="非负有限数"):
        roundturn_cost_ticks(cc, 1.0, -1.0)
    with pytest.raises(ValueError, match="sl_price"):
        Signal(0, 1, float("nan"), None)
