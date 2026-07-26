"""M3 成交语义手算答案测试（PROJECT_SPEC.md §7.3 / §10 M3 验收）。

覆盖：下一 tick 成交、Bid/Ask 侧、tick 顺序决定 SL/TP、stop 单 gap 穿越、
手数取整、min_lot 拒单、stops_level 拒单、周三/周五三倍 swap、滑点、
partial close、freeze_level、swap 未核实守卫。
（SL/TP 同 bar 悲观规则属 S3 向量化层，随该层交付时补测。）

所有期望值均为手算，注释给出算式。合成规格：tick_size=0.01、
tick_value=1 USD/tick/lot、1R=100 USD。
"""

from datetime import UTC, datetime

import pytest

from engine.backtest import (
    AccountConfig, Close, Modify, Open, RiskConfig, ScheduledIntent, Tick,
    TickExecutor,
)
from engine.cost import CostConfig, CostModel
from engine.registry import SymbolSpec


def _ms(*args) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp() * 1000)


def _spec(**over) -> SymbolSpec:
    base = {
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
    }
    base.update(over)
    return SymbolSpec.model_validate(base)


def _executor(spec=None, commission=0.0, slippage_k=None, sigma=0.0,
              balance=1_000_000.0, leverage=100.0) -> TickExecutor:
    spec = spec or _spec()
    cost = CostModel(
        CostConfig(commission_per_side_usd_per_lot=commission,
                   slippage_k=slippage_k or {"market": 0.0, "stop": 0.0}),
        swap=spec.swap, tick_value=spec.tick_value, tick_size=spec.tick_size)
    return TickExecutor(spec, cost, RiskConfig(usd_per_r=100.0),
                        AccountConfig(balance_usd=balance, leverage=leverage),
                        sigma_ticks=sigma)


T0 = _ms(2026, 7, 21, 10, 0)  # 周二 10:00 UTC（盘中）
LONG = Open(direction=1, size_r=1.0, sl_price=1999.00, tp_price=None, tag="t1")


# ---------- §7.3.1 决策时点：下一 tick 成交 ----------

def test_fill_at_first_tick_after_decision_not_at_close():
    ticks = [
        Tick(T0,          2000.00, 2000.05),   # 决策时刻的 tick（bar t 收盘）——不可成交
        Tick(T0 + 1000,   2000.10, 2000.15),   # 生效 tick
    ]
    res = _executor().run(ticks, [ScheduledIntent(T0, LONG)])
    [pos] = res.open_positions
    assert pos.open_ticks == 200015        # 按下一 tick 的 Ask 2000.15，绝不是 2000.05
    assert res.decisions[0].ts_utc_ms == T0 + 1000


# ---------- §7.3.2 报价侧 + 手算 PnL/佣金 ----------

def test_bid_ask_sides_and_hand_computed_pnl():
    ticks = [
        Tick(T0,        2000.00, 2000.05),
        Tick(T0 + 1000, 2000.00, 2000.05),   # 开仓：Ask 2000.05
        Tick(T0 + 2000, 2000.20, 2000.25),   # 平仓：Bid 2000.20
    ]
    sched = [ScheduledIntent(T0, LONG), ScheduledIntent(T0 + 1000, Close("t1"))]
    res = _executor(commission=3.5).run(ticks, sched)
    [tr] = res.trades
    # 手数：risk=100 USD / (dist_sl=105 ticks × 1 USD) = 0.952… → floor 0.95 lot
    assert tr.volume_steps == 95
    assert tr.open_price_ticks == 200005 and tr.close_price_ticks == 200020
    # PnL = +15 ticks × 1 USD × 0.95 lot = 14.25 USD
    assert tr.pnl_micro_usd == 14_250_000
    # 佣金 = 3.5 × 2 侧 × 0.95 = 6.65 USD
    assert tr.commission_micro_usd == 6_650_000
    assert tr.swap_micro_usd == 0          # 日内


def test_short_uses_bid_open_ask_close():
    short = Open(direction=-1, size_r=1.0, sl_price=2001.05, tp_price=None, tag="s1")
    ticks = [
        Tick(T0,        2000.00, 2000.05),
        Tick(T0 + 1000, 2000.00, 2000.05),   # 开空：Bid 2000.00
        Tick(T0 + 2000, 1999.80, 1999.85),   # 平空：Ask 1999.85
    ]
    sched = [ScheduledIntent(T0, short), ScheduledIntent(T0 + 1000, Close("s1"))]
    [tr] = _executor().run(ticks, sched).trades
    assert tr.open_price_ticks == 200000 and tr.close_price_ticks == 199985
    # dist_sl = 105 ticks → 0.95 lot；PnL = +15 ticks × 0.95 = 14.25
    assert tr.pnl_micro_usd == 14_250_000


# ---------- §7.3.3 tick 顺序决定 SL/TP ----------

def test_sl_tp_resolved_by_real_tick_order():
    both = Open(direction=1, size_r=1.0, sl_price=1999.00, tp_price=2001.00, tag="t1")
    open_ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05)]
    sl_first = open_ticks + [Tick(T0 + 2000, 1999.00, 1999.05),
                             Tick(T0 + 3000, 2001.00, 2001.05)]
    tp_first = open_ticks + [Tick(T0 + 2000, 2001.00, 2001.05),
                             Tick(T0 + 3000, 1999.00, 1999.05)]
    sched = [ScheduledIntent(T0, both)]
    tr_sl = _executor().run(sl_first, sched).trades[0]
    tr_tp = _executor().run(tp_first, sched).trades[0]
    assert tr_sl.close_price_ticks == 199900     # 先触 SL
    assert tr_tp.close_price_ticks == 200100     # 先触 TP（limit 价成交）


# ---------- §7.3.4 stop 单 gap 穿越 ----------

def test_stop_gapped_through_fills_at_post_gap_price():
    ticks = [
        Tick(T0,        2000.00, 2000.05),
        Tick(T0 + 1000, 2000.00, 2000.05),        # 开仓
        Tick(T0 + 2000, 1995.00, 1995.05),        # gap 穿越 SL=1999.00
    ]
    [tr] = _executor().run(ticks, [ScheduledIntent(T0, LONG)]).trades
    assert tr.close_price_ticks == 199500          # gap 后第一个 Bid，不是 199900
    # 亏损 = −505 ticks × 0.95 lot = −479.75 USD（SL 未提供保护）
    assert tr.pnl_micro_usd == -479_750_000


def test_stop_slippage_worsens_fill():
    ticks = [
        Tick(T0,        2000.00, 2000.05),
        Tick(T0 + 1000, 2000.00, 2000.05),
        Tick(T0 + 2000, 1999.00, 1999.05),        # 恰触 SL
    ]
    ex = _executor(slippage_k={"market": 0.0, "stop": 2.0}, sigma=3.0)
    [tr] = ex.run(ticks, [ScheduledIntent(T0, LONG)]).trades
    assert tr.close_price_ticks == 199900 - 6      # ceil(2.0×3)=6 tick 不利滑点


# ---------- §7.3.5 取整与拒单 ----------

def test_lot_floor_rounding():
    res = _executor().run(
        [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05)],
        [ScheduledIntent(T0, LONG)])
    assert res.open_positions[0].steps == 95       # 0.9523 → 0.95，向下取整


def test_below_min_lot_rejected():
    tiny = Open(direction=1, size_r=0.001, sl_price=1999.00, tp_price=None, tag="t1")
    res = _executor().run(
        [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05)],
        [ScheduledIntent(T0, tiny)])
    [d] = res.decisions
    assert d.action == "reject" and d.reject_reason == "below_min_lot"
    assert not res.open_positions                  # 被拒 Intent 仍进决策序列


def test_stops_level_rejected():
    spec = _spec(stops_level_points=50)
    near = Open(direction=1, size_r=1.0, sl_price=1999.60, tp_price=None, tag="t1")
    res = _executor(spec).run(                     # SL 距 Bid 35 ticks < 50
        [Tick(T0, 1999.95, 2000.05), Tick(T0 + 1000, 1999.95, 2000.05)],
        [ScheduledIntent(T0, near)])
    [d] = res.decisions
    assert d.action == "reject" and d.reject_reason == "stops_level"


def test_sl_inside_spread_rejected():
    """多头 SL 落在 spread 内（Bid < SL < Ask）必须拒单——MT5 会拒绝同样的
    单（校验相对 Bid），旧实现相对 Ask 校验会接受并在下一 tick 立即止损，
    破坏 parity（Codex 审查 2026-07-25）。"""
    inside = Open(direction=1, size_r=1.0, sl_price=2000.02, tp_price=None, tag="t1")
    res = _executor().run(
        [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05)],
        [ScheduledIntent(T0, inside)])
    [d] = res.decisions
    assert d.action == "reject" and d.reject_reason == "invalid_stops"


def test_insufficient_margin_rejected():
    # 0.95 lot × 100 × ~2000 / 杠杆100 ≈ $1,900 保证金；余额只给 $1,000
    res = _executor(balance=1_000.0).run(
        [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05)],
        [ScheduledIntent(T0, LONG)])
    [d] = res.decisions
    assert d.action == "reject" and d.reject_reason == "insufficient_margin"


def test_margin_accumulates_across_positions():
    # 每仓约 $1,900，余额 $4,000：前两仓过、第三仓拒
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05)]
    sched = [ScheduledIntent(T0, Open(1, 1.0, 1999.00, None, f"t{i}")) for i in range(3)]
    res = _executor(balance=4_000.0).run(ticks, sched)
    assert [d.action for d in res.decisions] == ["open", "open", "reject"]
    assert res.decisions[2].reject_reason == "insufficient_margin"


def test_unverified_spec_fields_fail_closed():
    """stops_level/freeze_level/max_lot 为 null（未核实）时构造即拒绝——
    未知 broker 限制不得当作无限制（§11 禁令 11）。"""
    spec = _spec(stops_level_points=None)
    with pytest.raises(ValueError, match="待核实"):
        _executor(spec)


def test_invalid_intents_rejected_at_construction():
    """Literal 无运行时约束：direction=2 会把 PnL 放大 2 倍，fraction=10
    会平出 10 倍仓位——必须在 Intent 构造时拒绝（Codex 审查 2026-07-25）。"""
    with pytest.raises(ValueError):
        Open(direction=2, size_r=1.0, sl_price=1999.0, tp_price=None, tag="x")
    with pytest.raises(ValueError):
        Open(direction=1, size_r=-1.0, sl_price=1999.0, tp_price=None, tag="x")
    with pytest.raises(ValueError):
        Close("x", fraction=10.0)
    with pytest.raises(ValueError):
        Close("x", fraction=0.0)
    with pytest.raises(ValueError):
        Modify("x", sl_price=float("nan"), tp_price=None)


def test_duplicate_and_unknown_tag_rejected():
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05),
             Tick(T0 + 2000, 2000.00, 2000.05)]
    sched = [ScheduledIntent(T0, LONG), ScheduledIntent(T0 + 1000, LONG),
             ScheduledIntent(T0 + 1000, Close("nope"))]
    res = _executor().run(ticks, sched)
    reasons = [d.reject_reason for d in res.decisions if d.action == "reject"]
    assert reasons == ["duplicate_tag", "unknown_tag"]


# ---------- §7.3.8 swap：三倍日来自配置 ----------

def test_triple_swap_wednesday():
    # 周二 12:00 ET 开，周四 12:00 ET 平：跨周二（1×）与周三（3×）计提
    open_ts, close_ts = _ms(2026, 7, 21, 16), _ms(2026, 7, 23, 16)
    ticks = [Tick(open_ts - 1000, 2000.00, 2000.05),
             Tick(open_ts, 2000.00, 2000.05),
             Tick(close_ts, 2000.00, 2000.05)]
    sched = [ScheduledIntent(open_ts - 1000, LONG),
             ScheduledIntent(open_ts, Close("t1"))]
    [tr] = _executor().run(ticks, sched).trades
    # swap = −10 points × 1 USD × 0.95 lot × (1 + 3×1) = −38.00 USD
    assert tr.swap_micro_usd == -38_000_000


def test_triple_swap_friday_config_weekend_skipped():
    spec = _spec(swap={"mode": "points", "long": -10.0, "short": 5.0,
                       "triple_day": "friday",
                       "charge_time": "17:00 America/New_York"})
    # 周四 12:00 ET 开，下周一 12:00 ET 平：周四 1×、周五 3×，周末无计提
    open_ts, close_ts = _ms(2026, 7, 23, 16), _ms(2026, 7, 27, 16)
    ticks = [Tick(open_ts - 1000, 2000.00, 2000.05),
             Tick(open_ts, 2000.00, 2000.05),
             Tick(close_ts, 2000.00, 2000.05)]
    sched = [ScheduledIntent(open_ts - 1000, LONG),
             ScheduledIntent(open_ts, Close("t1"))]
    [tr] = _executor(spec).run(ticks, sched).trades
    assert tr.swap_micro_usd == -38_000_000        # 同样 4 个 night-unit


def test_unverified_swap_blocks_overnight_but_allows_intraday():
    spec = _spec(swap={"mode": "points", "long": None, "short": None,
                       "triple_day": None,
                       "charge_time": "17:00 America/New_York"})
    ex = _executor(spec)
    # 日内：合法，swap=0
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05),
             Tick(T0 + 2000, 2000.10, 2000.15)]
    sched = [ScheduledIntent(T0, LONG), ScheduledIntent(T0 + 1000, Close("t1"))]
    assert ex.run(ticks, sched).trades[0].swap_micro_usd == 0
    # 跨计提时点：拒绝猜测（§11 禁令 11）
    with pytest.raises(ValueError, match="未核实"):
        ex.cost.swap_usd(1, 1.0, _ms(2026, 7, 21, 16), _ms(2026, 7, 23, 16))


# ---------- partial close / modify / freeze ----------

def test_partial_close_floors_to_lot_step():
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05),
             Tick(T0 + 2000, 2000.20, 2000.25)]
    sched = [ScheduledIntent(T0, LONG),
             ScheduledIntent(T0 + 1000, Close("t1", fraction=0.5))]
    res = _executor().run(ticks, sched)
    assert res.trades[0].volume_steps == 47        # floor(0.95×0.5=0.475)
    assert res.open_positions[0].steps == 48


def test_modify_then_trigger_at_new_sl():
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05),
             Tick(T0 + 2000, 2000.00, 2000.05),    # modify 生效
             Tick(T0 + 3000, 1999.50, 1999.55)]    # 新 SL=1999.60 触发
    sched = [ScheduledIntent(T0, LONG),
             ScheduledIntent(T0 + 1000, Modify("t1", sl_price=1999.60, tp_price=None))]
    [tr] = _executor().run(ticks, sched).trades
    assert tr.sl_price_ticks == 199960
    assert tr.close_price_ticks == 199950          # gap 过新 SL，按 Bid


def test_freeze_level_blocks_modify():
    spec = _spec(freeze_level_points=50)
    ticks = [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05),
             Tick(T0 + 2000, 2000.00, 2000.05)]
    sched = [ScheduledIntent(T0, LONG),
             ScheduledIntent(T0 + 1000, Modify("t1", sl_price=1999.80, tp_price=None))]
    res = _executor(spec).run(ticks, sched)        # 新 SL 距 Bid 20 ticks < 50
    rejects = [d for d in res.decisions if d.action == "reject"]
    assert rejects and rejects[0].reject_reason == "freeze_level"


# ---------- Codex 二审回归（2026-07-25） ----------

def test_free_margin_includes_floating_loss():
    """free margin 必须按 equity 口径计浮亏：第一仓浮亏（未触 SL）后，
    忽略浮亏时余额足够、计入浮亏后不足的第二仓必须被拒。
    手算：仓1 = size_r 10 / SL 距 1005 ticks → 0.99 lot，占用 $1,980.05；
    价格跌至 1991（SL 1990 未触发）浮亏 = 905×0.99 = $895.95；
    仓2 需求 $1,971.14。B=4000：不计浮亏 free=2019.95 够，
    计浮亏 free=1124.00 不够。"""
    ticks = [
        Tick(T0,        2000.00, 2000.05),
        Tick(T0 + 1000, 2000.00, 2000.05),      # 开仓1
        Tick(T0 + 2000, 1991.00, 1991.05),      # 浮亏中，尝试开仓2
    ]
    first = Open(1, 10.0, 1990.00, None, "t1")
    second = Open(1, 10.0, 1981.00, None, "t2")
    res = _executor(balance=4_000.0).run(
        ticks, [ScheduledIntent(T0, first), ScheduledIntent(T0 + 1000, second)])
    acts = [(d.action, d.reject_reason) for d in res.decisions]
    assert acts[0] == ("open", None)
    assert acts[1] == ("reject", "insufficient_margin")


def test_cost_config_rejects_negative():
    with pytest.raises(ValueError, match="佣金"):
        CostConfig(commission_per_side_usd_per_lot=-1.0)
    with pytest.raises(ValueError, match="slippage_k"):
        CostConfig(commission_per_side_usd_per_lot=0.0,
                   slippage_k={"market": -0.5, "stop": 0.0})


def test_rounding_half_away_matches_mql5():
    """整数域舍入必须与 MQL5 MathRound 同口径（.5 远离零），
    Python 内建 round 的 banker's rounding（98.5→98）会造成 parity 分歧。"""
    from engine.backtest.quant import Quantizer, round_half_away, to_micro
    assert round_half_away(98.5) == 99
    assert round_half_away(-98.5) == -99
    assert round_half_away(98.4) == 98
    q = Quantizer(tick_size=0.01, lot_step=0.01)
    assert q.price_to_ticks(0.985) == 99           # 98.5 ticks → 99
    assert to_micro(0.0000005) == 1                # 0.5 micro → 1


def test_commission_charged_at_open_not_close():
    """开仓侧佣金必须在开仓时刻进入账户路径（Codex 三审：忽略 $3.325
    开仓佣金曾让第二仓被错误接受）。"""
    ex = _executor(commission=3.5)
    ex.run([Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05)],
           [ScheduledIntent(T0, LONG)])
    # 0.95 lot × $3.5/side = $3.325，开仓后立即体现，仓位尚未平
    assert ex.realized_net_usd == pytest.approx(-3.325)
    assert len(ex.positions) == 1


def test_swap_accrues_during_holding_not_at_close():
    """持仓跨计提时点后，swap 立即计入持仓（账户路径实时口径），
    而非等到平仓。周二 12:00 ET 开，跨周二 17:00 ET 计提。"""
    open_ts = _ms(2026, 7, 21, 16)              # 周二 12:00 EDT
    after_charge = _ms(2026, 7, 21, 21, 30)     # 周二 17:30 EDT（已跨 21:00 UTC）
    ex = _executor()
    ex.run([Tick(open_ts - 1000, 2000.00, 2000.05),
            Tick(open_ts, 2000.00, 2000.05),
            Tick(after_charge, 2000.00, 2000.05)],
           [ScheduledIntent(open_ts - 1000, LONG)])
    [pos] = ex.positions.values()
    # 周二单倍：-10 points × $1 × 0.95 lot = -$9.50，未平仓即已计提
    assert pos.swap_accrued_usd == pytest.approx(-9.50)


def test_margin_reserves_open_commission():
    """保证金需求必须预留本次开仓佣金（Codex 四审：曾复现成交后
    free_margin=-1.3725）。余额恰好只够保证金、不够保证金+佣金 → 拒。"""
    # 0.95 lot：保证金 $1,900.05（价2000.05）、开仓佣金 $3.325
    res = _executor(commission=3.5, balance=1_902.0).run(
        [Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05)],
        [ScheduledIntent(T0, LONG)])
    [d] = res.decisions
    assert d.action == "reject" and d.reject_reason == "insufficient_margin"


def test_nan_and_negative_config_rejected():
    from engine.backtest import AccountConfig, RiskConfig
    with pytest.raises(ValueError):
        AccountConfig(balance_usd=float("nan"), leverage=100.0)
    with pytest.raises(ValueError):
        RiskConfig(usd_per_r=float("inf"))
    with pytest.raises(ValueError, match="market 与 stop"):
        CostConfig(0.0, {"market": 0.0})            # 缺 stop → 该类滑点静默为 0
    with pytest.raises(ValueError):
        CostConfig(float("nan"))
    # 负 contract_size 翻转保证金符号——registry 层拒绝
    with pytest.raises(Exception, match="正有限数"):
        _spec(contract_size=-100)


def test_sizing_uses_slipped_fill_price():
    """定仓风险距离必须用含滑点的 fill 价——滑点前报价定仓会低估真实
    入场风险（Codex 五审：k=10 ticks 时按 $99.75 定仓、真实风险 $109.25）。
    手算：fill = 200005+10 = 200015（2000.15），dist = 115 ticks →
    100/115 = 0.869 → 0.86 lot（而非滑点前 105 ticks → 0.95 lot）。"""
    ex = _executor(slippage_k={"market": 2.0, "stop": 0.0}, sigma=5.0)  # slip=10
    res = ex.run([Tick(T0, 2000.00, 2000.05), Tick(T0 + 1000, 2000.00, 2000.05)],
                 [ScheduledIntent(T0, LONG)])
    [pos] = res.open_positions
    assert pos.open_ticks == 200015
    assert pos.steps == 86


def test_executor_rejects_non_monotonic_ticks():
    ex = _executor()
    ex.reset()
    ex.on_tick(Tick(T0 + 1000, 2000.0, 2000.05))
    with pytest.raises(ValueError, match="倒退"):
        ex.on_tick(Tick(T0, 2000.0, 2000.05))


def test_cost_config_slippage_immutable():
    import pytest as _pt
    cc = CostConfig(0.0, {"market": 0.1, "stop": 0.2})
    with _pt.raises(TypeError):
        cc.slippage_k["market"] = -5.0            # 只读代理，改不动
