"""ChallengeSimulator 验收测试（M4，PROJECT_SPEC.md §7.8 / §10 M4）。

金额一律以 micro USD 整数构造（USD = 1_000_000 micro）；时刻一律经
tz-aware datetime → engine.clock 换算，不手写 UTC 偏移。
标准 ruleset：初始 $100k，日内 5%（$5k）、总 10%（$10k）、
phase1 目标 10%（$10k）、min_trading_days 4。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from engine.clock.timebase import dt_to_utc_ms
from engine.ftmo import (AccountPathError, Breached, ChallengeSimulator,
                         Incomplete, Passed, RULE_MAX_DAILY_LOSS,
                         RULE_MAX_TOTAL_LOSS, load_ruleset)

REPO = Path(__file__).resolve().parents[1]
PRG = ZoneInfo("Europe/Prague")
USD = 1_000_000

INITIAL = 100_000 * USD


@pytest.fixture(scope="module")
def sim() -> ChallengeSimulator:
    return ChallengeSimulator(
        load_ruleset(REPO / "rulesets" / "ftmo_challenge_2026_two_step_standard.yaml"))


def prg(y, m, d, hh=0, mm=0) -> int:
    return dt_to_utc_ms(datetime(y, m, d, hh, mm, tzinfo=PRG))


def utc(y, m, d, hh=0, mm=0) -> int:
    return dt_to_utc_ms(datetime(y, m, d, hh, mm, tzinfo=UTC))


def path(rows: list[tuple[int, int, int]]) -> pl.DataFrame:
    """rows: (ts_utc_ms, balance_usd, equity_usd)——USD 整数，内部转 micro。"""
    return pl.DataFrame(
        {"ts_utc_ms": [r[0] for r in rows],
         "balance_micro_usd": [r[1] * USD for r in rows],
         "equity_micro_usd": [r[2] * USD for r in rows]},
        schema={"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
                "equity_micro_usd": pl.Int64})


# ---------- 核心验收用例：盘中浮亏越线、收盘前回正 ----------

def test_intraday_floating_breach_recovered_before_close(sim):
    """closed-trades 视角全天零亏损；equity 路径在 14:30 跌破日内线。
    这是 M4 存在的理由：必须判 Breached 并给出精确时刻。"""
    breach_ts = prg(2026, 7, 13, 14, 30)
    res = sim.run(path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 12, 0), 100_000, 96_000),   # 浮亏 4k，未越线
        (breach_ts,               100_000, 94_999),   # < 95k：越线
        (prg(2026, 7, 13, 16, 0), 100_000, 99_000),
        (prg(2026, 7, 13, 22, 0), 100_000, 100_000),  # 收盘回正，balance 全程未动
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=breach_ts)


def test_equity_exactly_at_threshold_is_not_breach(sim):
    """『不得低于』是严格 <：恰好等于阈值（$95k 整）不违规。"""
    res = sim.run(path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 14, 0), 100_000, 95_000),   # == 阈值
        (prg(2026, 7, 13, 22, 0), 100_000, 100_000),
    ]))
    assert isinstance(res, Incomplete)


# ---------- 跨午夜验收用例：新一天阈值锚定 balance，浮亏整体计入 ----------

def test_overnight_floating_loss_counts_against_new_day(sim):
    """day1 已实现 +1k（balance 101k），持仓浮亏 5.5k 过午夜。
    day1 阈值 95k（锚 = 初始 100k）→ 95.5k 不违规；
    day2 锚 = balance 101k → 阈值 96k → 同样的 95.5k 在午夜行即违规。
    若锚是 equity（95.5k → 阈值 90.5k）则不会违规——锚定 balance 是关键。"""
    midnight = prg(2026, 7, 14, 0, 0)
    res = sim.run(path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 15, 0), 101_000, 101_000),  # 平仓 +1k
        (prg(2026, 7, 13, 23, 59), 101_000, 95_500),  # 浮亏 5.5k，day1 未违规
        (midnight,                 101_000, 95_500),  # day2 阈值 96k → 违规
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=midnight)


def test_midnight_swap_shifts_anchor(sim):
    """午夜行计提 swap −200 使 balance 变为 99.8k，day2 阈值随之降为
    94.8k：equity 94.9k 不违规（若锚仍是 100k → 阈值 95k 就会误判），
    94.79k 才违规。swap/佣金改变计数的验收用例。"""
    res = sim.run(path([
        (prg(2026, 1, 12, 10, 0), 100_000, 100_000),
        (prg(2026, 1, 12, 22, 0), 100_000, 96_000),
        (prg(2026, 1, 13, 0, 0), 99_800, 95_800),    # swap −200 计入锚
        (prg(2026, 1, 13, 3, 0), 99_800, 94_900),    # ≥ 94.8k：不违规
        (prg(2026, 1, 13, 4, 0), 99_800, 94_799),    # < 94.8k：违规
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=prg(2026, 1, 13, 4, 0))


# ---------- 日内重置时点：布拉格午夜的 DST 两侧与跳变日 ----------

def _reset_shift_case(sim, pre_ts, boundary_ts, post_ts):
    """日内亏损在旧阈值(95k, 锚 100k)下安全、在跨界后新阈值(94k, 锚 99k)
    下也安全、再往下才违规——三行依次卡出 reset 精确时点。"""
    res = sim.run(path([
        (pre_ts - 3_600_000 * 8, 100_000, 100_000),
        (pre_ts - 3_600_000 * 4, 99_000, 99_000),     # 平仓 −1k
        (pre_ts,     99_000, 95_200),   # 旧日阈值 95k → 不违规
        (boundary_ts, 99_000, 94_500),  # 新一天（锚 99k → 阈值 94k）→ 不违规；
                                        # 若 reset 未发生（阈值仍 95k）则误判违规
        (post_ts,    99_000, 93_900),   # < 94k → 违规
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=post_ts)


def test_reset_at_prague_midnight_winter_cet(sim):
    # CET（UTC+1）：布拉格午夜 = 23:00 UTC
    assert prg(2026, 1, 14, 0, 0) == utc(2026, 1, 13, 23, 0)
    _reset_shift_case(sim, utc(2026, 1, 13, 22, 30),
                      utc(2026, 1, 13, 23, 0), utc(2026, 1, 13, 23, 30))


def test_reset_at_prague_midnight_summer_cest(sim):
    # CEST（UTC+2）：布拉格午夜 = 22:00 UTC
    assert prg(2026, 7, 14, 0, 0) == utc(2026, 7, 13, 22, 0)
    _reset_shift_case(sim, utc(2026, 7, 13, 21, 30),
                      utc(2026, 7, 13, 22, 0), utc(2026, 7, 13, 22, 30))


def test_reset_across_spring_dst_transition(sim):
    """2026-03-29 春季跳变（CET→CEST，23h 日）：3-29 的午夜在 3-28
    23:00 UTC，3-30 的午夜提前到 3-29 22:00 UTC。"""
    assert prg(2026, 3, 29, 0, 0) == utc(2026, 3, 28, 23, 0)
    assert prg(2026, 3, 30, 0, 0) == utc(2026, 3, 29, 22, 0)
    res = sim.run(path([
        (utc(2026, 3, 28, 12, 0), 100_000, 100_000),
        (utc(2026, 3, 28, 20, 0), 99_000, 99_000),
        (utc(2026, 3, 28, 22, 59), 99_000, 95_200),  # 3-28 日（阈值 95k）
        (utc(2026, 3, 28, 23, 0), 99_000, 94_500),   # 3-29 日开始（锚 99k → 94k）
        (utc(2026, 3, 29, 12, 0), 98_500, 98_500),   # 平仓 −500
        (utc(2026, 3, 29, 21, 59), 98_500, 94_100),  # 仍是 3-29 日：94.1 ≥ 94k
        (utc(2026, 3, 29, 22, 0), 98_500, 93_800),   # 3-30 日开始（锚 98.5k →
                                                     # 93.5k）：不违规；若边界仍按
                                                     # CET（23:00 UTC）则误判违规
        (utc(2026, 3, 29, 22, 30), 98_500, 93_400),  # < 93.5k → 违规
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=utc(2026, 3, 29, 22, 30))


def test_reset_across_autumn_dst_transition(sim):
    """2026-10-25 秋季跳变（CEST→CET，25h 日）：10-25 的午夜在 10-24
    22:00 UTC，10-26 的午夜在 10-25 23:00 UTC——10-25 这天有 25 小时，
    22:00–23:00 UTC 仍属 10-25，阈值不得提前重置。"""
    assert prg(2026, 10, 25, 0, 0) == utc(2026, 10, 24, 22, 0)
    assert prg(2026, 10, 26, 0, 0) == utc(2026, 10, 25, 23, 0)
    res = sim.run(path([
        (utc(2026, 10, 24, 12, 0), 100_000, 100_000),
        (utc(2026, 10, 24, 20, 0), 99_000, 99_000),
        (utc(2026, 10, 24, 21, 59), 99_000, 95_200),  # 10-24 日（阈值 95k）
        (utc(2026, 10, 24, 22, 0), 99_000, 94_500),   # 10-25 日开始（CEST 边界）
        (utc(2026, 10, 25, 12, 0), 98_500, 98_500),
        (utc(2026, 10, 25, 22, 30), 98_500, 93_800),  # 25h 日的第 24.5 小时：仍属
                                                      # 10-25（锚 99k → 阈值 94k）
                                                      # → 违规；若边界错按 22:00 UTC
                                                      # 重置（锚 98.5k → 93.5k）
                                                      # 则会漏判
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=utc(2026, 10, 25, 22, 30))


# ---------- counter / limit_basis 口径的独立测试 ----------

def test_counter_is_equity_not_balance(sim):
    """balance 已实现亏损跌破 95k，但持仓浮盈使 equity 在阈值上——
    counter=equity ⇒ 不违规。"""
    res = sim.run(path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 14, 0), 94_900, 96_000),   # balance < 95k，equity ≥
        (prg(2026, 7, 13, 20, 0), 94_900, 96_500),
    ]))
    assert isinstance(res, Incomplete)


def test_daily_amount_from_initial_not_current_balance(sim):
    """balance 涨到 110k 后，日内限额仍是初始资金的 5%（$5k）：
    阈值 105k，equity 104.9k 违规。若按当前 balance 的 5%（5.5k →
    阈值 104.5k）则会漏判。"""
    breach_ts = prg(2026, 7, 14, 14, 0)
    res = sim.run(path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 20, 0), 110_000, 110_000),  # day1 平仓 +10k
        (prg(2026, 7, 14, 10, 0), 110_000, 110_000),  # day2 锚 = 110k
        (breach_ts,               110_000, 104_900),  # < 105k → 违规
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=breach_ts)


# ---------- 总亏损（static） ----------

def test_total_loss_static_breach_and_boundary(sim):
    """多日阴跌使日内线降到总线之下后，触发的是 max_total_loss；
    恰好 90k 不违规，89_999 违规。"""
    rows = [
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 20, 0), 97_000, 97_000),   # day1 −3k
        (prg(2026, 7, 14, 20, 0), 94_000, 94_000),   # day2 −3k（阈值 92k）
        (prg(2026, 7, 15, 10, 0), 94_000, 90_000),   # day3 日内线 89k < 总线 90k；
                                                     # equity == 90k：不违规
    ]
    assert isinstance(sim.run(path(rows)), Incomplete)
    breach_ts = prg(2026, 7, 15, 12, 0)
    res = sim.run(path(rows + [(breach_ts, 94_000, 89_999)]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_TOTAL_LOSS,
                           ts_utc_ms=breach_ts)


def test_total_loss_is_static_not_trailing(sim):
    """balance 升到 120k 后回撤到 106k（较峰值 −14k）：trailing 10% 会
    违规，static（任一时刻 equity ≥ 90k）不违规。逐日小步回撤避开日内线。"""
    res = sim.run(path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 20, 0), 120_000, 120_000),  # +20k
        (prg(2026, 7, 14, 20, 0), 116_000, 116_000),  # 锚 120k，阈值 115k
        (prg(2026, 7, 15, 20, 0), 112_000, 112_000),  # 锚 116k，阈值 111k
        (prg(2026, 7, 16, 20, 0), 108_000, 108_000),  # 锚 112k，阈值 107k
        (prg(2026, 7, 17, 20, 0), 106_000, 106_000),  # 锚 108k，阈值 103k
    ]))
    assert isinstance(res, Incomplete)   # 未违规（且 balance ≥ 110k 已不成立）


def test_same_row_crossing_both_reports_higher_threshold_rule(sim):
    """单行直插两线之下：日内线（95k）高于总线（90k），先被跌破的是
    日内线 → 报 max_daily_loss。"""
    breach_ts = prg(2026, 7, 13, 12, 0)
    res = sim.run(path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (breach_ts, 100_000, 89_000),
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=breach_ts)


# ---------- profit_target / min_trading_days / Incomplete 语义 ----------

def _win_path(daily_gain=3_000, days=4, y=2026, m=7, d0=13):
    rows = [(prg(y, m, d0, 9, 0), 100_000, 100_000)]
    bal = 100_000
    for k in range(days):
        bal += daily_gain
        rows.append((prg(y, m, d0 + k, 12, 0), bal, bal))
    return rows


def test_passed_at_first_qualifying_row(sim):
    rows = _win_path()   # 4 天各 +3k：day4 12:00 时 bal 112k ≥ 110k 且满 4 交易日
    res = sim.run(path(rows))
    assert res == Passed(phase="phase1", ts_utc_ms=prg(2026, 7, 16, 12, 0),
                         trading_days=4)


def test_target_without_min_days_is_incomplete(sim):
    res = sim.run(path([
        (prg(2026, 7, 13, 9, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 12, 0), 111_000, 111_000),  # 1 个交易日就达标
        (prg(2026, 7, 14, 12, 0), 111_000, 111_000),  # 次日无交易
    ]))
    assert res == Incomplete(phase="phase1",
                             reasons=("min_trading_days_not_met",))


def test_min_days_without_target_is_incomplete(sim):
    res = sim.run(path(_win_path(daily_gain=1_000)))   # 4 交易日仅 +4k
    assert res == Incomplete(phase="phase1",
                             reasons=("profit_target_not_reached",))


def test_target_reached_but_open_position_at_end(sim):
    rows = _win_path()[:-1]
    rows.append((prg(2026, 7, 16, 12, 0), 112_000, 111_500))   # 达标但有持仓
    res = sim.run(path(rows))
    assert res == Incomplete(phase="phase1", reasons=("open_position_at_end",))


def test_pass_then_later_drawdown_still_passed(sim):
    rows = _win_path()
    rows.append((prg(2026, 7, 17, 12, 0), 112_000, 80_000))   # 通过后的暴跌不算
    res = sim.run(path(rows))
    assert isinstance(res, Passed) and res.ts_utc_ms == prg(2026, 7, 16, 12, 0)


def test_breach_before_target_wins(sim):
    rows = [(prg(2026, 7, 13, 9, 0), 100_000, 100_000),
            (prg(2026, 7, 13, 11, 0), 100_000, 94_000)]   # day1 即违规
    rows += _win_path()[1:]
    res = sim.run(path(sorted(rows)))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=prg(2026, 7, 13, 11, 0))


def test_equity_only_day_is_not_a_trading_day(sim):
    """第 2 天只有 equity 波动、balance 未变 → 不计交易日：
    4 个日历日只有 3 个交易日，达标仍 Incomplete。"""
    res = sim.run(path([
        (prg(2026, 7, 13, 9, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 12, 0), 104_000, 104_000),
        (prg(2026, 7, 14, 12, 0), 104_000, 103_000),   # 仅浮动，非交易日
        (prg(2026, 7, 15, 12, 0), 108_000, 108_000),
        (prg(2026, 7, 16, 12, 0), 112_000, 112_000),
    ]))
    assert res == Incomplete(phase="phase1",
                             reasons=("min_trading_days_not_met",))


def test_commission_only_change_counts_trading_day(sim):
    """佣金开仓即入账（fm-1.4.0）：每天 −$5 的 balance 变化即计交易日，
    4 天后唯一缺口是利润目标。"""
    rows = [(prg(2026, 7, 13, 9, 0), 100_000 * USD, 100_000 * USD)]
    bal = 100_000 * USD
    for k in range(4):
        bal -= 5 * USD
        rows.append((prg(2026, 7, 13 + k, 12, 0), bal, bal))
    df = pl.DataFrame(
        {"ts_utc_ms": [r[0] for r in rows],
         "balance_micro_usd": [r[1] for r in rows],
         "equity_micro_usd": [r[2] for r in rows]},
        schema={"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
                "equity_micro_usd": pl.Int64})
    assert sim.run(df) == Incomplete(phase="phase1",
                                     reasons=("profit_target_not_reached",))


def test_phase_selection(sim):
    rows = _win_path(daily_gain=1_500)   # 4 天 +6k：过 phase2（5%）不过 phase1
    assert isinstance(sim.run(path(rows)), Incomplete)            # 默认 phase1
    res2 = sim.run(path(rows), phase="phase2")
    assert res2 == Passed(phase="phase2", ts_utc_ms=prg(2026, 7, 16, 12, 0),
                          trading_days=4)
    with pytest.raises(KeyError):
        sim.run(path(rows), phase="funded")


# ---------- 输入 fail-closed ----------

def test_input_validation(sim):
    good = path([(prg(2026, 7, 13, 10, 0), 100_000, 100_000)])
    with pytest.raises(AccountPathError):
        sim.run(good.clear())                                    # 空路径
    with pytest.raises(AccountPathError):
        sim.run(pl.concat([good, good]))                         # ts 重复
    with pytest.raises(AccountPathError):
        sim.run(good.drop("equity_micro_usd"))                   # 缺列
    with pytest.raises(AccountPathError):
        sim.run(good.with_columns(
            pl.col("balance_micro_usd").cast(pl.Float64)))       # 浮点域拒绝
    with pytest.raises(AccountPathError):
        sim.run(good.with_columns(
            pl.lit(None, dtype=pl.Int64).alias("equity_micro_usd")))   # null
    with pytest.raises(AccountPathError):
        sim.run(good, initial_balance_micro_usd=0)               # 非正初始资金
    with pytest.raises(AccountPathError):
        sim.run(good, initial_balance_micro_usd=1.5)             # 非 int


def test_explicit_initial_balance_overrides_first_row(sim):
    """路径不从开局态开始：显式 initial 决定全部限额基数。
    首行 balance 98k、equity 直接 94.9k：以 initial=100k 计，
    day1 锚是 reset 时刻 balance=initial（首行在 reset 之后）？——
    不：锚取『最后一条 ts ≤ reset 的行』，路径起点之前没有行，
    锚回退为 initial 100k → 阈值 95k → 94.9k 违规。"""
    ts0 = prg(2026, 7, 13, 10, 0)
    res = sim.run(path([(ts0, 98_000, 94_900)]),
                  initial_balance_micro_usd=INITIAL)
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=ts0)
