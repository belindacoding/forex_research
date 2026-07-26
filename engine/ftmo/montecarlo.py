"""MonteCarloChallenge——FTMO 通过率的路径级 Monte Carlo（§7.8 / §8.4）。

§8.4 与 §11 禁令 9：**禁止对单笔交易做 IID 抽样**——会丢失连败、波动
聚集、交易日边界与跨日持仓。本实现：

1. 把历史账户路径按市场时区日历日（reset 边界）切成「日剖面」：
   每日各行相对该日 reset 瞬间的时间偏移 + 相对**前日末 balance**的
   Δbalance / Δequity，以及 open_fill_count / open_position_count。
   基准取前日末（最后一条 ts 严格早于 reset 的行）而非该日锚：恰在
   午夜行计提的 swap/佣金是 Δbalance ≠ 0，重建时「前日末值 → reset
   balance」的跳变被原样保留（M4 二审 2026-07-26：锚基准会把该跳变
   吞成 0，污染总亏损与次日锚）。日内 equity 形状被完整保留。
2. 对日剖面序列做 **stationary block bootstrap**（Politis & Romano 1994）：
   块长取几何分布（均值 = block_len_mean_days，进 config），起点均匀，
   环回衔接。日间序列相关在块内保留。
3. 每次迭代把抽样出的日剖面逐日拼回完整账户路径（Δ 为 micro USD 加性
   平移，balance 逐日链接；与引擎 usd_per_r 定额风险的加性 P&L 口径
   一致），交给同一个 ChallengeSimulator 判定——判定语义只有一份实现。

合成日历（M4 二审修订）：

- 日剖面只放在**工作日槽**（市场时区周一至周五），周末留空——把交易日
  压进连续日历日会让「通过天数」偏乐观约 5/7。交易所假日仍被当作可
  交易槽，属已知乐观偏差，记录于此（假日日历接入是 engine.clock 的
  M5+ 事项）。horizon_days = 每阶段的工作日槽数。
- 历史 DST 25 小时日剖面落进 23/24 小时槽时，超出槽长的尾部行**不丢
  弃**——按原顺序打包到槽末最后若干毫秒（值不变，仅时刻贴近午夜；
  丢弃可能恰好删掉唯一的违规行）。打包量在 report.repacking 中记录；
  打包位置若与既有行冲突（分钟级路径实际不可能）直接报错，不静默。
- **两阶段顺序重放**：每次迭代抽一条贯穿全部阶段的日剖面流，phase2
  从 phase1 通过槽的下一槽接续消费（账户重置为初始资金）——
  joint_pass_rate 是顺序完成两阶段的路径概率，不是独立边际乘积；
  后续阶段只在前一阶段通过时模拟，其 pass_rate 是条件通过率
  （report 中 conditional_on_previous_pass 标注）。

所有账户金额在整数 micro 域；概率/分位数是输出统计量，不参与阈值比较。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from math import isfinite

import numpy as np
import polars as pl
from pydantic import BaseModel, ConfigDict, Field, field_validator

from engine.backtest.run import canonical_json_bytes
from engine.clock.timebase import dt_to_utc_ms, parse_wall_tz, utc_ms_to_dt, wall_to_utc
from engine.ftmo.ruleset import (FTMO_RULESET_SCHEMA_VERSION, Ruleset,
                                 ruleset_hash)
from engine.ftmo.simulator import (COL_FILLS, COL_POSITIONS, FTMO_SIM_VERSION,
                                   Breached, ChallengeSimulator, Incomplete,
                                   Passed, reset_grid, validate_account_path)

FTMO_MC_VERSION = "ftmo-mc-1.1.0"   # 1.1.0: 前日末基准（午夜跳变保真）、
                                     # 工作日槽日历、DST 溢出打包不丢行、
                                     # 两阶段顺序重放、日剖面携带
                                     # fills/positions（M4 二审 2026-07-26）


class MonteCarloConfig(BaseModel):
    """全部进 report（§8.4：块长必须在 config 中记录）。strict：
    bool/str 不得静默转数值（与 ruleset schema 同标准）。"""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    n_paths: int = Field(ge=1, le=1_000_000)
    horizon_days: int = Field(ge=1, le=3650)      # 每阶段模拟的工作日槽数
    block_len_mean_days: float = Field(ge=1.0)
    seed: int = Field(ge=0, lt=2 ** 32)
    sim_start_date: date | None = Field(default=None, strict=False)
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
    dbal: np.ndarray       # balance − 前日末 balance（int64 micro）
    deq: np.ndarray        # equity − 前日末 balance（int64 micro）
    fills: np.ndarray      # open_fill_count（int64）
    pos: np.ndarray        # open_position_count（int64）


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

        # 全 ruleset 单一 reset 口径（当前 schema 各 phase 均为布拉格午夜；
        # 口径不一致的 ruleset 需要每 phase 独立分解——出现时拒绝，不猜）
        resets = {p.max_daily_loss.reset for p in ruleset.phases}
        if len(resets) != 1:
            raise ValueError(f"各 phase 的 reset 口径不一致，未实现: {sorted(resets)}")
        self._wall, self._tz = parse_wall_tz(next(iter(resets)))

        need_fills = any(p.min_trading_days > 0 for p in ruleset.phases)
        ap = validate_account_path(account_path, require_fills=need_fills)
        hist_initial = int(ap.bal[0])
        self._initial = (config.initial_balance_micro_usd
                         if config.initial_balance_micro_usd is not None
                         else hist_initial)
        self._profiles = self._decompose(ap, hist_initial)
        if not self._profiles:
            raise ValueError("历史路径没有任何含数据的日历日")

        start = (config.sim_start_date if config.sim_start_date is not None
                 else utc_ms_to_dt(int(ap.ts[0])).astimezone(self._tz).date())
        self._sim_start_date = start
        # 工作日槽日历一次算好（贯穿全部阶段），所有迭代共用
        n_slots = config.horizon_days * len(ruleset.phases)
        slot_dates: list[date] = []
        d = start
        while len(slot_dates) < n_slots:
            if d.weekday() < 5:
                slot_dates.append(d)
            d += timedelta(days=1)
        self._slot_dates = slot_dates
        self._slot_reset = np.array(
            [dt_to_utc_ms(wall_to_utc(x, self._wall, self._tz))
             for x in slot_dates], dtype=np.int64)
        self._slot_len = np.array(
            [dt_to_utc_ms(wall_to_utc(x + timedelta(days=1), self._wall, self._tz)) - r
             for x, r in zip(slot_dates, self._slot_reset)], dtype=np.int64)
        self._repacked_rows = 0
        self._report_cache: dict | None = None

    def _decompose(self, ap, hist_initial: int) -> list[_DayProfile]:
        ts, bal = ap.ts, ap.bal
        _days, reset = reset_grid(int(ts[0]), int(ts[-1]), self._wall, self._tz)
        day_idx = np.searchsorted(reset, ts, side="right") - 1
        fills = (ap.fills if ap.fills is not None
                 else np.zeros(ts.size, dtype=np.int64))
        profiles = []
        for k in np.unique(day_idx):
            sel = np.flatnonzero(day_idx == k)
            i0 = int(sel[0])
            # 基准 = 前日末 balance（严格早于本日 reset 的最后一行）；
            # 首日之前没有行 → 初始资金。恰在 reset 的行属本日，其
            # swap/佣金跳变保留在 dbal[0] 中
            base = int(bal[i0 - 1]) if i0 > 0 else hist_initial
            profiles.append(_DayProfile(
                offs_ms=(ts[sel] - reset[k]).astype(np.int64),
                dbal=(bal[sel] - base).astype(np.int64),
                deq=(ap.eq[sel] - base).astype(np.int64),
                fills=fills[sel].astype(np.int64),
                pos=ap.pos[sel].astype(np.int64)))
        return profiles

    def _slot_offsets(self, prof: _DayProfile, slot_len: int) -> np.ndarray:
        """剖面偏移适配槽长：溢出行打包到槽末，保序、保值、不丢行。"""
        n_over = prof.offs_ms.size - int(
            np.searchsorted(prof.offs_ms, slot_len, side="left"))
        if n_over == 0:
            return prof.offs_ms
        packed_start = slot_len - n_over
        n_in = prof.offs_ms.size - n_over
        if n_in and int(prof.offs_ms[n_in - 1]) >= packed_start:
            raise ValueError(
                "DST 溢出行打包与槽内既有行冲突（槽末毫秒被占用）——"
                "分钟级路径不应发生，拒绝静默扭曲")
        offs = prof.offs_ms.copy()
        offs[n_in:] = packed_start + np.arange(n_over)
        self._repacked_rows += n_over
        return offs

    def _build_path(self, slot_lo: int, stream: np.ndarray) -> pl.DataFrame:
        """slots [slot_lo, slot_lo+len(stream)) 上逐日拼接抽样剖面。"""
        parts: dict[str, list[np.ndarray]] = {c: [] for c in (
            "ts_utc_ms", "balance_micro_usd", "equity_micro_usd",
            COL_FILLS, COL_POSITIONS)}
        balance = self._initial
        for j, d in enumerate(stream):
            k = slot_lo + j
            prof = self._profiles[int(d)]
            offs = self._slot_offsets(prof, int(self._slot_len[k]))
            parts["ts_utc_ms"].append(self._slot_reset[k] + offs)
            parts["balance_micro_usd"].append(balance + prof.dbal)
            parts["equity_micro_usd"].append(balance + prof.deq)
            parts[COL_FILLS].append(prof.fills)
            parts[COL_POSITIONS].append(prof.pos)
            balance = int(balance + prof.dbal[-1])
        return pl.DataFrame(
            {c: np.concatenate(v) for c, v in parts.items()},
            schema={c: pl.Int64 for c in parts})

    def _slot_of(self, ts_utc_ms: int) -> int:
        return int(np.searchsorted(self._slot_reset, ts_utc_ms, side="right")) - 1

    def report(self) -> dict:
        if self._report_cache is not None:
            return self._report_cache
        cfg = self.config
        rng = np.random.Generator(np.random.PCG64(cfg.seed))
        pool = len(self._profiles)
        phases = self.ruleset.phases
        n_slots_total = cfg.horizon_days * len(phases)

        stats = {p.name: {"n_simulated": 0, "passed": 0, "breached": {},
                          "incomplete": 0, "days_to_pass": []} for p in phases}
        joint = 0
        total_days = []
        for _ in range(cfg.n_paths):
            stream = sample_day_indices(rng, pool, n_slots_total,
                                        cfg.block_len_mean_days)
            cursor = 0
            all_passed = True
            last_pass_slot = -1
            for ph in phases:
                res = self._sim.run(
                    self._build_path(cursor,
                                     stream[cursor:cursor + cfg.horizon_days]),
                    phase=ph.name, initial_balance_micro_usd=self._initial)
                s = stats[ph.name]
                s["n_simulated"] += 1
                if isinstance(res, Passed):
                    pass_slot = self._slot_of(res.ts_utc_ms)
                    s["passed"] += 1
                    s["days_to_pass"].append(
                        (self._slot_dates[pass_slot]
                         - self._slot_dates[cursor]).days + 1)
                    cursor = pass_slot + 1
                    last_pass_slot = pass_slot
                else:
                    if isinstance(res, Breached):
                        s["breached"][res.rule] = s["breached"].get(res.rule, 0) + 1
                    else:
                        assert isinstance(res, Incomplete)
                        s["incomplete"] += 1
                    all_passed = False
                    break   # 顺序重放：前一阶段未通过，后续阶段不模拟
            if all_passed:
                joint += 1
                total_days.append(
                    (self._slot_dates[last_pass_slot]
                     - self._slot_dates[0]).days + 1)

        def dist(v: list[int]) -> dict:
            if not v:
                return {"n": 0}
            a = np.asarray(v)
            return {"n": int(a.size), "mean": float(a.mean()),
                    "p10": float(np.quantile(a, 0.10)),
                    "p50": float(np.quantile(a, 0.50)),
                    "p90": float(np.quantile(a, 0.90)),
                    "max": int(a.max())}

        def phase_block(i: int, name: str) -> dict:
            s = stats[name]
            n = s["n_simulated"]
            block = {"n_simulated": n,
                     "conditional_on_previous_pass": i > 0,
                     "days_to_pass": dist(s["days_to_pass"])}
            if n == 0:
                block.update(pass_rate=None, breach_rate=None,
                             breach_by_rule={}, incomplete_rate=None)
            else:
                block.update(
                    pass_rate=s["passed"] / n,
                    breach_rate=sum(s["breached"].values()) / n,
                    breach_by_rule={r: c / n
                                    for r, c in sorted(s["breached"].items())},
                    incomplete_rate=s["incomplete"] / n)
            return block

        report = {
            "versions": {"ftmo_sim": FTMO_SIM_VERSION,
                         "ftmo_mc": FTMO_MC_VERSION,
                         "ruleset_schema": FTMO_RULESET_SCHEMA_VERSION},
            "ruleset_id": self.ruleset.ruleset_id,
            "ruleset_hash": ruleset_hash(self.ruleset),
            "config": {**self.config.model_dump(mode="json"),
                       "sim_start_date_resolved": self._sim_start_date.isoformat(),
                       "initial_balance_micro_usd_resolved": self._initial,
                       "day_profile_pool": pool,
                       "phase_chaining": "sequential"},
            "phases": {p.name: phase_block(i, p.name)
                       for i, p in enumerate(phases)},
            "joint_pass_rate": joint / cfg.n_paths,   # 顺序完成全部阶段的路径概率
            "days_to_pass_total": dist(total_days),
            "repacking": {"rows_repacked_at_slot_end": int(self._repacked_rows)},
        }
        canonical_json_bytes(report)   # 自检：无 NaN/Inf、可规范化序列化
        self._report_cache = report
        return report
