"""M5：account_events 剩余分化（m5-backlog 4 第 1 项）——swap 计提行 +
逐 tick 粒度选项。harness 复制自 test_account_events 的最小合成场景。"""

from datetime import UTC, datetime

import pytest

from engine.backtest import AccountConfig, Open, RiskConfig, Tick, TickExecutor
from engine.backtest.engine import BacktestEngine, EngineError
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


def _engine(granularity="events") -> BacktestEngine:
    spec = _spec()
    cost = CostModel(CostConfig(commission_per_side_usd_per_lot=0.0),
                     swap=spec.swap, tick_value=spec.tick_value,
                     tick_size=spec.tick_size)
    account = AccountConfig(balance_usd=100_000.0, leverage=100.0)
    executor = TickExecutor(spec, cost, RiskConfig(usd_per_r=100.0), account)
    return BacktestEngine(symbol="TEST", executor=executor, account=account,
                          clock=load_symbol_clock("XAUUSD"),
                          account_events_granularity=granularity)


class SellOnce:
    params: dict = {}
    declared_state = {"done": False}

    def on_bar(self, ctx, state):
        if not state["done"]:
            state["done"] = True
            return [Open(direction=-1, size_r=1.0, sl_price=2005.00,
                         tp_price=None, tag="s1")], state
        return [], state


T0 = _ms(2024, 1, 16, 14, 0)          # 周二 14:00 UTC；charge = 22:00 UTC
CHARGE = _ms(2024, 1, 16, 22, 0)
S = 1000


def _ticks_through_charge():
    """开空仓（swap short = +5 点 = 正计提 → equity 上行，不会以新低行
    形式出现），平价横盘穿过 charge 时点——eng-1.4.0 语义下计提时刻
    无行（等到下一 bar 行）；eng-1.5.0 要求计提时刻本身落行。
    T0+90s 与 CHARGE+20s 是分钟内横盘 tick：events 粒度不落行、tick
    粒度落行（两种粒度的分辨用例）。"""
    return [Tick(T0, 2000.00, 2000.05), Tick(T0 + 30 * S, 2000.00, 2000.05),
            Tick(T0 + 60 * S, 2000.00, 2000.05),      # bar0 收盘 + 开仓
            Tick(T0 + 90 * S, 2000.00, 2000.05),      # 分钟内横盘（无事件）
            Tick(CHARGE + 10 * S, 2000.00, 2000.05),  # 跨过 charge 的首 tick
            Tick(CHARGE + 20 * S, 2000.00, 2000.05),  # 分钟内横盘（无事件）
            Tick(CHARGE + 3600 * S, 2000.00, 2000.05)]  # 下一 bar 行 + 终态


def test_swap_accrual_gets_own_event_row():
    res = _engine().run(_ticks_through_charge(), SellOnce())
    rows = {r[0]: r for r in res.account_rows}
    # 计提发生在跨过 charge 的第一个 tick——该时刻必须有行（fills=0，
    # 仓位不变）；报价不变的前提下，该行 equity 比 charge 前最后一行
    # 高出正 swap 计提额
    row = rows[CHARGE + 10 * S]
    assert row[3] == 0 and row[4] == 1
    prev = [r for r in res.account_rows if r[0] < CHARGE][-1]
    assert row[1] == prev[1]                    # balance 不变（未实现）
    assert row[2] > prev[2]                     # equity 含正 swap 计提
    # 横盘无事件 tick 不落行（events 粒度只加事件行，不是逐 tick）
    assert (T0 + 90 * S) not in rows and (CHARGE + 20 * S) not in rows


def test_tick_granularity_records_every_tick_with_positions():
    ticks = _ticks_through_charge()
    res_ev = _engine("events").run(ticks, SellOnce())
    res_tk = _engine("tick").run(ticks, SellOnce())
    ts_ev = {r[0] for r in res_ev.account_rows}
    ts_tk = {r[0] for r in res_tk.account_rows}
    assert ts_ev <= ts_tk
    assert len(res_tk.account_rows) > len(res_ev.account_rows)
    # 持仓期间的横盘 tick：events 粒度无行、tick 粒度有行
    for t in (T0 + 90 * S, CHARGE + 20 * S):
        assert t not in ts_ev and t in ts_tk
    # 两种粒度的终态一致（粒度只加行，不改语义）
    assert res_ev.account_rows[-1][1:3] == res_tk.account_rows[-1][1:3]


def test_unknown_granularity_rejected():
    with pytest.raises(EngineError, match="granularity"):
        _engine("everything")
