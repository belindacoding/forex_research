"""MonteCarloChallenge 验收测试（M4，§8.4：block bootstrap + 路径级重放）。

M4 二审（2026-07-26）回归：午夜跳变保真（前日末基准）、工作日槽日历
（通过天数含周末）、DST 溢出行打包不丢弃、两阶段顺序重放。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl
import pytest
from pydantic import ValidationError

from engine.clock.timebase import dt_to_utc_ms
from engine.ftmo import (AccountPathError, MonteCarloChallenge,
                         MonteCarloConfig, Ruleset, load_ruleset, ruleset_hash)
from engine.ftmo.montecarlo import sample_day_indices

REPO = Path(__file__).resolve().parents[1]
PRG = ZoneInfo("Europe/Prague")
USD = 1_000_000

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


def _hist_path(day_specs) -> pl.DataFrame:
    """day_specs: 每个日历日（2026-01-05 周一起连日）一个
    [(hh, mm, dbal, deq, fills, pos)] 列表，金额为相对当日起点 balance
    的 USD 偏移。"""
    rows = []
    bal = 100_000
    for i, spec in enumerate(day_specs):
        for hh, mm, dbal, deq, fills, pos in spec:
            rows.append((prg(5 + i, hh, mm), bal + dbal, bal + deq, fills, pos))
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


# ---------- 核心：路径级重放保留日内 equity 形状 ----------

def test_intraday_shape_survives_resampling(rs):
    """每个历史日的日级收益都是 0，但日内浮亏越过日内限制。对日收益
    标量做 bootstrap 的实现永远不会违规——路径级重放必须 100% 违规。
    这就是 §8.4 要求路径级重放的理由。"""
    mc = MonteCarloChallenge(rs, _hist_path([TRAP_DAY] * 10), _cfg())
    rep = mc.report()
    p1 = rep["phases"]["phase1"]
    assert p1["pass_rate"] == 0.0 and p1["breach_rate"] == 1.0
    assert p1["breach_by_rule"] == {"max_daily_loss": 1.0}
    # 顺序重放：phase1 全灭 → phase2 从未被模拟
    assert rep["phases"]["phase2"]["n_simulated"] == 0
    assert rep["phases"]["phase2"]["pass_rate"] is None
    assert rep["joint_pass_rate"] == 0.0


def test_all_win_pool_passes_deterministically(rs):
    """全胜日池：任何重抽样都得到同一条路径。工作日槽日历下（2026-01-05
    周一开始）：phase1 在第 4 个工作日槽（周四 1-8）通过 → 4 个日历日；
    phase2 从周五 1-9 接续，第 4 个工作日槽是周三 1-14 → 6 个日历日
    （跨周末，二审修正点：压进连续日历日会得到 4）；联合 = 1-5 → 1-14
    = 10 个日历日。"""
    mc = MonteCarloChallenge(rs, _hist_path([WIN_DAY] * 10), _cfg())
    rep = mc.report()
    p1, p2 = rep["phases"]["phase1"], rep["phases"]["phase2"]
    assert p1["pass_rate"] == 1.0 and p1["breach_rate"] == 0.0
    assert p1["days_to_pass"]["p50"] == 4.0 and p1["days_to_pass"]["mean"] == 4.0
    assert p2["n_simulated"] == 50 and p2["conditional_on_previous_pass"]
    assert p2["pass_rate"] == 1.0
    assert p2["days_to_pass"]["p50"] == 6.0     # 周五起步 + 周末 = 6 个日历日
    assert rep["joint_pass_rate"] == 1.0
    assert rep["days_to_pass_total"]["p50"] == 10.0
    assert rep["repacking"]["rows_repacked_at_slot_end"] == 0


def test_all_loss_pool_breaches_total(rs):
    """全败日池：每日 −3k 平仓、日内不越线；第 4 日累计 −12k 穿过
    static 总线（90k）→ 全部 max_total_loss。"""
    mc = MonteCarloChallenge(rs, _hist_path([LOSS_DAY] * 10), _cfg())
    rep = mc.report()
    p1 = rep["phases"]["phase1"]
    assert p1["pass_rate"] == 0.0
    assert p1["breach_by_rule"] == {"max_total_loss": 1.0}
    assert rep["phases"]["phase2"]["n_simulated"] == 0
    assert rep["joint_pass_rate"] == 0.0


def test_mixed_pool_sequential_rates(rs):
    mc = MonteCarloChallenge(
        rs, _hist_path([WIN_DAY] * 7 + [TRAP_DAY] * 3),
        _cfg(n_paths=100, horizon_days=8))
    rep = mc.report()
    p1, p2 = rep["phases"]["phase1"], rep["phases"]["phase2"]
    assert 0.0 < p1["pass_rate"] < 1.0
    assert p1["pass_rate"] + p1["breach_rate"] + p1["incomplete_rate"] == \
        pytest.approx(1.0)
    # phase2 只在 phase1 通过后模拟（条件通过率）；联合率 = 顺序路径概率
    assert p2["n_simulated"] == round(p1["pass_rate"] * 100)
    assert rep["joint_pass_rate"] == pytest.approx(
        p1["pass_rate"] * p2["pass_rate"])
    assert rep["joint_pass_rate"] <= p1["pass_rate"]


# ---------- 二审回归：午夜 swap/佣金跳变必须在重建路径中保真 ----------

def test_rebuild_preserves_midnight_balance_jump(rs):
    """历史：周一持仓过午夜，周二 00:00 行计提 swap −200（balance
    100_000 → 99_800）。一审以该日锚为基准 ⇒ 午夜行 dbal=0，重建后
    跳变消失（balance 仍 100_000），污染总亏损与次日锚。现基准为
    前日末 balance，恒等重建：rebuild(原日序) ≡ 原路径，逐值一致。"""
    hist = _df([
        (prg(5, 10, 0), 100_000, 100_000, 1, 1),   # 周一开仓
        (prg(5, 22, 0), 100_000, 96_000, 0, 1),
        (prg(6, 0, 0), 99_800, 95_800, 0, 1),      # 恰在午夜：swap −200
        (prg(6, 12, 0), 99_800, 99_800, 0, 0),     # 周二平仓
    ])
    mc = MonteCarloChallenge(rs, hist, _cfg(horizon_days=1,
                                            sim_start_date=date(2026, 1, 5)))
    rebuilt = mc._build_path(0, np.array([0, 1]))
    assert rebuilt.equals(hist)


# ---------- 二审回归：DST 溢出行打包保留（丢弃可能删掉唯一违规行） ----------

def test_dst_overflow_rows_are_repacked_not_dropped(rs):
    """历史剖面来自 25 小时日（2026-10-25，秋季跳变），唯一的违规行在
    第 24.5 小时。落进 1 月 24 小时槽时该行溢出——丢弃会把 100% 违规
    变成 100% 通过；打包到槽末保留后必须仍 100% 违规。"""
    def utc_ms(m, d, hh, mm=0):
        return dt_to_utc_ms(datetime(2026, m, d, hh, mm, tzinfo=UTC))
    hist = _df([
        (utc_ms(10, 24, 23, 0), 100_000, 100_000, 1, 1),   # 10-25 日第 1 小时
        (utc_ms(10, 25, 22, 30), 100_000, 94_000, 0, 1),   # 第 24.5 小时：违规行
    ])
    mc = MonteCarloChallenge(
        rs, hist, _cfg(n_paths=4, horizon_days=1, block_len_mean_days=1.0,
                       sim_start_date=date(2026, 1, 5)))
    rep = mc.report()
    assert rep["phases"]["phase1"]["breach_rate"] == 1.0
    assert rep["phases"]["phase1"]["breach_by_rule"] == {"max_daily_loss": 1.0}
    assert rep["repacking"]["rows_repacked_at_slot_end"] > 0


# ---------- 确定性与 config 记录 ----------

def test_same_seed_same_report(rs):
    hist = _hist_path([WIN_DAY] * 7 + [TRAP_DAY] * 3)
    r1 = MonteCarloChallenge(rs, hist, _cfg(n_paths=40)).report()
    r2 = MonteCarloChallenge(rs, hist, _cfg(n_paths=40)).report()
    assert r1 == r2


def test_different_seed_different_draws(rs):
    hist = _hist_path([WIN_DAY] * 7 + [TRAP_DAY] * 3)
    r1 = MonteCarloChallenge(rs, hist, _cfg(n_paths=40, seed=1)).report()
    r2 = MonteCarloChallenge(rs, hist, _cfg(n_paths=40, seed=2)).report()
    assert r1["phases"] != r2["phases"]


def test_report_records_config_and_versions(rs):
    rep = MonteCarloChallenge(rs, _hist_path([WIN_DAY] * 5), _cfg()).report()
    cfg = rep["config"]
    assert cfg["block_len_mean_days"] == 2.0          # §8.4：块长必须进 config
    assert cfg["seed"] == 7 and cfg["n_paths"] == 50
    assert cfg["day_profile_pool"] == 5
    assert cfg["initial_balance_micro_usd_resolved"] == 100_000 * USD
    assert cfg["phase_chaining"] == "sequential"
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
                dict(extra_field=1)):
        with pytest.raises(ValidationError):
            _cfg(**bad)


def test_history_without_event_columns_rejected(rs):
    """ruleset 有 min_trading_days > 0：三列历史路径 fail-closed。"""
    hist = _hist_path([WIN_DAY] * 5)
    with pytest.raises(AccountPathError):
        MonteCarloChallenge(
            rs, hist.drop("open_fill_count", "open_position_count"), _cfg())
    with pytest.raises(AccountPathError):
        MonteCarloChallenge(rs, hist.drop("open_fill_count"), _cfg())


def test_inconsistent_phase_resets_rejected(rs):
    raw = rs.model_dump(mode="json")
    raw["phases"][1]["max_daily_loss"]["reset"] = "00:00 Europe/London"
    with pytest.raises(ValueError, match="reset 口径不一致"):
        MonteCarloChallenge(Ruleset.model_validate(raw),
                            _hist_path([WIN_DAY] * 5), _cfg())
