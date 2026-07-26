"""M5：engine/stats——DSR（§8.1）、walk-forward（§8.2）、holdout（§8.3）、
S2 工具包。公式正确性用可手算/可对称验证的用例。"""

import math
from datetime import date, time
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl
import pytest

from engine.clock import MarketHours
from engine.stats.dsr import (StatsError, deflated_sharpe_ratio,
                              expected_max_sharpe, n_trials_from_ledger,
                              probabilistic_sharpe_ratio, sharpe_moments,
                              trials_sr_variance)
from engine.stats.holdout import (HoldoutError, declare_holdout,
                                  effective_holdout_blocks, locked_overlap,
                                  locked_partitions_for)
from engine.stats.s2 import (S2Error, bootstrap_ci_mean, effect_direction_ok,
                             permutation_pvalue, stratified_stats)
from engine.stats.walkforward import (WalkForwardError, assign, make_folds,
                                      walk_forward_efficiency)

MH = MarketHours(ZoneInfo("America/New_York"), time(17, 0), time(18, 0))
DAY = 86_400_000


# ---------- DSR ----------

def test_sharpe_moments_known_values():
    r = [0.01, -0.01] * 50
    m = sharpe_moments(r)
    assert m["sr"] == pytest.approx(0.0)
    assert m["kurt"] == pytest.approx(1.0)          # 两点分布峰度 = 1
    with pytest.raises(StatsError, match="< 4"):
        sharpe_moments([0.1, 0.2])
    with pytest.raises(StatsError, match="方差为零"):
        sharpe_moments([0.1] * 10)


def test_psr_normal_case_and_denominator_guard():
    # 正态口径（skew=0, kurt=3）：分母 = sqrt(1 + SR²/2)，
    # PSR(0 基准) = Φ(SR·sqrt(T−1)/sqrt(1+SR²/2))
    p = probabilistic_sharpe_ratio(0.1, 0.0, 101, 0.0, 3.0)
    from statistics import NormalDist
    expect = NormalDist().cdf(0.1 * 10 / math.sqrt(1 + 0.1 ** 2 / 2))
    assert p == pytest.approx(expect)
    with pytest.raises(StatsError, match="≤ 0"):
        probabilistic_sharpe_ratio(2.0, 0.0, 100, 5.0, 3.0)


def test_expected_max_sharpe_monotone_in_n():
    v = 0.25
    vals = [expected_max_sharpe(n, v) for n in (1, 2, 10, 100, 1000)]
    assert vals[0] == 0.0
    assert all(b > a for a, b in zip(vals, vals[1:]))   # 试验越多基准越高
    with pytest.raises(StatsError):
        expected_max_sharpe(0, v)


def test_dsr_deflates_with_more_trials():
    rng = np.random.default_rng(7)
    r = (0.02 + 0.1 * rng.standard_normal(300)).tolist()
    d1 = deflated_sharpe_ratio(r, n_trials=1, var_trials_sr=0.05)
    d100 = deflated_sharpe_ratio(r, n_trials=100, var_trials_sr=0.05)
    assert d100["dsr"] < d1["dsr"]                  # 多重检验必须打折
    assert d1["sr_benchmark_max"] == 0.0


def test_trials_variance_and_ledger_n_fail_closed(tmp_path):
    with pytest.raises(StatsError, match="< 2"):
        trials_sr_variance([0.5])
    assert trials_sr_variance([0.1, 0.3]) == pytest.approx(0.02)
    from engine.ledger import TrialLedger
    led = TrialLedger(tmp_path / "l.jsonl")
    with pytest.raises(StatsError, match="没有 registered"):
        n_trials_from_ledger(led, "H-001")
    led.append({"trial_id": "T-1", "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": "c", "status": "registered"})
    led.append({"trial_id": "T-2", "hypothesis_id": "H-001", "stage": "S3",
                "config_hash": "c2", "status": "registered"})
    assert n_trials_from_ledger(led, "H-001") == 2  # 含未完成的——全部条目


# ---------- walk-forward ----------

def _t0():
    return 1_700_000_000_000 // DAY * DAY           # 对齐日边界的锚


def test_folds_purge_embargo_enforced():
    t0 = _t0()
    with pytest.raises(WalkForwardError, match="purge"):
        make_folds(start_ms=t0, end_ms=t0 + 100 * DAY, n_folds=3,
                   scheme="anchored", max_holding_ms=0,
                   embargo_trading_days=1, market_hours=MH)
    with pytest.raises(WalkForwardError, match="embargo"):
        make_folds(start_ms=t0, end_ms=t0 + 100 * DAY, n_folds=3,
                   scheme="anchored", max_holding_ms=3_600_000,
                   embargo_trading_days=0, market_hours=MH)


def test_folds_geometry_anchored_and_rolling():
    t0 = _t0()
    folds = make_folds(start_ms=t0, end_ms=t0 + 120 * DAY, n_folds=3,
                       scheme="anchored", max_holding_ms=4 * 3_600_000,
                       embargo_trading_days=1, market_hours=MH)
    assert len(folds) == 3
    for f in folds:
        assert f.is_start_ms == t0                   # anchored 铺到起点
        assert f.is_end_ms < f.oos_start_ms          # embargo 间隙存在
        gap_days = (f.oos_start_ms - f.is_end_ms) / DAY
        assert gap_days >= 1.0                       # ≥ 1 个交易日
        assert f.oos_end_ms > f.oos_start_ms
    # OOS 段首尾相接覆盖到终点
    assert folds[-1].oos_end_ms == t0 + 120 * DAY
    rolling = make_folds(start_ms=t0, end_ms=t0 + 120 * DAY, n_folds=3,
                         scheme="rolling", max_holding_ms=4 * 3_600_000,
                         embargo_trading_days=1, market_hours=MH)
    assert rolling[-1].is_start_ms > t0              # rolling 窗口滑动


def test_assign_excludes_purge_window():
    t0 = _t0()
    f = make_folds(start_ms=t0, end_ms=t0 + 120 * DAY, n_folds=2,
                   scheme="anchored", max_holding_ms=2 * DAY,
                   embargo_trading_days=1, market_hours=MH)[0]
    assert assign(f, f.is_start_ms) == "is"
    assert assign(f, f.is_end_ms - DAY) == "excluded"     # purge 窗内
    assert assign(f, f.is_end_ms + 1) == "excluded"       # embargo 间隙
    assert assign(f, f.oos_start_ms) == "oos"


def test_wfe_and_negative_is_guard():
    out = walk_forward_efficiency([2.0, 2.0], [1.0, 1.0])
    assert out["wfe"] == pytest.approx(0.5)
    out2 = walk_forward_efficiency([-1.0, -1.0], [1.0])
    assert out2["wfe"] is None and "无定义" in out2["note"]
    with pytest.raises(WalkForwardError, match="非有限数"):
        walk_forward_efficiency([float("nan")], [1.0])


# ---------- holdout ----------

def test_holdout_declare_and_lock_semantics():
    manifest = {"files": {
        "curated/ticks/XAUUSD/2025/07.parquet": {},
        "curated/ticks/XAUUSD/2025/08.parquet": {},
        "curated/ticks/XAUUSD/2026/01.parquet": {},
        "curated/ticks/EURUSD/2026/01.parquet": {},
        "curated/macro/fred/DFII10.parquet": {}}}
    block = declare_holdout(manifest, "XAUUSD", date(2025, 8, 1),
                            declared_on=date(2026, 7, 26))
    assert block["locked_partitions"] == [
        "curated/ticks/XAUUSD/2025/08.parquet",
        "curated/ticks/XAUUSD/2026/01.parquet"]      # 只锁该 symbol 的 ≥ 边界
    hit = locked_overlap(manifest, ["curated/ticks/XAUUSD/2026/01.parquet",
                                    "curated/ticks/XAUUSD/2025/07.parquet"])
    assert hit == {"curated/ticks/XAUUSD/2026/01.parquet"}
    # 边界只能向后推移（滚动收紧），前移 = 提前放出已锁数据 → 拒绝
    declare_holdout(manifest, "XAUUSD", date(2025, 9, 1),
                    declared_on=date(2026, 8, 26))
    with pytest.raises(HoldoutError, match="不得前移"):
        declare_holdout(manifest, "XAUUSD", date(2025, 8, 1),
                        declared_on=date(2026, 9, 26))
    assert locked_partitions_for(manifest["files"], "EURUSD",
                                 date(2026, 1, 1)) == [
        "curated/ticks/EURUSD/2026/01.parquet"]


def test_holdout_missing_or_stale_declaration_fails_closed():
    old = "curated/ticks/XAUUSD/2025/07.parquet"
    latest = "curated/ticks/XAUUSD/2026/07.parquet"
    manifest = {"files": {old: {}, latest: {}}}
    blocks = effective_holdout_blocks(manifest)
    assert blocks["XAUUSD"]["implicit"] is True
    assert locked_overlap(manifest, [latest]) == {latest}

    # 声明之后新增的月份即使没写进旧快照，也必须按边界动态进入锁定集。
    declare_holdout(manifest, "XAUUSD", date(2025, 8, 1),
                    declared_on=date(2026, 7, 26))
    manifest["holdout"]["XAUUSD"]["locked_partitions"] = []
    assert locked_overlap(manifest, [latest]) == {latest}
    assert locked_overlap(manifest, [old]) == set()


# ---------- S2 工具包 ----------

def test_stratified_stats_and_nan_fail_closed():
    df = pl.DataFrame({"g": ["a", "a", "b", "b"], "v": [1.0, 3.0, 10.0, 10.0]})
    out = stratified_stats(df, "v", ["g"])
    row = {r["g"]: r for r in out.to_dicts()}
    assert row["a"]["n"] == 2 and row["a"]["mean"] == 2.0
    assert row["b"]["std"] == 0.0
    with pytest.raises(S2Error, match="null/NaN"):
        stratified_stats(pl.DataFrame({"g": ["a"], "v": [float("nan")]}),
                         "v", ["g"])


def test_bootstrap_and_permutation_deterministic_and_sane():
    rng = np.random.default_rng(3)
    x = (1.0 + rng.standard_normal(80) * 0.2).tolist()
    y = rng.standard_normal(80).tolist()
    b1 = bootstrap_ci_mean(x, y, n_boot=500, seed=42)
    b2 = bootstrap_ci_mean(x, y, n_boot=500, seed=42)
    assert b1 == b2                                  # 显式种子 → 确定性
    assert b1["ci_lo"] > 0.5                         # 真差 1.0，区间远离 0
    p = permutation_pvalue(x, y, n_perm=500, seed=42)
    assert p["p_value"] < 0.01 and p["p_value"] > 0  # +1 校正不为 0
    same = permutation_pvalue(x, x, n_perm=500, seed=42)
    assert same["p_value"] > 0.5
    with pytest.raises(S2Error, match="样本量"):
        bootstrap_ci_mean([1.0] * 5, y, n_boot=500, seed=1)


def test_effect_direction():
    assert effect_direction_ok(0.5, "positive")
    assert not effect_direction_ok(0.0, "positive")  # 零效应判不一致
    assert effect_direction_ok(-0.5, "negative")
    with pytest.raises(S2Error):
        effect_direction_ok(0.1, "up")
