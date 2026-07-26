"""MonteCarloChallenge——FTMO 通过率的路径级 Monte Carlo（§7.8 / §8.4）。

§8.4 与 §11 禁令 9：**禁止对单笔交易做 IID 抽样**——会丢失连败、波动
聚集、交易日边界与跨日持仓。本实现：

1. 把历史账户路径按市场时区日历日（reset 边界）切成「日剖面」：
   每日各行相对该日 reset 瞬间的时间偏移 + 相对该日锚 balance 的
   Δbalance / Δequity。日内 equity 形状被完整保留。
2. 对日剖面序列做 **stationary block bootstrap**（Politis & Romano 1994）：
   块长取几何分布（均值 = block_len_mean_days，进 config），起点均匀，
   环回衔接。日间序列相关在块内保留。
3. 每次迭代把抽样出的日剖面**逐日拼回一条完整账户路径**（Δ 为 micro USD
   加性平移，balance 逐日链接；与引擎 usd_per_r 定额风险的加性 P&L 口径
   一致），再交给 ChallengeSimulator.run() 判定——判定语义只有一份实现，
   盘中浮亏触线在重放路径上同样会被捕捉（路径级重放，非日收益标量模拟）。

合成日历：从 sim_start_date（缺省 = 历史路径首日）起的连续日历日，
reset 边界经 engine.clock 换算（DST 照常发生）。历史 DST 25 小时日的
剖面落到 23/24 小时合成日时，超出当日长度的尾部行被截去（罕见、
已记录在 report.truncation 中，不静默）。

输出（report()）：各阶段通过率 / 联合通过率 / 违规（爆仓）概率按规则
分解 / 通过天数分布（日历日）。阶段间独立抽样，联合通过按同一迭代
两阶段皆过统计。所有账户金额在整数 micro 域；概率/分位数是输出统计量，
不参与任何阈值比较。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import isfinite

import numpy as np
import polars as pl
from pydantic import BaseModel, ConfigDict, Field, field_validator

from engine.backtest.run import canonical_json_bytes
from engine.clock.timebase import (dt_to_utc_ms, parse_wall_tz, utc_ms_to_dt,
                                   wall_to_utc)
from engine.ftmo.ruleset import (FTMO_RULESET_SCHEMA_VERSION, Ruleset,
                                 ruleset_hash)
from engine.ftmo.simulator import (FTMO_SIM_VERSION, Breached, ChallengeSimulator,
                                   Incomplete, Passed, reset_grid,
                                   validate_account_path)

FTMO_MC_VERSION = "ftmo-mc-1.0.0"


class MonteCarloConfig(BaseModel):
    """全部进 report（§8.4：块长必须在 config 中记录）。"""
    model_config = ConfigDict(extra="forbid", frozen=True)

    n_paths: int = Field(ge=1, le=1_000_000)
    horizon_days: int = Field(ge=1, le=3650)      # 每阶段模拟的日剖面个数
    block_len_mean_days: float = Field(ge=1.0)
    seed: int = Field(ge=0, lt=2 ** 32)
    sim_start_date: date | None = None            # 缺省 = 历史路径首日
    initial_balance_micro_usd: int | None = Field(default=None, gt=0)

    @field_validator("block_len_mean_days")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not isfinite(v):
            raise ValueError(f"block_len_mean_days 必须为有限数: {v!r}")
        return v


@dataclass(frozen=True)
class _DayProfile:
    offs_ms: np.ndarray    # 相对该日 reset 的偏移，严格递增
    dbal: np.ndarray       # balance − 该日锚（int64 micro）
    deq: np.ndarray        # equity − 该日锚（int64 micro）


def sample_day_indices(rng: np.random.Generator, pool_size: int,
                       n_days: int, block_len_mean: float) -> np.ndarray:
    """stationary block bootstrap 的索引序列：几何块长、均匀起点、环回。"""
    p = 1.0 / block_len_mean
    out = np.empty(n_days, dtype=np.int64)
    i = 0
    while i < n_days:
        start = int(rng.integers(0, pool_size))
        length = min(int(rng.geometric(p)), n_days - i)
        out[i:i + length] = (start + np.arange(length)) % pool_size
        i += length
    return out


class MonteCarloChallenge:
    def __init__(self, ruleset: Ruleset, account_path: pl.DataFrame,
                 config: MonteCarloConfig):
        self.ruleset = ruleset
        self.config = config
        self._sim = ChallengeSimulator(ruleset)

        ts, bal, eq = validate_account_path(account_path)
        # 全 ruleset 单一 reset 口径（当前 schema 各 phase 均为布拉格午夜；
        # 口径不一致的 ruleset 需要每 phase 独立分解——出现时拒绝，不猜）
        resets = {p.max_daily_loss.reset for p in ruleset.phases}
        if len(resets) != 1:
            raise ValueError(f"各 phase 的 reset 口径不一致，未实现: {sorted(resets)}")
        self._wall, self._tz = parse_wall_tz(next(iter(resets)))

        hist_initial = int(bal[0])
        self._initial = (config.initial_balance_micro_usd
                         if config.initial_balance_micro_usd is not None
                         else hist_initial)
        self._profiles = self._decompose(ts, bal, eq, hist_initial)
        if not self._profiles:
            raise ValueError("历史路径没有任何含数据的日历日")

        start = (config.sim_start_date if config.sim_start_date is not None
                 else utc_ms_to_dt(int(ts[0])).astimezone(self._tz).date())
        self._sim_start_date = start
        # 合成日历 reset 边界一次算好，所有迭代共用
        first_reset = dt_to_utc_ms(wall_to_utc(start, self._wall, self._tz))
        _, grid = reset_grid(first_reset, first_reset, self._wall, self._tz,
                             extra_days=config.horizon_days)
        self._synth_reset = grid                     # horizon+1 个边界
        self._synth_len = np.diff(grid)              # 各合成日长度（ms）
        self._report_cache: dict | None = None
        self._truncated_rows = 0

    def _decompose(self, ts: np.ndarray, bal: np.ndarray, eq: np.ndarray,
                   hist_initial: int) -> list[_DayProfile]:
        days, reset = reset_grid(int(ts[0]), int(ts[-1]), self._wall, self._tz)
        day_idx = np.searchsorted(reset, ts, side="right") - 1
        anchor_row = np.searchsorted(ts, reset, side="right") - 1
        anchors = np.where(anchor_row >= 0,
                           bal[np.maximum(anchor_row, 0)], np.int64(hist_initial))
        profiles = []
        for k in np.unique(day_idx):
            sel = day_idx == k
            profiles.append(_DayProfile(
                offs_ms=(ts[sel] - reset[k]).astype(np.int64),
                dbal=(bal[sel] - anchors[k]).astype(np.int64),
                deq=(eq[sel] - anchors[k]).astype(np.int64)))
        return profiles

    def _build_path(self, sampled: np.ndarray) -> pl.DataFrame:
        ts_parts, bal_parts, eq_parts = [], [], []
        balance = self._initial
        for k, d in enumerate(sampled):
            prof = self._profiles[int(d)]
            # 只保留落在合成日长度内的行（历史 DST 长日 → 短合成日截尾）
            kept = int(np.searchsorted(prof.offs_ms, self._synth_len[k],
                                       side="left"))
            self._truncated_rows += prof.offs_ms.size - kept
            if kept == 0:
                continue
            ts_parts.append(self._synth_reset[k] + prof.offs_ms[:kept])
            bal_parts.append(balance + prof.dbal[:kept])
            eq_parts.append(balance + prof.deq[:kept])
            balance = int(balance + prof.dbal[kept - 1])
        if not ts_parts:
            raise ValueError("合成路径为空（所有抽样日剖面均被截空——不应发生）")
        return pl.DataFrame({
            "ts_utc_ms": np.concatenate(ts_parts),
            "balance_micro_usd": np.concatenate(bal_parts),
            "equity_micro_usd": np.concatenate(eq_parts),
        }, schema={"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
                   "equity_micro_usd": pl.Int64})

    def _days_to_result(self, ts_utc_ms: int) -> int:
        """结果时刻 → 挑战开始后的第几个日历日（1-based）。"""
        return int(np.searchsorted(self._synth_reset, ts_utc_ms,
                                   side="right"))

    def report(self) -> dict:
        if self._report_cache is not None:
            return self._report_cache
        cfg = self.config
        rng = np.random.Generator(np.random.PCG64(cfg.seed))
        pool = len(self._profiles)

        phase_names = [p.name for p in self.ruleset.phases]
        stats = {name: {"passed": 0, "breached": {}, "incomplete": 0,
                        "days_to_pass": []} for name in phase_names}
        joint = 0
        total_days = []
        for _ in range(cfg.n_paths):
            all_passed, days_sum = True, 0
            for name in phase_names:
                sampled = sample_day_indices(rng, pool, cfg.horizon_days,
                                             cfg.block_len_mean_days)
                res = self._sim.run(self._build_path(sampled), phase=name,
                                    initial_balance_micro_usd=self._initial)
                s = stats[name]
                if isinstance(res, Passed):
                    d = self._days_to_result(res.ts_utc_ms)
                    s["passed"] += 1
                    s["days_to_pass"].append(d)
                    days_sum += d
                elif isinstance(res, Breached):
                    s["breached"][res.rule] = s["breached"].get(res.rule, 0) + 1
                    all_passed = False
                else:
                    assert isinstance(res, Incomplete)
                    s["incomplete"] += 1
                    all_passed = False
            if all_passed:
                joint += 1
                total_days.append(days_sum)

        def dist(v: list[int]) -> dict:
            if not v:
                return {"n": 0}
            a = np.asarray(v)
            return {"n": int(a.size), "mean": float(a.mean()),
                    "p10": float(np.quantile(a, 0.10)),
                    "p50": float(np.quantile(a, 0.50)),
                    "p90": float(np.quantile(a, 0.90)),
                    "max": int(a.max())}

        n = cfg.n_paths
        report = {
            "versions": {"ftmo_sim": FTMO_SIM_VERSION,
                         "ftmo_mc": FTMO_MC_VERSION,
                         "ruleset_schema": FTMO_RULESET_SCHEMA_VERSION},
            "ruleset_id": self.ruleset.ruleset_id,
            "ruleset_hash": ruleset_hash(self.ruleset),
            "config": {**self.config.model_dump(mode="json"),
                       "sim_start_date_resolved": self._sim_start_date.isoformat(),
                       "initial_balance_micro_usd_resolved": self._initial,
                       "day_profile_pool": pool},
            "phases": {
                name: {
                    "n": n,
                    "pass_rate": stats[name]["passed"] / n,
                    "breach_rate": sum(stats[name]["breached"].values()) / n,
                    "breach_by_rule": {r: c / n for r, c
                                       in sorted(stats[name]["breached"].items())},
                    "incomplete_rate": stats[name]["incomplete"] / n,
                    "days_to_pass": dist(stats[name]["days_to_pass"]),
                } for name in phase_names},
            "joint_pass_rate": joint / n,
            "days_to_pass_total": dist(total_days),
            "truncation": {"rows_dropped": int(self._truncated_rows)},
        }
        canonical_json_bytes(report)   # 自检：无 NaN/Inf、可规范化序列化
        self._report_cache = report
        return report
