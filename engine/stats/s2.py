"""S2 条件分布分析工具包（PROJECT_SPEC.md §4 S2 / §10 M5）。

S2 是描述性阶段：条件分布/分层统计，不含交易模拟。本模块提供分析函数
（strategy-agent 的 screen 分析代码调用），全部确定性：

- stratified_stats     分组分布统计（n/mean/median/std/分位数）
- bootstrap_ci_mean    均值差的 bootstrap 置信区间（显式种子）
- permutation_pvalue   两组均值差的置换检验 p 值（显式种子，双侧/单侧）
- effect_direction_ok  效应方向与预注册方向一致性判定

判定纪律（CLAUDE.md）：样本量低于预注册下限 → 调用方标 inconclusive，
不是把阈值调低。本模块对样本不足 fail-closed 抛错，不静默给出估计。
"""

from __future__ import annotations

import math
from typing import Literal

import numpy as np
import polars as pl

STATS_S2_VERSION = "s2-1.0.0"


class S2Error(Exception):
    pass


def stratified_stats(df: pl.DataFrame, value_col: str,
                     by: list[str]) -> pl.DataFrame:
    """按 by 列分组的条件分布统计。空组不可能出现（group_by 语义）；
    value 列含 null/NaN → fail-closed。"""
    if value_col not in df.columns:
        raise S2Error(f"缺少 value 列 {value_col!r}")
    col = df[value_col]
    if col.null_count() or (col.dtype.is_float() and col.is_nan().any()):
        raise S2Error(f"{value_col} 含 null/NaN——上游数据清洗未完成")
    return (df.group_by(by, maintain_order=True)
              .agg(n=pl.len(),
                   mean=pl.col(value_col).mean(),
                   median=pl.col(value_col).median(),
                   std=pl.col(value_col).std(),
                   p10=pl.col(value_col).quantile(0.10, "linear"),
                   p90=pl.col(value_col).quantile(0.90, "linear"))
              .sort(by))


def _clean(a, name: str, min_n: int) -> np.ndarray:
    arr = np.asarray(a, dtype=np.float64)
    if arr.ndim != 1:
        raise S2Error(f"{name} 必须是一维序列")
    if not np.isfinite(arr).all():
        raise S2Error(f"{name} 含非有限数")
    if arr.size < min_n:
        raise S2Error(f"{name} 样本量 {arr.size} < {min_n}——样本不足时"
                      "结论是 inconclusive，不是硬算")
    return arr


def bootstrap_ci_mean(treatment, control, *, n_boot: int, seed: int,
                      alpha: float = 0.05, min_n: int = 10) -> dict:
    """mean(treatment) − mean(control) 的 bootstrap 百分位置信区间。"""
    x = _clean(treatment, "treatment", min_n)
    y = _clean(control, "control", min_n)
    if not (0 < alpha < 1):
        raise S2Error(f"alpha 必须在 (0,1): {alpha}")
    if n_boot < 200:
        raise S2Error(f"n_boot {n_boot} < 200——区间不可靠")
    rng = np.random.Generator(np.random.PCG64(seed))
    diffs = np.empty(n_boot)
    for i in range(n_boot):
        diffs[i] = (rng.choice(x, x.size, replace=True).mean()
                    - rng.choice(y, y.size, replace=True).mean())
    lo, hi = np.quantile(diffs, [alpha / 2, 1 - alpha / 2])
    return {"version": STATS_S2_VERSION, "diff": float(x.mean() - y.mean()),
            "ci_lo": float(lo), "ci_hi": float(hi), "alpha": alpha,
            "n_boot": n_boot, "seed": seed,
            "n_treatment": int(x.size), "n_control": int(y.size)}


def permutation_pvalue(treatment, control, *, n_perm: int, seed: int,
                       alternative: Literal["two-sided", "greater", "less"]
                       = "two-sided", min_n: int = 10) -> dict:
    """两组均值差的置换检验（标签重排）。p 值含 +1 校正（Phipson &
    Smyth 2010——置换 p 值不得为 0）。"""
    x = _clean(treatment, "treatment", min_n)
    y = _clean(control, "control", min_n)
    if n_perm < 200:
        raise S2Error(f"n_perm {n_perm} < 200——p 值分辨率不足")
    obs = x.mean() - y.mean()
    pooled = np.concatenate([x, y])
    rng = np.random.Generator(np.random.PCG64(seed))
    cnt = 0
    for _ in range(n_perm):
        rng.shuffle(pooled)
        d = pooled[:x.size].mean() - pooled[x.size:].mean()
        if alternative == "two-sided":
            cnt += abs(d) >= abs(obs)
        elif alternative == "greater":
            cnt += d >= obs
        else:
            cnt += d <= obs
    p = (cnt + 1) / (n_perm + 1)
    return {"version": STATS_S2_VERSION, "p_value": float(p), "observed": float(obs),
            "alternative": alternative, "n_perm": n_perm, "seed": seed,
            "n_treatment": int(x.size), "n_control": int(y.size)}


def effect_direction_ok(observed_diff: float,
                        preregistered: Literal["positive", "negative"]) -> bool:
    """效应方向必须与预注册一致（§4 S2 晋级条件第一款）。零效应判不一致。"""
    if not math.isfinite(observed_diff):
        raise S2Error(f"observed_diff 非有限数: {observed_diff!r}")
    if preregistered == "positive":
        return observed_diff > 0
    if preregistered == "negative":
        return observed_diff < 0
    raise S2Error(f"预注册方向必须是 positive/negative: {preregistered!r}")
