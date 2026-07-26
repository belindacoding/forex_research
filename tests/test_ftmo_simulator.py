"""ChallengeSimulator 验收测试（M4，PROJECT_SPEC.md §7.8 / §10 M4）。

金额一律以 micro USD 整数构造（USD = 1_000_000 micro）；时刻一律经
tz-aware datetime → engine.clock 换算，不手写 UTC 偏移。
标准 ruleset：初始 $100k，日内 5%（$5k）、总 10%（$10k）、
phase1 目标 10%（$10k）、min_trading_days 4。

M4 二审（2026-07-26）契约：路径除 (ts, balance, equity) 外必须携带
open_position_count（判 Passed），min_trading_days > 0 时还必须携带
open_fill_count（判交易日）；balance 变化与 equity == balance 两个
代理口径均被否决，见本文件回归段。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import pytest
import yaml

from engine.clock.timebase import dt_to_utc_ms
from engine.ftmo import (AccountPathError, Breached, ChallengeSimulator,
                         Incomplete, Passed, RULE_MAX_DAILY_LOSS,
                         RULE_MAX_TOTAL_LOSS, Ruleset, load_ruleset)

REPO = Path(__file__).resolve().parents[1]
CANONICAL = REPO / "rulesets" / "ftmo_challenge_2026_two_step_standard.yaml"
PRG = ZoneInfo("Europe/Prague")
USD = 1_000_000

INITIAL = 100_000 * USD


@pytest.fixture(scope="module")
def sim() -> ChallengeSimulator:
    return ChallengeSimulator(load_ruleset(CANONICAL))


def prg(y, m, d, hh=0, mm=0) -> int:
    return dt_to_utc_ms(datetime(y, m, d, hh, mm, tzinfo=PRG))


def utc(y, m, d, hh=0, mm=0) -> int:
    return dt_to_utc_ms(datetime(y, m, d, hh, mm, tzinfo=UTC))


def path(rows: list[tuple]) -> pl.DataFrame:
    """行 = (ts, balance_usd, equity_usd) 或
    (ts, balance_usd, equity_usd, open_fill_count, open_position_count)。
    三元组便捷式：fills=0，pos 按 equity==balance 推 0/1（仅测试构造用，
    引擎口径必须显式给出——这正是二审否决的代理，测试里只用于无关行）。"""
    ts, bal, eq, fills, pos = [], [], [], [], []
    for r in rows:
        assert len(r) in (3, 5), f"行必须是 3 元或 5 元组: {r}"
        ts.append(r[0])
        bal.append(r[1] * USD)
        eq.append(r[2] * USD)
        fills.append(r[3] if len(r) == 5 else 0)
        pos.append(r[4] if len(r) == 5 else (0 if r[2] == r[1] else 1))
    return pl.DataFrame(
        {"ts_utc_ms": ts, "balance_micro_usd": bal, "equity_micro_usd": eq,
         "open_fill_count": fills, "open_position_count": pos},
        schema={"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
                "equity_micro_usd": pl.Int64, "open_fill_count": pl.Int64,
                "open_position_count": pl.Int64})


def _run(sim_, df, **kw):
    """测试便捷层：本文件构造的路径都是真实挑战开局，故可信声明
    （challenge_start_ts / initial）直接取首行——四审的截断复现测试
    刻意不走本函数、显式传入不一致的声明。"""
    return sim_.run(
        df,
        challenge_start_ts_utc_ms=int(df["ts_utc_ms"][0]) if df.height else 0,
        initial_balance_micro_usd=(int(df["balance_micro_usd"][0])
                                   if df.height else 1),
        **kw)


# ---------- 核心验收用例：盘中浮亏越线、收盘前回正 ----------

def test_intraday_floating_breach_recovered_before_close(sim):
    """closed-trades 视角全天零亏损；equity 路径在 14:30 跌破日内线。
    这是 M4 存在的理由：必须判 Breached 并给出精确时刻。"""
    breach_ts = prg(2026, 7, 13, 14, 30)
    res = _run(sim, path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 12, 0), 100_000, 96_000, 1, 1),   # 开仓浮亏 4k
        (breach_ts,               100_000, 94_999, 0, 1),   # < 95k：越线
        (prg(2026, 7, 13, 16, 0), 100_000, 99_000, 0, 1),
        (prg(2026, 7, 13, 22, 0), 100_000, 100_000, 0, 0),  # 收盘回正
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=breach_ts)


def test_equity_exactly_at_threshold_is_not_breach(sim):
    """『不得低于』是严格 <：恰好等于阈值（$95k 整）不违规。"""
    res = _run(sim, path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 14, 0), 100_000, 95_000, 1, 1),   # == 阈值
        (prg(2026, 7, 13, 22, 0), 100_000, 100_000, 0, 0),
    ]))
    assert isinstance(res, Incomplete)


# ---------- 跨午夜验收用例：新一天阈值锚定 balance，浮亏整体计入 ----------

def test_overnight_floating_loss_counts_against_new_day(sim):
    """day1 已实现 +1k（balance 101k），持仓浮亏 5.5k 过午夜。
    day1 阈值 95k（锚 = 初始 100k）→ 95.5k 不违规；
    day2 锚 = balance 101k → 阈值 96k → 同样的 95.5k 在午夜行即违规。
    若锚是 equity（95.5k → 阈值 90.5k）则不会违规——锚定 balance 是关键。"""
    midnight = prg(2026, 7, 14, 0, 0)
    res = _run(sim, path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 15, 0), 101_000, 101_000, 1, 0),  # 平仓 +1k
        (prg(2026, 7, 13, 23, 59), 101_000, 95_500, 1, 1),  # 再开仓浮亏 5.5k
        (midnight,                 101_000, 95_500, 0, 1),  # day2 阈值 96k → 违规
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=midnight)


def test_midnight_swap_shifts_anchor(sim):
    """午夜行计提 swap −200 使 balance 变为 99.8k，day2 阈值随之降为
    94.8k：equity 94.9k 不违规（若锚仍是 100k → 阈值 95k 就会误判），
    94.79k 才违规。swap/佣金计提改变计数的验收用例。"""
    res = _run(sim, path([
        (prg(2026, 1, 12, 10, 0), 100_000, 100_000),
        (prg(2026, 1, 12, 22, 0), 100_000, 96_000, 1, 1),
        (prg(2026, 1, 13, 0, 0), 99_800, 95_800, 0, 1),    # swap −200 计入锚
        (prg(2026, 1, 13, 3, 0), 99_800, 94_900, 0, 1),    # ≥ 94.8k：不违规
        (prg(2026, 1, 13, 4, 0), 99_800, 94_799, 0, 1),    # < 94.8k：违规
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=prg(2026, 1, 13, 4, 0))


# ---------- 日内重置时点：布拉格午夜的 DST 两侧与跳变日 ----------

def _reset_shift_case(sim, pre_ts, boundary_ts, post_ts):
    """日内亏损在旧阈值(95k, 锚 100k)下安全、在跨界后新阈值(94k, 锚 99k)
    下也安全、再往下才违规——三行依次卡出 reset 精确时点。"""
    res = _run(sim, path([
        (pre_ts - 3_600_000 * 8, 100_000, 100_000),
        (pre_ts - 3_600_000 * 4, 99_000, 99_000, 1, 0),   # 平仓 −1k
        (pre_ts,     99_000, 95_200, 1, 1),  # 旧日阈值 95k → 不违规
        (boundary_ts, 99_000, 94_500, 0, 1), # 新一天（锚 99k → 阈值 94k）→ 不违规；
                                             # 若 reset 未发生（阈值仍 95k）则误判违规
        (post_ts,    99_000, 93_900, 0, 1),  # < 94k → 违规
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
    res = _run(sim, path([
        (utc(2026, 3, 28, 12, 0), 100_000, 100_000),
        (utc(2026, 3, 28, 20, 0), 99_000, 99_000, 1, 0),
        (utc(2026, 3, 28, 22, 59), 99_000, 95_200, 1, 1),   # 3-28 日（阈值 95k）
        (utc(2026, 3, 28, 23, 0), 99_000, 94_500, 0, 1),    # 3-29 日开始（锚 99k → 94k）
        (utc(2026, 3, 29, 12, 0), 98_500, 98_500, 0, 0),    # 平仓 −500
        (utc(2026, 3, 29, 21, 0), 98_500, 94_100, 1, 1),    # 仍是 3-29 日：94.1 ≥ 94k
        (utc(2026, 3, 29, 22, 0), 98_500, 93_800, 0, 1),    # 3-30 日开始（锚 98.5k →
                                                            # 93.5k）：不违规；若边界仍按
                                                            # CET（23:00 UTC）则误判违规
        (utc(2026, 3, 29, 22, 30), 98_500, 93_400, 0, 1),   # < 93.5k → 违规
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=utc(2026, 3, 29, 22, 30))


def test_reset_across_autumn_dst_transition(sim):
    """2026-10-25 秋季跳变（CEST→CET，25h 日）：10-25 的午夜在 10-24
    22:00 UTC，10-26 的午夜在 10-25 23:00 UTC——10-25 这天有 25 小时，
    22:00–23:00 UTC 仍属 10-25，阈值不得提前重置。"""
    assert prg(2026, 10, 25, 0, 0) == utc(2026, 10, 24, 22, 0)
    assert prg(2026, 10, 26, 0, 0) == utc(2026, 10, 25, 23, 0)
    res = _run(sim, path([
        (utc(2026, 10, 24, 12, 0), 100_000, 100_000),
        (utc(2026, 10, 24, 20, 0), 99_000, 99_000, 1, 0),
        (utc(2026, 10, 24, 21, 59), 99_000, 95_200, 1, 1),  # 10-24 日（阈值 95k）
        (utc(2026, 10, 24, 22, 0), 99_000, 94_500, 0, 1),   # 10-25 日开始（CEST 边界）
        (utc(2026, 10, 25, 12, 0), 98_500, 98_500, 0, 0),
        (utc(2026, 10, 25, 22, 30), 98_500, 93_800, 1, 1),  # 25h 日的第 24.5 小时：仍属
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
    res = _run(sim, path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 14, 0), 94_900, 96_000, 1, 1),   # balance < 95k，equity ≥
        (prg(2026, 7, 13, 20, 0), 94_900, 96_500, 0, 1),
    ]))
    assert isinstance(res, Incomplete)


def test_daily_amount_from_initial_not_current_balance(sim):
    """balance 涨到 110k 后，日内限额仍是初始资金的 5%（$5k）：
    阈值 105k，equity 104.9k 违规。若按当前 balance 的 5%（5.5k →
    阈值 104.5k）则会漏判。"""
    breach_ts = prg(2026, 7, 14, 14, 0)
    res = _run(sim, path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 20, 0), 110_000, 110_000, 1, 0),  # day1 平仓 +10k
        (prg(2026, 7, 14, 10, 0), 110_000, 110_000, 1, 1),  # day2 锚 = 110k
        (breach_ts,               110_000, 104_900, 0, 1),  # < 105k → 违规
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=breach_ts)


# ---------- 总亏损（static） ----------

def test_total_loss_static_breach_and_boundary(sim):
    """多日阴跌使日内线降到总线之下后，触发的是 max_total_loss；
    恰好 90k 不违规，89_999 违规。"""
    rows = [
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 20, 0), 97_000, 97_000, 1, 0),   # day1 −3k
        (prg(2026, 7, 14, 20, 0), 94_000, 94_000, 1, 0),   # day2 −3k（阈值 92k）
        (prg(2026, 7, 15, 10, 0), 94_000, 90_000, 1, 1),   # day3 日内线 89k < 总线 90k；
                                                           # equity == 90k：不违规
    ]
    assert isinstance(_run(sim, path(rows)), Incomplete)
    breach_ts = prg(2026, 7, 15, 12, 0)
    res = _run(sim, path(rows + [(breach_ts, 94_000, 89_999, 0, 1)]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_TOTAL_LOSS,
                           ts_utc_ms=breach_ts)


def test_total_loss_is_static_not_trailing(sim):
    """balance 升到 120k 后回撤到 106k（较峰值 −14k）：trailing 10% 会
    违规，static（任一时刻 equity ≥ 90k）不违规。逐日小步回撤避开日内线。"""
    res = _run(sim, path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 20, 0), 120_000, 120_000, 1, 0),  # +20k
        (prg(2026, 7, 14, 20, 0), 116_000, 116_000, 1, 0),  # 锚 120k，阈值 115k
        (prg(2026, 7, 15, 20, 0), 112_000, 112_000, 1, 0),  # 锚 116k，阈值 111k
        (prg(2026, 7, 16, 20, 0), 108_000, 108_000, 1, 0),  # 锚 112k，阈值 107k
        (prg(2026, 7, 17, 20, 0), 106_000, 106_000, 1, 0),  # 锚 108k，阈值 103k
    ]))
    assert isinstance(res, Incomplete)   # 未违规（且 balance ≥ 110k 已不成立）


def test_same_row_crossing_both_reports_higher_threshold_rule(sim):
    """单行直插两线之下：日内线（95k）高于总线（90k），先被跌破的是
    日内线 → 报 max_daily_loss。"""
    breach_ts = prg(2026, 7, 13, 12, 0)
    res = _run(sim, path([
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (breach_ts, 100_000, 89_000, 1, 1),
    ]))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=breach_ts)


# ---------- profit_target / min_trading_days / Incomplete 语义 ----------

def _win_path(daily_gain=3_000, days=4, y=2026, m=7, d0=13):
    """每天一笔开+平的盈利交易：12:00 行携带 open fill、收平仓。"""
    rows = [(prg(y, m, d0, 9, 0), 100_000, 100_000)]
    bal = 100_000
    for k in range(days):
        bal += daily_gain
        rows.append((prg(y, m, d0 + k, 12, 0), bal, bal, 1, 0))
    return rows


def test_passed_at_first_qualifying_row(sim):
    rows = _win_path()   # 4 天各 +3k：day4 12:00 时 bal 112k ≥ 110k 且满 4 交易日
    res = _run(sim, path(rows))
    assert res == Passed(phase="phase1", ts_utc_ms=prg(2026, 7, 16, 12, 0),
                         trading_days=4)


def test_target_without_min_days_is_incomplete(sim):
    res = _run(sim, path([
        (prg(2026, 7, 13, 9, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 12, 0), 111_000, 111_000, 1, 0),  # 1 个交易日就达标
        (prg(2026, 7, 14, 12, 0), 111_000, 111_000, 0, 0),  # 次日无交易
    ]))
    assert res == Incomplete(phase="phase1",
                             reasons=("min_trading_days_not_met",))


def test_min_days_without_target_is_incomplete(sim):
    res = _run(sim, path(_win_path(daily_gain=1_000)))   # 4 交易日仅 +4k
    assert res == Incomplete(phase="phase1",
                             reasons=("profit_target_not_reached",))


def test_target_reached_but_open_position_at_end(sim):
    rows = _win_path()[:-1]
    rows.append((prg(2026, 7, 16, 12, 0), 112_000, 111_500, 1, 1))  # 达标但有持仓
    res = _run(sim, path(rows))
    assert res == Incomplete(phase="phase1", reasons=("open_position_at_end",))


def test_pass_then_later_drawdown_still_passed(sim):
    rows = _win_path()
    rows.append((prg(2026, 7, 17, 12, 0), 112_000, 80_000, 1, 1))  # 通过后的暴跌不算
    res = _run(sim, path(rows))
    assert isinstance(res, Passed) and res.ts_utc_ms == prg(2026, 7, 16, 12, 0)


def test_breach_before_target_wins(sim):
    rows = [(prg(2026, 7, 13, 9, 0), 100_000, 100_000),
            (prg(2026, 7, 13, 11, 0), 100_000, 94_000, 1, 1)]   # day1 即违规
    rows += _win_path()[1:]
    res = _run(sim, path(sorted(rows)))
    assert res == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                           ts_utc_ms=prg(2026, 7, 13, 11, 0))


def test_phase_selection(sim):
    rows = _win_path(daily_gain=1_500)   # 4 天 +6k：过 phase2（5%）不过 phase1
    assert isinstance(_run(sim, path(rows)), Incomplete)            # 默认 phase1
    res2 = _run(sim, path(rows), phase="phase2")
    assert res2 == Passed(phase="phase2", ts_utc_ms=prg(2026, 7, 16, 12, 0),
                          trading_days=4)
    with pytest.raises(KeyError):
        _run(sim, path(rows), phase="funded")


# ---------- M4 二审回归：交易日 = accepted open fill（否决 balance 代理） ----------

def _ruleset_with_min_days(n: int) -> Ruleset:
    raw = yaml.safe_load(CANONICAL.read_text(encoding="utf-8"))
    for ph in raw["phases"]:
        ph["min_trading_days"] = n
    return Ruleset.model_validate(raw)


def test_close_only_day_is_not_a_trading_day():
    """二审复现用例：Day1 开仓，Day2 仅平仓（balance 因平仓盈亏与佣金
    变化）。FTMO 口径 Day2 不计交易日——balance 变化代理会把两天都计入
    并在 min_trading_days=2 下错误返回 Passed(trading_days=2)。"""
    sim2 = ChallengeSimulator(_ruleset_with_min_days(2))
    res = _run(sim2, path([
        (prg(2026, 7, 13, 9, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 12, 0), 99_995, 100_500, 1, 1),   # 开仓，佣金 −5
        (prg(2026, 7, 14, 12, 0), 111_000, 111_000, 0, 0),  # 仅平仓，达标
        (prg(2026, 7, 14, 20, 0), 111_000, 111_000, 0, 0),
    ]))
    assert res == Incomplete(phase="phase1",
                             reasons=("min_trading_days_not_met",))


def test_open_fill_counts_even_without_balance_change(sim):
    """反方向漏计：零佣金开仓（balance 全程不变）也必须计交易日。
    4 天各有 open fill、balance 恒 100k → 唯一缺口是利润目标。"""
    res = _run(sim, path([
        (prg(2026, 7, 13, 9, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 12, 0), 100_000, 99_900, 1, 1),
        (prg(2026, 7, 14, 12, 0), 100_000, 99_950, 1, 1),
        (prg(2026, 7, 15, 12, 0), 100_000, 99_900, 1, 1),
        (prg(2026, 7, 16, 12, 0), 100_000, 100_000, 1, 0),  # 全平，零盈亏
    ]))
    assert res == Incomplete(phase="phase1",
                             reasons=("profit_target_not_reached",))


# ---------- M4 二审回归：无持仓 = open_position_count（否决 equity==balance） ----------

def test_flat_equity_with_open_positions_blocks_pass(sim):
    """盈亏恰为零的持仓 / 对冲仓位使 equity == balance——该等式证明
    不了『所有仓位已平』。open_position_count > 0 ⇒ 不得判 Passed；
    真正平掉后才通过。"""
    rows = _win_path()[:-1]
    rows.append((prg(2026, 7, 16, 12, 0), 112_000, 112_000, 1, 2))  # 对冲双仓
    assert _run(sim, path(rows)) == Incomplete(
        phase="phase1", reasons=("open_position_at_end",))
    rows.append((prg(2026, 7, 17, 12, 0), 112_000, 112_000, 0, 0))  # 平掉
    res = _run(sim, path(rows))
    assert res == Passed(phase="phase1", ts_utc_ms=prg(2026, 7, 17, 12, 0),
                         trading_days=4)


# ---------- 事件列 fail-closed ----------

def test_event_columns_fail_closed(sim):
    good = path([(prg(2026, 7, 13, 10, 0), 100_000, 100_000)])
    with pytest.raises(AccountPathError, match="open_position_count"):
        _run(sim, good.drop("open_position_count", "open_fill_count"))
    with pytest.raises(AccountPathError, match="open_fill_count"):
        _run(sim, good.drop("open_fill_count"))     # min_trading_days=4 > 0
    with pytest.raises(AccountPathError, match="自相矛盾"):
        _run(sim, good.with_columns(                 # pos==0 但 equity != balance
            pl.lit(99_000 * USD, dtype=pl.Int64).alias("equity_micro_usd")))
    with pytest.raises(AccountPathError, match="负值"):
        _run(sim, good.with_columns(
            pl.lit(-1, dtype=pl.Int64).alias("open_fill_count")))
    with pytest.raises(AccountPathError, match="负值"):
        _run(sim, good.with_columns(
            pl.lit(-1, dtype=pl.Int64).alias("open_position_count")))


def test_min_trading_days_zero_allows_missing_fills():
    """min_trading_days == 0 时 open_fill_count 可缺省（交易日不参与判定），
    open_position_count 仍必需。"""
    sim0 = ChallengeSimulator(_ruleset_with_min_days(0))
    df = path([(prg(2026, 7, 13, 9, 0), 100_000, 100_000),
               (prg(2026, 7, 13, 12, 0), 111_000, 111_000, 1, 0)])
    res = _run(sim0, df.drop("open_fill_count"))
    assert res == Passed(phase="phase1", ts_utc_ms=prg(2026, 7, 13, 12, 0),
                         trading_days=0)
    with pytest.raises(AccountPathError, match="open_position_count"):
        _run(sim0, df.drop("open_fill_count", "open_position_count"))


# ---------- 输入 fail-closed（核心三列） ----------

def test_input_validation(sim):
    good = path([(prg(2026, 7, 13, 10, 0), 100_000, 100_000)])
    with pytest.raises(AccountPathError):
        _run(sim, good.clear())                                    # 空路径
    with pytest.raises(AccountPathError):
        _run(sim, pl.concat([good, good]))                         # ts 重复
    with pytest.raises(AccountPathError):
        _run(sim, good.drop("equity_micro_usd"))                   # 缺列
    with pytest.raises(AccountPathError):
        _run(sim, good.with_columns(
            pl.col("balance_micro_usd").cast(pl.Float64)))       # 浮点域拒绝
    with pytest.raises(AccountPathError):
        _run(sim, good.with_columns(
            pl.lit(None, dtype=pl.Int64).alias("equity_micro_usd")))   # null


# ---------- M4 三审回归：路径必须从 challenge 开局基准行开始 ----------

def test_truncated_path_rejected_fail_closed(sim):
    """三审复现：同一路径完整输入判 Breached，从 Day2 截断后曾变
    Passed——截断路径缺少真实日内锚、既往交易日与既往违规状态。
    首行非开局基准行（pos>0 或 fills>0）一律拒绝，不支持续跑。"""
    rows = [
        (prg(2026, 7, 13, 10, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 15, 0), 101_000, 101_000, 1, 0),
        (prg(2026, 7, 13, 23, 59), 101_000, 95_500, 1, 1),
        (prg(2026, 7, 14, 0, 0), 101_000, 95_500, 0, 1),    # 完整路径在此违规
        (prg(2026, 7, 14, 12, 0), 101_000, 101_000, 0, 0),
    ]
    assert isinstance(_run(sim, path(rows)), Breached)
    with pytest.raises(AccountPathError, match="开局基准行"):
        _run(sim, path(rows[3:]))                     # 从 Day2 截断：首行 pos=1
    with pytest.raises(AccountPathError, match="开局基准行"):
        _run(sim, path([(prg(2026, 7, 13, 10, 0), 100_000, 100_000, 1, 0)]))
                                                    # 首行即有 open fill
    with pytest.raises(TypeError):
        sim.run(path(rows))                 # 可信声明是必填项（M4 四审）


def test_flat_truncation_cannot_fake_challenge_start(sim):
    """四审复现：Day1 跌破日损（Breached）→ 回正平仓 → 从 flat 行截断
    再接 4 个盈利交易日。截断路径的行值（fills=0、pos=0、bal==eq）
    与真实开局完全同形，曾判 Passed(trading_days=4)——行值自身无法
    证明『这是第一行』。判定必须携带来自 run/meta 的可信
    challenge_start_ts + initial_balance，与首行不符即拒绝。"""
    day1 = [
        (prg(2026, 7, 13, 9, 0), 100_000, 100_000),
        (prg(2026, 7, 13, 11, 0), 100_000, 94_000, 1, 1),   # 跌破日损 95k
        (prg(2026, 7, 13, 20, 0), 100_000, 100_000, 0, 0),  # 回正平仓（零佣金）
    ]
    tail = [(prg(2026, 7, 13 + k, 12, 0), 100_000 + 3_000 * k, 100_000 + 3_000 * k,
             1, 0) for k in range(1, 5)]                    # 4 个盈利交易日
    full = path(day1 + tail)
    assert _run(sim, full) == Breached(phase="phase1", rule=RULE_MAX_DAILY_LOSS,
                                       ts_utc_ms=prg(2026, 7, 13, 11, 0))
    truncated = path([day1[2]] + tail)   # 从 flat 行起，行值酷似新挑战
    # 用真实 run/meta 的声明判定：首行时刻 ≠ challenge_start → 拒绝
    with pytest.raises(AccountPathError, match="challenge_start"):
        sim.run(truncated, challenge_start_ts_utc_ms=prg(2026, 7, 13, 9, 0),
                initial_balance_micro_usd=INITIAL)
    # 声明与首行 balance 不符同样拒绝（截断点 balance 已非初始资金时）
    with pytest.raises(AccountPathError, match="初始资金"):
        sim.run(truncated, challenge_start_ts_utc_ms=prg(2026, 7, 13, 20, 0),
                initial_balance_micro_usd=90_000 * USD)
    # 声明本身的类型 fail-closed：bool/float 拒绝
    with pytest.raises(AccountPathError, match="可信声明"):
        sim.run(full, challenge_start_ts_utc_ms=1.5,
                initial_balance_micro_usd=INITIAL)
    with pytest.raises(AccountPathError, match="可信声明"):
        sim.run(full, challenge_start_ts_utc_ms=prg(2026, 7, 13, 9, 0),
                initial_balance_micro_usd=True)
