"""M4 三审裁定：account_events 五列事件路径的引擎生产侧测试。

要求（裁定原文）：open_fill_count 只统计该时间戳的 accepted opens；
open_position_count 是事件后的仓位数；同时间戳确定性合并且路径严格
递增；首事件前有 fills=0、pos=0 的开局基准行；跨午夜（跨分钟边界）
成交不被汇总到下一条分钟行。

harness 复制自 test_engine_loop 的最小合成场景（不修改既有测试文件）。
"""

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl

from engine.backtest import AccountConfig, Open, RiskConfig, Tick, TickExecutor
from engine.backtest.engine import BacktestEngine
from engine.clock import load_symbol_clock
from engine.cost import CostConfig, CostModel
from engine.ftmo import ChallengeSimulator, Incomplete, load_ruleset
from engine.registry import SymbolSpec

REPO = Path(__file__).resolve().parents[1]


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


def _engine(commission=7.0, usd_per_r=100.0) -> BacktestEngine:
    spec = _spec()
    cost = CostModel(CostConfig(commission_per_side_usd_per_lot=commission),
                     swap=spec.swap, tick_value=spec.tick_value,
                     tick_size=spec.tick_size)
    account = AccountConfig(balance_usd=100_000.0, leverage=100.0)
    executor = TickExecutor(spec, cost, RiskConfig(usd_per_r=usd_per_r), account)
    return BacktestEngine(symbol="TEST", executor=executor, account=account,
                          clock=load_symbol_clock("XAUUSD"))


class BuyOnce:
    params: dict = {}
    declared_state = {"done": False}

    def __init__(self, sl_price: float) -> None:
        self._sl = sl_price

    def on_bar(self, ctx, state):
        if not state["done"]:
            state["done"] = True
            return [Open(direction=1, size_r=1.0, sl_price=self._sl,
                         tp_price=None, tag="t1")], state
        return [], state


T0 = _ms(2024, 1, 16, 14, 0)
S = 1000
USD = 1_000_000


def test_account_rows_baseline_fill_event_and_same_ts_merge():
    """开仓恰在分钟边界 tick 成交（T0+60s）：该 ts 的 bar 快照行（pre-tick，
    fills=0）与成交事件行确定性合并为单行——post-event 状态 + fills=1。
    佣金 $7/side、1.00 lot：balance 在成交行即变 99_993（开仓即入账）。"""
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 30 * S, 2000.10, 2000.15),
             Tick(T0 + 60 * S, 2000.00, 2000.05),   # bar0 收盘 + 开仓成交
             Tick(T0 + 90 * S, 2000.55, 2000.60),
             Tick(T0 + 120 * S, 2000.55, 2000.60)]  # bar1 收盘 + 终态
    res = _engine().run(ticks, BuyOnce(sl_price=1999.05))
    assert res.account_rows == [
        # 开局基准行：首事件前 fills=0、pos=0
        (T0, 100_000 * USD, 100_000 * USD, 0, 0),
        # bar0 收盘快照与同 ts 成交事件合并：balance 含开仓佣金 −7，
        # equity 再含浮亏 −5（fill 价 Ask 200005 vs 当前 Bid 200000）
        (T0 + 60_000, 99_993 * USD, 99_988 * USD, 1, 1),
        # bar1 收盘快照与同 ts 终态行合并：浮盈 +50
        (T0 + 120_000, 99_993 * USD, 100_043 * USD, 0, 1),
    ]
    # equity_rows（bar 分钟网格）保持三列、pre-tick 快照语义不变
    assert res.equity_rows[0] == (T0 + 60_000, 100_000 * USD, 100_000 * USD)
    ts = np.array([r[0] for r in res.account_rows])
    assert np.all(np.diff(ts) > 0)                  # 严格递增


def test_fill_between_bars_gets_own_row_not_next_minute():
    """SL 平仓发生在分钟边界之间（T0+90s）：必须在真实成交时刻落
    post-event 行，而不是汇总进下一条分钟行——这正是跨午夜成交
    错锚到新一天的机制性成因（三审裁定第 5 条）。"""
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 30 * S, 2000.10, 2000.15),
             Tick(T0 + 60 * S, 2000.00, 2000.05),   # 开仓 @ Ask 200005
             Tick(T0 + 90 * S, 1999.90, 1999.95),   # SL 1999.95 触发平仓
             Tick(T0 + 120 * S, 2000.00, 2000.05)]
    res = _engine().run(ticks, BuyOnce(sl_price=1999.95))
    rows = {r[0]: r for r in res.account_rows}
    close_row = rows[T0 + 90 * S]                   # 事件行存在于成交时刻
    # SL 距 fill 价 10 ticks → 10.00 lots；平仓后无持仓、无 open fill；
    # balance = 100k − 佣金 2×7×10 − 亏损 15 ticks×$1×10 lots = 99_710
    assert close_row == (T0 + 90 * S, 99_710 * USD, 99_710 * USD, 0, 0)
    # 下一条分钟行不再有任何账户变化——成交没有被推迟汇总
    assert rows[T0 + 120_000][1:3] == (99_710 * USD, 99_710 * USD)
    ts = np.array([r[0] for r in res.account_rows])
    assert np.all(np.diff(ts) > 0)


def test_intra_minute_equity_low_recorded_and_breach_detected():
    """四审复现：分钟内 equity 探底回升，bar 行 + 事件行都不含最低点，
    喂 Simulator 曾得 Incomplete 而真实应 Breached。分钟内严格新低行
    必须落在真实 tick 时刻；段内任意下阈值的首次越线时刻由此无损。"""
    # usd_per_r=10_000、SL 距 10_000 ticks（$100）→ 1.00 lot；佣金 7
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 30 * S, 2000.10, 2000.15),
             Tick(T0 + 60 * S, 2000.00, 2000.05),   # 开仓 @ Ask 200005
             Tick(T0 + 70 * S, 1950.00, 1950.05),   # 分钟内探底（未触 SL 1900.05）
             Tick(T0 + 80 * S, 2000.00, 2000.05),   # 回升
             Tick(T0 + 120 * S, 2000.00, 2000.05)]  # bar 收盘 + 终态
    res = _engine(usd_per_r=10_000.0).run(ticks, BuyOnce(sl_price=1900.05))
    # 探底 tick：equity = 99_993 + (195000−200005)×$1×1.00 = 94_988 < 95k
    dip_row = (T0 + 70 * S, 99_993 * USD, 94_988 * USD, 0, 1)
    assert dip_row in res.account_rows
    ts = np.array([r[0] for r in res.account_rows])
    assert np.all(np.diff(ts) > 0)
    # 回升 tick 不落行（只记严格新低，不是逐 tick 全量）
    assert not any(r[0] == T0 + 80 * S for r in res.account_rows)
    # 端到端：喂 FTMO 模拟器必须 Breached 且时刻精确到探底 tick
    df = pl.DataFrame(
        [dict(zip(("ts_utc_ms", "balance_micro_usd", "equity_micro_usd",
                   "open_fill_count", "open_position_count"), r))
         for r in res.account_rows],
        schema={"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
                "equity_micro_usd": pl.Int64, "open_fill_count": pl.Int64,
                "open_position_count": pl.Int64})
    sim = ChallengeSimulator(load_ruleset(
        REPO / "rulesets" / "ftmo_challenge_2026_two_step_standard.yaml"))
    res_ftmo = sim.run(df, challenge_start_ts_utc_ms=res.account_rows[0][0],
                       initial_balance_micro_usd=res.account_rows[0][1])
    assert res_ftmo.rule == "max_daily_loss"
    assert res_ftmo.ts_utc_ms == T0 + 70 * S


def test_account_rows_feed_ftmo_simulator_end_to_end():
    """生产侧五列与 FTMO 模拟器消费契约端到端对接：引擎产出直接喂
    ChallengeSimulator 不再 fail-closed（三列时代会被拒绝）。"""
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 30 * S, 2000.10, 2000.15),
             Tick(T0 + 60 * S, 2000.00, 2000.05),
             Tick(T0 + 90 * S, 1999.90, 1999.95),
             Tick(T0 + 120 * S, 2000.00, 2000.05)]
    res = _engine().run(ticks, BuyOnce(sl_price=1999.95))
    df = pl.DataFrame(
        [{"ts_utc_ms": t, "balance_micro_usd": b, "equity_micro_usd": e,
          "open_fill_count": f, "open_position_count": p}
         for t, b, e, f, p in res.account_rows],
        schema={"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
                "equity_micro_usd": pl.Int64, "open_fill_count": pl.Int64,
                "open_position_count": pl.Int64})
    sim = ChallengeSimulator(load_ruleset(
        REPO / "rulesets" / "ftmo_challenge_2026_two_step_standard.yaml"))
    res_ftmo = sim.run(df,   # 可信声明来自 run 产物（metrics.json 同名键）
                       challenge_start_ts_utc_ms=res.account_rows[0][0],
                       initial_balance_micro_usd=res.account_rows[0][1])
    assert isinstance(res_ftmo, Incomplete)
