"""MonteCarloChallenge 验收测试（M4，§8.4：block bootstrap + 路径级重放）。

M4 三审（2026-07-26）回归：flat-to-flat episode 原子重采样（阶段不得
继承池外仓位/收益）、可交易日槽接入市场假日日历、非交易日剖面
fail-closed、午夜跳变保真（二审）、两阶段顺序重放（二审）。
"""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl
import pytest
from pydantic import ValidationError

from engine.clock import MarketHours
from engine.clock.timebase import dt_to_utc_ms
from engine.ftmo import (AccountPathError, MonteCarloChallenge,
                         MonteCarloConfig, Ruleset, load_ruleset, ruleset_hash)
from engine.ftmo.montecarlo import sample_day_indices

REPO = Path(__file__).resolve().parents[1]
PRG = ZoneInfo("Europe/Prague")
USD = 1_000_000

# COMEX 锚定贵金属日历（symbols/XAUUSD.yaml 的 maintenance_break 口径）
MH = MarketHours(ZoneInfo("America/New_York"), time(17, 0), time(18, 0))

_COLS = {"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
         "equity_micro_usd": pl.Int64, "open_fill_count": pl.Int64,
         "open_position_count": pl.Int64}


@pytest.fixture(scope="module")
def rs():
    return load_ruleset(
        REPO / "rulesets" / "ftmo_challenge_2026_two_step_standard.yaml")


def prg(d, hh, mm=0):
    return dt_to_utc_ms(datetime(2026, 1, d, hh, mm, tzinfo=PRG))


def _df(rows) -> pl.DataFrame:
    """rows: (ts, bal_usd, eq_usd, fills, pos)。"""
    return pl.DataFrame(
        {"ts_utc_ms": [r[0] for r in rows],
         "balance_micro_usd": [r[1] * USD for r in rows],
         "equity_micro_usd": [r[2] * USD for r in rows],
         "open_fill_count": [r[3] for r in rows],
         "open_position_count": [r[4] for r in rows]}, schema=_COLS)


def _hist_path(day_specs, days=None) -> pl.DataFrame:
    """day_specs: 每个日一个 [(hh, mm, dbal, deq, fills, pos)] 列表，金额为
    相对当日起点 balance 的 USD 偏移。days 缺省取 2026-01-05（周一）起的
    连续**工作日**（周末快照日需显式传日期）。首日前自动加开局基准行。"""
    if days is None:
        days, d = [], 5
        while len(days) < len(day_specs):
            if datetime(2026, 1, d).weekday() < 5:
                days.append(d)
            d += 1
    rows = [(prg(days[0], 8, 0), 100_000, 100_000, 0, 0)]
    bal = 100_000
    for i, spec in enumerate(day_specs):
        for hh, mm, dbal, deq, fills, pos in spec:
            rows.append((prg(days[i], hh, mm), bal + dbal, bal + deq, fills, pos))
        bal += spec[-1][2]   # 日末已实现盈亏链接次日
    return _df(rows)


WIN_DAY = [(9, 0, 0, 0, 0, 0), (12, 0, 3_000, 3_000, 1, 0)]     # 开+平 +3k
LOSS_DAY = [(9, 0, 0, 0, 0, 0), (12, 0, -3_000, -3_000, 1, 0)]  # 开+平 −3k
TRAP_DAY = [(9, 0, 0, 0, 0, 0), (12, 0, 0, -5_500, 1, 1),       # 盘中浮亏 5.5k
            (18, 0, 0, 0, 0, 0)]                                # 回正平仓，日级收益 0


def _cfg(**kw) -> MonteCarloConfig:
    base = dict(n_paths=50, horizon_days=6, block_len_mean_days=2.0, seed=7)
    base.update(kw)
    return MonteCarloConfig(**base)


def _mc(rs, hist, cfg) -> MonteCarloChallenge:
    return MonteCarloChallenge(rs, hist, cfg, MH)


# ---------- 核心：路径级重放保留日内 equity 形状 ----------

def test_intraday_shape_survives_resampling(rs):
    """每个历史日的日级收益都是 0，但日内浮亏越过日内限制。对日收益
    标量做 bootstrap 的实现永远不会违规——路径级重放必须 100% 违规。
    这就是 §8.4 要求路径级重放的理由。"""
    rep = _mc(rs, _hist_path([TRAP_DAY] * 10), _cfg()).report()
    p1 = rep["phases"]["phase1"]
    assert p1["pass_rate"] == 0.0 and p1["breach_rate"] == 1.0
    assert p1["breach_by_rule"] == {"max_daily_loss": 1.0}
    # 顺序重放：phase1 全灭 → phase2 从未被模拟
    assert rep["phases"]["phase2"]["n_simulated"] == 0
    assert rep["phases"]["phase2"]["pass_rate"] is None
    assert rep["joint_pass_rate"] == 0.0


def test_all_win_pool_passes_deterministically(rs):
    """全胜日池：任何重抽样都得到同一条路径。可交易日槽日历下
    （2026-01-05 周一开始）：phase1 在第 4 个槽（周四 1-8）通过 → 4 个
    日历日；phase2 从周五 1-9 接续，第 4 个槽是周三 1-14 → 6 个日历日
    （跨周末，二审修正点）；联合 = 1-5 → 1-14 = 10 个日历日。"""
    rep = _mc(rs, _hist_path([WIN_DAY] * 10), _cfg()).report()
    p1, p2 = rep["phases"]["phase1"], rep["phases"]["phase2"]
    assert p1["pass_rate"] == 1.0 and p1["breach_rate"] == 0.0
    assert p1["days_to_pass"]["p50"] == 4.0 and p1["days_to_pass"]["mean"] == 4.0
    assert p2["n_simulated"] == 50 and p2["conditional_on_previous_pass"]
    assert p2["pass_rate"] == 1.0
    assert p2["days_to_pass"]["p50"] == 6.0     # 周五起步 + 周末 = 6 个日历日
    assert rep["joint_pass_rate"] == 1.0
    assert rep["days_to_pass_total"]["p50"] == 10.0


def test_all_loss_pool_breaches_total(rs):
    """全败日池：每日 −3k 平仓、日内不越线；第 4 日累计 −12k 穿过
    static 总线（90k）→ 全部 max_total_loss。"""
    rep = _mc(rs, _hist_path([LOSS_DAY] * 10), _cfg()).report()
    p1 = rep["phases"]["phase1"]
    assert p1["pass_rate"] == 0.0
    assert p1["breach_by_rule"] == {"max_total_loss": 1.0}
    assert rep["phases"]["phase2"]["n_simulated"] == 0
    assert rep["joint_pass_rate"] == 0.0


def test_mixed_pool_sequential_rates(rs):
    rep = _mc(rs, _hist_path([WIN_DAY] * 7 + [TRAP_DAY] * 3),
              _cfg(n_paths=100, horizon_days=8)).report()
    p1, p2 = rep["phases"]["phase1"], rep["phases"]["phase2"]
    assert 0.0 < p1["pass_rate"] < 1.0
    assert p1["pass_rate"] + p1["breach_rate"] + p1["incomplete_rate"] == \
        pytest.approx(1.0)
    # phase2 只在 phase1 通过后模拟（条件通过率）；联合率 = 顺序路径概率
    assert p2["n_simulated"] == round(p1["pass_rate"] * 100)
    assert rep["joint_pass_rate"] == pytest.approx(
        p1["pass_rate"] * p2["pass_rate"])
    assert rep["joint_pass_rate"] <= p1["pass_rate"]


# ---------- 三审回归：flat-to-flat episode，阶段不得继承池外仓位/收益 ----------

def test_flat_to_flat_episode_prevents_position_inheritance(rs):
    """三审复现：Day1 开仓、Day2 平仓 +10k。在任意日边界切块时，从
    Day2 起步的合成路径首行是 pos=1、fills=0，并把 Day1 开的仓的 +10k
    带进新账户（曾错误 Passed 甚至 joint=1.0）。episode 原子化后
    Day1+Day2 永远成对：满 min_trading_days=4 需 4 个 episode = 8 槽，
    通过恒在第 10 个日历日（Jan 5 → Jan 14，含周末）。"""
    hist = _df([
        (prg(5, 8, 0), 100_000, 100_000, 0, 0),     # 开局基准行
        (prg(5, 10, 0), 99_995, 99_995, 1, 1),      # Day1 开仓，佣金 −5
        (prg(6, 12, 0), 110_000, 110_000, 0, 0),    # Day2 平仓，净 +10k
    ])
    mc = _mc(rs, hist, _cfg(n_paths=10, horizon_days=8))
    assert len(mc._episodes) == 1 and len(mc._episodes[0]) == 2   # 原子单位
    rep = mc.report()
    p1 = rep["phases"]["phase1"]
    assert p1["pass_rate"] == 1.0
    assert p1["days_to_pass"]["p10"] == 10.0 and p1["days_to_pass"]["p90"] == 10.0


def test_rebuild_preserves_midnight_balance_jump(rs):
    """二审回归：午夜行 swap −200（balance 100_000 → 99_800）。基准为
    前日末 balance ⇒ 恒等重建：rebuild(episode) ≡ 基准行 + 原路径。"""
    hist = _df([
        (prg(5, 9, 0), 100_000, 100_000, 0, 0),
        (prg(5, 10, 0), 100_000, 100_000, 1, 1),   # 周一开仓（零佣金）
        (prg(5, 22, 0), 100_000, 96_000, 0, 1),
        (prg(6, 0, 0), 99_800, 95_800, 0, 1),      # 恰在午夜：swap −200
        (prg(6, 12, 0), 99_800, 99_800, 0, 0),     # 周二平仓
    ])
    mc = _mc(rs, hist, _cfg(horizon_days=2))
    assert len(mc._episodes) == 1 and len(mc._episodes[0]) == 2
    rebuilt = mc._build_path(0, mc._episodes[0])
    assert rebuilt.slice(1).equals(hist)           # 逐值一致（跳变保真）
    first = rebuilt.row(0)                         # 前置的开局基准行
    assert first[1] == first[2] == 100_000 * USD and first[3] == first[4] == 0


# ---------- 三审回归：可交易日槽与非交易日剖面 ----------

def test_null_weekend_snapshot_does_not_dilute_pool(rs):
    """三审复现：一条无经济内容的周六快照曾把通过率 1.00 → 0.47。
    纯快照非交易日剔除后，report 与不含它时逐值一致。"""
    base = _mc(rs, _hist_path([WIN_DAY] * 5), _cfg()).report()
    rep = _mc(rs, _hist_path([WIN_DAY] * 5 + [[(12, 0, 0, 0, 0, 0)]],
                             days=[5, 6, 7, 8, 9, 10]),   # Sat 2026-01-10 快照
              _cfg()).report()
    assert rep["calendar"]["dropped_null_nontradable_days"] == 1
    assert rep["phases"] == base["phases"]
    assert rep["joint_pass_rate"] == base["joint_pass_rate"]
    assert rep["days_to_pass_total"] == base["days_to_pass_total"]


def test_nontradable_day_with_economic_content_rejected(rs):
    """周末/假日剖面含持仓/成交/账户变动：重放语义未实现，fail-closed
    （也覆盖 DST 25 小时日——EU 跳变只发生在周日）。"""
    with pytest.raises(ValueError, match="非交易日"):
        _mc(rs, _hist_path([WIN_DAY] * 5 + [[(12, 0, 0, -100, 0, 1)]],
                           days=[5, 6, 7, 8, 9, 10]), _cfg())


def test_holiday_slots_skipped_good_friday(rs):
    """2026-04-03 Good Friday 全闭市：不得作为可交易槽。每日 +2k 需 5 个
    交易日达标：3-30 起第 5 槽是 4-6（跳过 GF 与周末）→ 8 个日历日；
    若 GF 被当作槽则是 4-3 → 5 天。"""
    assert MH.is_full_close(date(2026, 4, 3))
    gain_day = [(9, 0, 0, 0, 0, 0), (12, 0, 2_000, 2_000, 1, 0)]
    rep = _mc(rs, _hist_path([gain_day] * 10),
              _cfg(sim_start_date=date(2026, 3, 30))).report()
    assert rep["phases"]["phase1"]["days_to_pass"]["p50"] == 8.0
    assert rep["calendar"]["slot_policy"] == "market_open_interval_overlap"


# ---------- 四审回归：右删失 episode 与市场开放区间 ----------

def test_right_censored_tail_episode_excluded(rs):
    """四审复现：历史末 episode 仍持仓（右删失）。重复抽样会让下一份
    剖面首行把 pos 无事件地清零并凭空继承其后的平仓收益——不得进池；
    剔除量入 report。全删失（池空）→ 拒绝。"""
    censored_day = [(9, 0, 0, 0, 0, 0), (12, 0, 0, -500, 1, 1)]   # 开仓未平
    mc = _mc(rs, _hist_path([WIN_DAY] * 3 + [censored_day]), _cfg())
    assert len(mc._episodes) == 3                     # 尾部删失 episode 不进池
    assert mc.report()["calendar"]["right_censored_episode_days"] == 1
    with pytest.raises(ValueError, match="episode"):
        _mc(rs, _hist_path([censored_day]), _cfg())   # 池空：拒绝


def test_slot_eligibility_by_open_interval_overlap(rs):
    """四审：槽资格 = 布拉格 reset 日历日区间与 open_intervals 相交。
    一致期周日零开放（纽约周日 18:00 恰为布拉格周一 00:00）；DST 错位
    周的周日 23:00–24:00 布拉格开市，weekday 过滤会误杀；Good Friday
    全闭市。"""
    mc = _mc(rs, _hist_path([WIN_DAY] * 5), _cfg())
    assert mc._tradable(date(2026, 1, 5))             # 普通周一
    assert not mc._tradable(date(2026, 1, 10))        # 周六
    assert not mc._tradable(date(2026, 1, 11))        # 一致期周日
    assert mc._tradable(date(2026, 10, 25))           # 错位期周日（1h 开市）
    assert not mc._tradable(date(2026, 4, 3))         # Good Friday


def test_source_event_in_maintenance_window_rejected(rs):
    """源路径成交发生在闭市时段（周二 23:30 布拉格 = 冬令纽约 17:30
    维护窗）→ 数据或市场日历有误，fail-closed。"""
    bad_day = [(9, 0, 0, 0, 0, 0), (23, 30, -100, -100, 1, 0)]
    with pytest.raises(ValueError, match="闭市"):
        _mc(rs, _hist_path([WIN_DAY, bad_day]), _cfg())


def test_rebuilt_event_in_dst_mismatch_window_rejected(rs):
    """四审复现：1 月 22:30 布拉格（冬令 16:30 ET，开市）的合法成交，
    搬进美欧 DST 错位周（2026-03-09 起：US 已 EDT、EU 仍 CET）后
    = 纽约 17:30 维护窗。逐行 is_open 校验必须拒绝，不得给出
    pass_rate=1.0 的静默重放。"""
    late_day = [(9, 0, 0, 0, 0, 0), (22, 30, 3_000, 3_000, 1, 0)]
    mc = _mc(rs, _hist_path([late_day] * 5),
             _cfg(n_paths=2, sim_start_date=date(2026, 3, 9)))
    with pytest.raises(ValueError, match="闭市"):
        mc.report()


# ---------- 确定性与 config 记录 ----------

def test_same_seed_same_report(rs):
    hist = _hist_path([WIN_DAY] * 7 + [TRAP_DAY] * 3)
    r1 = _mc(rs, hist, _cfg(n_paths=40)).report()
    r2 = _mc(rs, hist, _cfg(n_paths=40)).report()
    assert r1 == r2


def test_different_seed_different_draws(rs):
    hist = _hist_path([WIN_DAY] * 7 + [TRAP_DAY] * 3)
    r1 = _mc(rs, hist, _cfg(n_paths=40, seed=1)).report()
    r2 = _mc(rs, hist, _cfg(n_paths=40, seed=2)).report()
    assert r1["phases"] != r2["phases"]


def test_report_records_config_and_versions(rs):
    rep = _mc(rs, _hist_path([WIN_DAY] * 5), _cfg()).report()
    cfg = rep["config"]
    assert cfg["block_len_mean_days"] == 2.0          # §8.4：块长必须进 config
    assert cfg["seed"] == 7 and cfg["n_paths"] == 50
    assert cfg["bootstrap_unit"] == "flat_to_flat_episode"
    assert cfg["episode_pool"] == 5 and cfg["max_episode_days"] == 1
    assert cfg["initial_balance_micro_usd_resolved"] == 100_000 * USD
    assert cfg["phase_chaining"] == "sequential"
    assert rep["calendar"]["slot_policy"] == "market_open_interval_overlap"
    assert rep["calendar"]["right_censored_episode_days"] == 0
    assert rep["calendar"]["market_tz"] == "America/New_York"
    assert rep["ruleset_hash"] == ruleset_hash(rs)
    assert set(rep["versions"]) == {"ftmo_sim", "ftmo_mc", "ruleset_schema"}


# ---------- stationary block bootstrap 抽样本体 ----------

def test_block_sampling_preserves_consecutive_runs():
    rng = np.random.Generator(np.random.PCG64(0))
    idx = sample_day_indices(rng, pool_size=10, n_days=64, block_len_mean=8.0)
    assert idx.shape == (64,) and idx.min() >= 0 and idx.max() < 10
    # 几何块长均值 8：相邻步进（环回 +1 mod 10）必须显著多于块间跳跃
    steps = (idx[1:] - idx[:-1]) % 10
    assert np.count_nonzero(steps == 1) > 40


def test_block_sampling_huge_mean_is_one_wrapped_run():
    rng = np.random.Generator(np.random.PCG64(3))
    idx = sample_day_indices(rng, pool_size=7, n_days=20, block_len_mean=1e9)
    assert np.all((idx[1:] - idx[:-1]) % 7 == 1)   # 单块环回连续


# ---------- fail-closed ----------

def test_config_fail_closed(rs):
    for bad in (dict(block_len_mean_days=float("nan")),
                dict(block_len_mean_days=0.5),
                dict(seed=-1), dict(seed=2 ** 32),
                dict(seed=True), dict(n_paths=True),        # strict：bool 拒绝
                dict(n_paths=0), dict(horizon_days=0),
                dict(initial_balance_micro_usd=0),
                dict(sim_start_date=1784937600),            # Unix 整数拒绝（四审）
                dict(sim_start_date=datetime(2026, 1, 5)),  # datetime 拒绝
                dict(extra_field=1)):
        with pytest.raises(ValidationError):
            _cfg(**bad)


def test_history_without_event_columns_rejected(rs):
    """ruleset 有 min_trading_days > 0：三列历史路径 fail-closed；
    首行非开局基准行同样拒绝（三审）。"""
    hist = _hist_path([WIN_DAY] * 5)
    with pytest.raises(AccountPathError):
        _mc(rs, hist.drop("open_fill_count", "open_position_count"), _cfg())
    with pytest.raises(AccountPathError):
        _mc(rs, hist.drop("open_fill_count"), _cfg())
    with pytest.raises(AccountPathError, match="开局基准行"):
        _mc(rs, hist.slice(2), _cfg())             # 从持仓/成交中截断


def test_inconsistent_phase_resets_rejected(rs):
    raw = rs.model_dump(mode="json")
    raw["phases"][1]["max_daily_loss"]["reset"] = "00:00 Europe/London"
    with pytest.raises(ValueError, match="reset 口径不一致"):
        _mc(Ruleset.model_validate(raw), _hist_path([WIN_DAY] * 5), _cfg())
