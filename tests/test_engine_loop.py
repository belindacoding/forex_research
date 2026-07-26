"""M3 引擎主循环测试：bar 构建、on_bar 时点、§7.3.1 下一 tick 成交的
端到端整合、有界历史、SessionFlags/事件装配、equity 路径（手算）。"""

from datetime import UTC, datetime

import pytest

from engine.backtest import AccountConfig, Open, RiskConfig, Tick, TickExecutor
from engine.backtest.engine import BacktestEngine, BarBuilder
from engine.clock import load_symbol_clock
from engine.cost import CostConfig, CostModel
from engine.registry import SymbolSpec


def _ms(*args) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp() * 1000)


def _spec() -> SymbolSpec:
    return SymbolSpec.model_validate({
        "symbol": "TEST", "asset_class": "metal",
        "base_ccy": "XAU", "quote_ccy": "USD", "profit_ccy": "USD", "margin_ccy": "USD",
        "tick_size": 0.01, "tick_value": 1.0, "contract_size": 100,
        "min_lot": 0.01, "lot_step": 0.01, "max_lot": 100.0,
        "stops_level_points": 0, "freeze_level_points": 0,
        "filling_modes": ["IOC"], "account_margin_mode": "hedging",
        "swap": {"mode": "points", "long": -10.0, "short": 5.0,
                 "triple_day": "wednesday",
                 "charge_time": "17:00 America/New_York"},
        "spec_valid_from": "2026-01-01", "broker_aliases": {"ftmo": "TEST"},
        "sessions": [], "structural_events": [], "regime_breaks": [],
        "data_sources": {"tick": {"provider": "dukascopy", "symbol": "TEST",
                                  "start": "2020-01-01"}},
        "market_structure_doc": "docs/market-structure/test.md",
    })


def _engine(balance=100_000.0) -> BacktestEngine:
    spec = _spec()
    cost = CostModel(CostConfig(commission_per_side_usd_per_lot=0.0),
                     swap=spec.swap, tick_value=spec.tick_value,
                     tick_size=spec.tick_size)
    account = AccountConfig(balance_usd=balance, leverage=100.0)
    executor = TickExecutor(spec, cost, RiskConfig(usd_per_r=100.0), account)
    return BacktestEngine(symbol="TEST", executor=executor, account=account,
                          clock=load_symbol_clock("XAUUSD"))


# 2024-01-16 周二 14:00 UTC：伦敦+纽约重叠时段（M2 测试已验证）
T0 = _ms(2024, 1, 16, 14, 0)
S = 1000


class BuyOnce:
    """第一根 bar 收盘后买入 1R，其后不动。on_bar 调用时刻采样 ctx 状态
    供断言（hist 是活视图，事后读取只能看到末态）。"""
    params: dict = {}
    declared_state = {"done": False}

    def __init__(self) -> None:
        self.seen: list = []          # ctx 引用（session/events 等不可变部分）
        self.hist_samples: list = []  # (len(hist), hist[0].ts_close_ms, ctx.ts)

    def on_bar(self, ctx, state):
        self.seen.append(ctx)
        self.hist_samples.append((len(ctx.hist), ctx.hist[0].ts_close_ms,
                                  ctx.ts_utc_ms))
        if not state["done"]:
            state["done"] = True
            return [Open(direction=1, size_r=1.0, sl_price=1999.05,
                         tp_price=None, tag="t1")], state
        return [], state


TICKS = [
    Tick(T0,            2000.00, 2000.05),
    Tick(T0 + 30 * S,   2000.10, 2000.15),
    Tick(T0 + 60 * S,   2000.00, 2000.05),   # 越界 → bar0 收盘；本 tick 属 bar1
    Tick(T0 + 90 * S,   2000.55, 2000.60),
    Tick(T0 + 120 * S,  2000.55, 2000.60),   # 越界 → bar1 收盘
]


def test_bar_builder_boundary_tick_belongs_to_next_bar():
    b = BarBuilder(60_000)
    closed = [bar for t in TICKS if (bar := b.update(t)) is not None]
    assert len(closed) == 2
    bar0 = closed[0]
    assert (bar0.open, bar0.high, bar0.low, bar0.close) == (2000.00, 2000.10, 2000.00, 2000.10)
    assert bar0.n_ticks == 2                        # 边界 tick 不在 bar0 里
    assert bar0.ts_close_ms == T0 + 60_000
    assert closed[1].close == 2000.55


def test_intent_fills_at_first_tick_after_bar_close():
    eng, strat = _engine(), BuyOnce()
    res = eng.run(TICKS, strat)
    [d] = [d for d in res.exec_result.decisions if d.action == "open"]
    assert d.ts_utc_ms == T0 + 60 * S               # 触发收盘的 tick 即首个可成交 tick
    [pos] = res.exec_result.open_positions
    assert pos.open_ticks == 200005                 # 按该 tick 的 Ask
    # 手数：risk 100 USD / (|200005-199905|=100 ticks × 1 USD) = 1.00 lot
    assert pos.steps == 100


def test_history_bounded_and_only_closed_bars():
    eng, strat = _engine(), BuyOnce()
    eng.run(TICKS, strat)
    assert [(n, h0 == ts) for n, h0, ts in strat.hist_samples] == [(1, True), (2, True)]
    ctx = strat.seen[-1]
    with pytest.raises(IndexError):
        ctx.hist[len(ctx.hist)]                            # 视图外不可及
    with pytest.raises(IndexError):
        ctx.hist[-1]                                       # 负索引禁止


def test_session_and_event_flags_assembled():
    eng, strat = _engine(), BuyOnce()
    eng.run(TICKS, strat)
    ctx = strat.seen[0]                              # 14:01 UTC 冬令时周二
    assert set(ctx.session.active_ids()) == {"london", "ny"}
    assert "lbma_pm" in ctx.events and ctx.events["lbma_pm"] > 0
    assert "comex_settle" in ctx.events              # 2026-07-25 已核实，可见


def test_equity_path_hand_computed():
    eng, strat = _engine(), BuyOnce()
    res = eng.run(TICKS, strat)
    assert res.n_bars == 2
    (ts0, b0, e0), (ts1, b1, e1), (ts2, b2, e2) = res.equity_rows
    assert (ts0, ts1) == (T0 + 60_000, T0 + 120_000)
    assert b0 == e0 == 100_000_000_000               # bar0 收盘时还没有持仓
    # bar1 收盘：浮盈 = (200055 − 200005) ticks × 1 USD × 1.00 lot = +50 USD
    assert b1 == 100_000_000_000
    assert e1 == 100_050_000_000
    # 终态行（末 tick 后）：本例末 tick 无成交，与 bar1 收盘一致
    assert (ts2, b2, e2) == (T0 + 120_000, 100_000_000_000, 100_050_000_000)


def test_snapshot_precedes_current_tick():
    """bar 收盘快照必须来自已收盘 bar 的报价，不含触发收盘的那个 tick
    （物理上防未来函数：决策时点看不到 bar t+1 的任何信息）。"""
    class Probe(BuyOnce):
        def on_bar(self, ctx, state):
            if len(ctx.hist) == 2:
                # bar1 收盘价 2000.55 —— 快照浮盈基于它，而非 120s tick
                assert ctx.positions[0].unrealized_micro_usd == 50_000_000
            return super().on_bar(ctx, state)

    eng = _engine()
    eng.run(TICKS, Probe())


def test_artifacts_deterministic(tmp_path):
    """四件套 parquet：schema 正确 + 同结果重写字节一致（§7.5 复现前提）。"""
    from engine.backtest.artifacts import write_artifacts
    import polars as pl

    eng, strat = _engine(), BuyOnce()
    res = eng.run(TICKS, strat)
    d1, d2 = tmp_path / "a", tmp_path / "b"
    d1.mkdir(), d2.mkdir()
    write_artifacts(res, d1)
    write_artifacts(res, d2)
    for name in ("decisions.parquet", "trades.parquet",
                 "equity.parquet", "account_events.parquet"):
        assert (d1 / name).read_bytes() == (d2 / name).read_bytes()
    dec = pl.read_parquet(d1 / "decisions.parquet")
    assert dec["action"].to_list() == ["open"]
    eq = pl.read_parquet(d1 / "equity.parquet")
    assert eq["equity_micro_usd"].to_list() == [
        100_000_000_000, 100_050_000_000, 100_050_000_000]   # 含终态行


# ---------- Codex 二审回归（2026-07-25） ----------

def test_non_monotonic_ticks_rejected():
    from engine.backtest.engine import EngineError
    bad = [Tick(T0, 2000.0, 2000.05), Tick(T0 + 60 * S, 2000.0, 2000.05),
           Tick(T0 + 30 * S, 2000.0, 2000.05)]
    with pytest.raises(EngineError, match="倒退"):
        _engine().run(bad, BuyOnce())


def test_sigma_wired_from_bar_ranges():
    """σ 必须逐 bar 更新进滑点模型：bar0 振幅 10 ticks → σ=10，
    stop 滑点 k=0.5 → ceil(5)=5 ticks 不利。"""
    from engine.backtest import AccountConfig, RiskConfig, TickExecutor
    from engine.cost import CostConfig, CostModel
    spec = _spec()
    cost = CostModel(CostConfig(0.0, {"market": 0.0, "stop": 0.5}),
                     swap=spec.swap, tick_value=1.0, tick_size=0.01)
    account = AccountConfig(balance_usd=100_000.0, leverage=100.0)
    ex = TickExecutor(spec, cost, RiskConfig(usd_per_r=100.0), account)
    eng = BacktestEngine(symbol="TEST", executor=ex, account=account,
                         clock=load_symbol_clock("XAUUSD"), vol_window=20)
    ticks = [
        Tick(T0,           2000.00, 2000.05),
        Tick(T0 + 30 * S,  2000.10, 2000.15),   # bar0: high 2000.10 low 2000.00 → 10 ticks
        Tick(T0 + 60 * S,  2000.00, 2000.05),   # bar0 收盘 → 买入成交于此 tick
        Tick(T0 + 90 * S,  1999.05, 1999.10),   # 触 SL：bid 199905 ≤ 199905
    ]
    res = eng.run(ticks, BuyOnce())
    [tr] = res.exec_result.trades
    assert tr.close_price_ticks == 199905 - 5    # σ=10, ceil(0.5×10)=5


def test_declared_state_not_polluted_across_runs():
    """嵌套 state 被策略原地修改后，第二次运行必须与第一次完全一致
    （replay/paranoid 确定性前提）。"""
    class NestedState:
        params: dict = {}
        declared_state = {"seen": []}            # 嵌套可变对象

        def on_bar(self, ctx, state):
            state["seen"].append(ctx.ts_utc_ms)  # 原地修改
            if len(state["seen"]) == 1:
                return [Open(1, 1.0, ctx.hist[0].close - 1.0, None, "n1")], state
            return [], state

    strat = NestedState()
    r1 = _engine().run(TICKS, strat)
    r2 = _engine().run(TICKS, strat)             # 同一策略对象再跑一次
    assert strat.declared_state == {"seen": []}  # 模板未被污染
    assert r1.exec_result.decisions == r2.exec_result.decisions


def test_final_row_captures_last_tick_fill():
    """末 tick 上发生的成交必须反映在终态行（Codex 三审复现场景：
    末 tick 平仓 +$42.75 曾被漏记）。SL 恰在最后一个 tick 触发。"""
    ticks = TICKS + [Tick(T0 + 150 * S, 1999.05, 1999.10)]   # 触 SL=1999.05
    res = _engine().run(ticks, BuyOnce())
    [tr] = res.exec_result.trades                # 平在 199905
    assert tr.close_price_ticks == 199905
    ts_f, b_f, e_f = res.equity_rows[-1]
    assert ts_f == T0 + 150 * S
    # 实现亏损 = (199905−200005) × 1.00 lot = −100 USD；无持仓 → equity==balance
    assert b_f == e_f == 99_900_000_000
