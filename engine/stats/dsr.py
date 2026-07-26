"""Deflated Sharpe Ratio（PROJECT_SPEC.md §8.1；Bailey & López de Prado 2014）。

约定（预注册时引用本模块版本号）：

- SR 一律为**每期**（非年化）Sharpe：mean(r) / std(r, ddof=1)。
- 偏度/峰度用实测值（峰度为**非中心化超额前**的普通峰度，正态 = 3——
  与 Bailey & López de Prado (2014) 式中 γ4 的口径一致）。
- 试验数 N 取 ledger 中该 hypothesis family 的**全部 registered 条目**
  （含 failed/abandoned，§7.6）——由 `n_trials_from_ledger` 提供，
  不接受调用方口头声明的 N。
- DSR = PSR(SR; SR* = E[max_{N} SR])，其中
    E[max SR] = sqrt(V[SR]) · ((1−γ)·Φ⁻¹(1−1/N) + γ·Φ⁻¹(1−1/(N·e)))
  γ 为 Euler–Mascheroni 常数；V[SR] 是 family 内各 trial SR 的方差，
  必须由调用方从 ledger/runs 实测提供（trial 数 < 2 时无法估计——
  fail-closed 抛错，不猜默认值）。
- PSR(SR; SR*) = Φ( (SR − SR*)·sqrt(T−1) / sqrt(1 − γ3·SR + (γ4−1)/4·SR²) )

全部为纯函数；正态分布用 statistics.NormalDist（无 scipy 依赖）。
"""

from __future__ import annotations

import math
from statistics import NormalDist

STATS_DSR_VERSION = "dsr-1.0.0"

_EULER_GAMMA = 0.5772156649015329
_N = NormalDist()


class StatsError(Exception):
    pass


def _finite_seq(returns) -> list[float]:
    out = [float(x) for x in returns]
    if any(not math.isfinite(x) for x in out):
        raise StatsError("returns 含非有限数")
    return out


def sharpe_moments(returns) -> dict:
    """每期 SR 与实测偏度/峰度（正态峰度 = 3）。T < 4 拒绝（矩不可估）。"""
    r = _finite_seq(returns)
    t = len(r)
    if t < 4:
        raise StatsError(f"样本量 {t} < 4，SR/偏度/峰度不可估")
    mean = sum(r) / t
    var = sum((x - mean) ** 2 for x in r) / (t - 1)
    if var <= 0:
        raise StatsError("收益方差为零——SR 无定义")
    sd = math.sqrt(var)
    # 矩用总体口径（除 T），与 Bailey & López de Prado 的样本矩一致
    m2 = sum((x - mean) ** 2 for x in r) / t
    m3 = sum((x - mean) ** 3 for x in r) / t
    m4 = sum((x - mean) ** 4 for x in r) / t
    return {"sr": mean / sd, "t": t,
            "skew": m3 / m2 ** 1.5, "kurt": m4 / m2 ** 2}


def probabilistic_sharpe_ratio(sr: float, sr_benchmark: float, t: int,
                               skew: float, kurt: float) -> float:
    """PSR：SR 超过基准 SR* 的概率（考虑偏度/峰度的 SR 估计量分布）。"""
    if t < 2:
        raise StatsError(f"T={t} < 2，PSR 无定义")
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom <= 0:
        raise StatsError(
            f"PSR 分母 1 − γ3·SR + (γ4−1)/4·SR² = {denom:.6g} ≤ 0——"
            "SR 估计量方差为非正，输入矩不可信")
    return _N.cdf((sr - sr_benchmark) * math.sqrt(t - 1) / math.sqrt(denom))


def expected_max_sharpe(n_trials: int, var_trials_sr: float) -> float:
    """N 次独立试验下最大 SR 的期望（选择效应基准 SR*）。
    N=1 时无选择效应 → 0。"""
    if n_trials < 1:
        raise StatsError(f"n_trials 必须 ≥ 1: {n_trials}")
    if not math.isfinite(var_trials_sr) or var_trials_sr < 0:
        raise StatsError(f"var_trials_sr 必须为非负有限数: {var_trials_sr!r}")
    if n_trials == 1 or var_trials_sr == 0:
        return 0.0
    sd = math.sqrt(var_trials_sr)
    return sd * ((1 - _EULER_GAMMA) * _N.inv_cdf(1 - 1 / n_trials)
                 + _EULER_GAMMA * _N.inv_cdf(1 - 1 / (n_trials * math.e)))


def trials_sr_variance(family_srs) -> float:
    """family 内各 trial SR 的方差（ddof=1）。少于 2 个 SR → fail-closed。"""
    srs = _finite_seq(family_srs)
    if len(srs) < 2:
        raise StatsError(
            f"family 内可估 SR 的 trial 数 {len(srs)} < 2——V[SR] 不可估，"
            "不得用默认值冒充（§8.1）")
    mean = sum(srs) / len(srs)
    return sum((x - mean) ** 2 for x in srs) / (len(srs) - 1)


def deflated_sharpe_ratio(returns, n_trials: int, var_trials_sr: float) -> dict:
    """DSR 主入口。返回全部中间量（进 metrics.json，可复算）。"""
    mom = sharpe_moments(returns)
    sr0 = expected_max_sharpe(n_trials, var_trials_sr)
    dsr = probabilistic_sharpe_ratio(mom["sr"], sr0, mom["t"],
                                     mom["skew"], mom["kurt"])
    return {"version": STATS_DSR_VERSION, "dsr": dsr, "sr": mom["sr"],
            "sr_benchmark_max": sr0, "t": mom["t"], "skew": mom["skew"],
            "kurt": mom["kurt"], "n_trials": n_trials,
            "var_trials_sr": var_trials_sr}


def n_trials_from_ledger(ledger, hypothesis_id: str) -> int:
    """N = 该 family 全部 registered 条目（§7.6）；0 → fail-closed。"""
    n = ledger.count_family(hypothesis_id)
    if n < 1:
        raise StatsError(
            f"{hypothesis_id} 在 ledger 中没有 registered 条目——"
            "N 无定义（铁律 4：未登记的试验不存在）")
    return n
