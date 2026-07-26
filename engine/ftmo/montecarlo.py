"""MonteCarloChallenge——FTMO 通过率的路径级 Monte Carlo（§7.8 / §8.4）。

§8.4 与 §11 禁令 9：**禁止对单笔交易做 IID 抽样**——会丢失连败、波动
聚集、交易日边界与跨日持仓。本实现：

1. 把历史账户路径按市场时区日历日（reset 边界）切成「日剖面」（相对
   该日 reset 的时间偏移 + 相对**前日末 balance** 的 Δbalance/Δequity +
   open_fill_count/open_position_count）。基准取前日末（最后一条 ts 严格
   早于 reset 的行）：恰在午夜行计提的 swap/佣金是 Δbalance ≠ 0，重建时
   「前日末值 → reset balance」的跳变被原样保留（M4 二审）。
2. 把日剖面聚合成 **flat-to-flat episode**：隔夜持仓（日末
   open_position_count > 0）把相邻日粘成一个 episode，episode 两端
   账户必然无持仓。**episode 是重采样的原子单位**——在任意日边界切块
   会让合成路径从阶段外继承仓位与其后的平仓盈亏（M4 三审复现：从
   持仓次日起抽样把前日开的仓的 +10k 平仓收益带进新账户）。
3. 对 episode 序列做 **stationary block bootstrap**（Politis & Romano
   1994）：块长取几何分布（均值 = block_len_mean_days，进 config）、
   起点均匀、环回。episode 内与块内的序列相关都被保留。
4. 每次迭代把抽样出的 episode 逐日拼回完整账户路径（Δ 为 micro USD
   加性平移，balance 逐日链接，episode 边界处账户无持仓、balance ==
   equity），并前置开局基准行（fills=0, pos=0），交给同一个
   ChallengeSimulator 判定——判定语义只有一份实现。

合成日历（M4 二审/三审修订）：

- 剖面只放**可交易日槽** = 市场时区的周一至周五且非全闭市假日
  （假日经 engine.clock.MarketHours / holidays.py 判定，构造时注入，
  例如 2026-04-03 Good Friday 不是槽）。周末/假日留空，「通过天数」
  按含周末假日的日历日计。
- 历史中的**非交易日**：纯快照日（无成交、无持仓、无账户变动）直接
  剔除并计数（对结果无影响——二审复现：一条周六 flat snapshot 曾把
  通过率从 1.00 稀释到 0.47）；含经济内容的非交易日未实现重放语义，
  fail-closed 拒绝。剔除后剖面全部来自 24 小时日（DST 跳变只发生在
  周日），若仍出现剖面超出槽长即报错，不静默截断。
- **两阶段顺序重放**：每次迭代抽一条贯穿全部阶段的 episode 流，
  phase2 从 phase1 通过槽之后的下一个 episode 边界接续消费（账户重置
  为初始资金）——joint_pass_rate 是顺序完成两阶段的路径概率；后续
  阶段只在前一阶段通过时模拟，其 pass_rate 是条件通过率
  （report 中 conditional_on_previous_pass 标注）。

所有账户金额在整数 micro 域；概率/分位数是输出统计量，不参与阈值比较。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite

import numpy as np
import polars as pl
from pydantic import BaseModel, ConfigDict, Field, field_validator

from engine.backtest.run import canonical_json_bytes
from engine.clock.market_hours import MarketHours
from engine.clock.timebase import dt_to_utc_ms, parse_wall_tz, utc_ms_to_dt, wall_to_utc
from engine.ftmo.ruleset import (FTMO_RULESET_SCHEMA_VERSION, Ruleset,
                                 ruleset_hash)
from engine.ftmo.simulator import (COL_FILLS, COL_POSITIONS, FTMO_SIM_VERSION,
                                   Breached, ChallengeSimulator, Incomplete,
                                   Passed, require_challenge_start, reset_grid,
                                   validate_account_path)

FTMO_MC_VERSION = "ftmo-mc-1.4.0"   # 1.4.0: DST 错位周剖面**槽长匹配放置**
                                     # ——episode 只放进每日剖面跨度均落在
                                     # 目标槽长内的位置（25h 布拉格日剖面
                                     # 不再落 24h 槽直接报错，而是按槽长
                                     # 匹配重抽块起点；重抽计数进 report，
                                     # 无可行放置仍 fail-closed 报错）
                                     # （M5，m5-backlog 4 第 2 项）
                                     # 1.3.0: 槽资格 = Prague reset 区间与
                                     # open_intervals 相交（错位周的布拉格周日
                                     # 晚间是开市时段，weekday 过滤误杀；假日/
                                     # 维护窗/early-close 全走 MarketHours）；
                                     # 源/重建成交事件逐行 is_open 校验（DST
                                     # 错位搬运落进维护窗即拒绝）；右删失
                                     # episode 剔除出池并入 report
                                     # （M4 四审 2026-07-26）
                                     # 1.2.0: flat-to-flat episode 原子重采样、
                                     # 可交易日槽接入市场假日日历、非交易日
                                     # 剖面 fail-closed、开局基准行前置
                                     # （M4 三审 2026-07-26）
                                     # 1.1.0: 前日末基准、工作日槽、顺序重放


class MonteCarloConfig(BaseModel):
    """全部进 report（§8.4：块长必须在 config 中记录）。strict：
    bool/str 不得静默转数值（与 ruleset schema 同标准）。"""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    n_paths: int = Field(ge=1, le=1_000_000)
    horizon_days: int = Field(ge=1, le=3650)      # 每阶段模拟的可交易日槽数
    block_len_mean_days: float = Field(ge=1.0)    # 块长均值（episode 计）
    seed: int = Field(ge=0, lt=2 ** 32)
    sim_start_date: date | None = Field(default=None, strict=False)
    initial_balance_micro_usd: int | None = Field(default=None, gt=0)

    @field_validator("block_len_mean_days")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not isfinite(v):
            raise ValueError(f"block_len_mean_days 必须为有限数: {v!r}")
        return v

    @field_validator("sim_start_date", mode="before")
    @classmethod
    def _v_start(cls, v):
        """只收 None / date / ISO 串——lax date 会把 Unix 整数静默解析
        （M4 四审 2026-07-26）。"""
        if v is None or (isinstance(v, date) and not isinstance(v, datetime)):
            return v
        if isinstance(v, str):
            return date.fromisoformat(v)
        raise ValueError(
            f"sim_start_date 必须是 ISO 日期串或 date（拒绝 Unix 整数等）: {v!r}")


@dataclass(frozen=True)
class _DayProfile:
    offs_ms: np.ndarray    # 相对该日 reset 的偏移，严格递增
    dbal: np.ndarray       # balance − 前日末 balance（int64 micro）
    deq: np.ndarray        # equity − 前日末 balance（int64 micro）
    fills: np.ndarray      # open_fill_count（int64）
    pos: np.ndarray        # open_position_count（int64）
    events: np.ndarray     # bool：成交事件行（fills>0 或仓位数变化）——
                           # 源与重建两侧都要逐行过 MarketHours.is_open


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
                 config: MonteCarloConfig, market_hours: MarketHours):
        """market_hours：该账户所交易市场的开放/假日日历（engine.clock），
        决定哪些日历日是可交易槽——周末与全闭市假日不是。"""
        self.ruleset = ruleset
        self.config = config
        self._mh = market_hours
        self._sim = ChallengeSimulator(ruleset)

        # 全 ruleset 单一 reset 口径（当前 schema 各 phase 均为布拉格午夜；
        # 口径不一致的 ruleset 需要每 phase 独立分解——出现时拒绝，不猜）
        resets = {p.max_daily_loss.reset for p in ruleset.phases}
        if len(resets) != 1:
            raise ValueError(f"各 phase 的 reset 口径不一致，未实现: {sorted(resets)}")
        self._wall, self._tz = parse_wall_tz(next(iter(resets)))
        self._tradable_cache: dict[date, bool] = {}

        need_fills = any(p.min_trading_days > 0 for p in ruleset.phases)
        ap = validate_account_path(account_path, require_fills=need_fills)
        require_challenge_start(ap)   # 首行必须是开局基准行（M4 三审）
        hist_initial = int(ap.bal[0])
        self._initial = (config.initial_balance_micro_usd
                         if config.initial_balance_micro_usd is not None
                         else hist_initial)
        self._episodes = self._decompose(ap, hist_initial)
        if not self._episodes:
            raise ValueError(
                "历史路径没有任何可入池的完整 episode"
                "（可交易日剖面为空，或全部被右删失剔除——"
                f"censored_days={self._censored_episode_days}）")
        self._max_ep_days = max(len(e) for e in self._episodes)

        start = (config.sim_start_date if config.sim_start_date is not None
                 else utc_ms_to_dt(int(ap.ts[0])).astimezone(self._tz).date())
        self._sim_start_date = start
        # 可交易日槽日历一次算好（贯穿全部阶段 + episode 对齐余量），
        # 所有迭代共用
        n_phases = len(ruleset.phases)
        self._n_days_needed = n_phases * (config.horizon_days + self._max_ep_days)
        slot_dates: list[date] = []
        d = start
        while len(slot_dates) < self._n_days_needed:
            if self._tradable(d):
                slot_dates.append(d)
            d += timedelta(days=1)
        self._slot_dates = slot_dates
        self._slot_reset = np.array(
            [dt_to_utc_ms(wall_to_utc(x, self._wall, self._tz))
             for x in slot_dates], dtype=np.int64)
        self._slot_len = np.array(
            [dt_to_utc_ms(wall_to_utc(x + timedelta(days=1), self._wall, self._tz)) - r
             for x, r in zip(slot_dates, self._slot_reset)], dtype=np.int64)
        self._report_cache: dict | None = None
        self._slotlen_redraws = 0

    def _reset_ms(self, d: date) -> int:
        return dt_to_utc_ms(wall_to_utc(d, self._wall, self._tz))

    def _tradable(self, d: date) -> bool:
        """可交易日：该 reset 日历日区间 [reset_d, reset_{d+1}) 与市场
        开放区间相交（M4 四审：weekday/full-close 近似会误杀 DST 错位周
        的布拉格周日晚间开市时段，并绕过 early-close/维护窗结构；改由
        MarketHours.open_intervals 判定）。"""
        if d not in self._tradable_cache:
            self._tradable_cache[d] = self._mh.open_ms_between(
                self._reset_ms(d), self._reset_ms(d + timedelta(days=1))) > 0
        return self._tradable_cache[d]

    def _decompose(self, ap, hist_initial: int) -> list[list[_DayProfile]]:
        """日剖面 → flat-to-flat episode 列表。"""
        ts, bal = ap.ts, ap.bal
        day_dates, reset = reset_grid(int(ts[0]), int(ts[-1]), self._wall, self._tz)
        day_idx = np.searchsorted(reset, ts, side="right") - 1
        fills = (ap.fills if ap.fills is not None
                 else np.zeros(ts.size, dtype=np.int64))
        self._dropped_null_days = 0
        episodes: list[list[_DayProfile]] = []
        prev_end_pos = 0
        for k in np.unique(day_idx):
            sel = np.flatnonzero(day_idx == k)
            i0 = int(sel[0])
            # 基准 = 前日末 balance（严格早于本日 reset 的最后一行）；
            # 首日之前没有行 → 初始资金。恰在 reset 的行属本日，其
            # swap/佣金跳变保留在 dbal[0] 中
            base = int(bal[i0 - 1]) if i0 > 0 else hist_initial
            carry_in = prev_end_pos
            pos_day = ap.pos[sel].astype(np.int64)
            fills_day = fills[sel].astype(np.int64)
            prev_pos = np.concatenate(([carry_in], pos_day[:-1]))
            prof = _DayProfile(
                offs_ms=(ts[sel] - reset[k]).astype(np.int64),
                dbal=(bal[sel] - base).astype(np.int64),
                deq=(ap.eq[sel] - base).astype(np.int64),
                fills=fills_day, pos=pos_day,
                events=(fills_day > 0) | (pos_day != prev_pos))
            prev_end_pos = int(pos_day[-1])
            d = day_dates[int(k)]
            if not self._tradable(d):
                is_null = (carry_in == 0 and int(pos_day.max()) == 0
                           and int(fills_day.max()) == 0
                           and not prof.dbal.any() and not prof.deq.any())
                if is_null:
                    # 纯快照日（无任何经济内容的非交易日）：剔除无损——
                    # 留着会稀释剖面池（M4 三审复现：通过率 1.00 → 0.47）
                    self._dropped_null_days += 1
                    continue
                raise ValueError(
                    f"{d}: 非交易日存在经济内容（持仓/成交/账户变动）——"
                    "其重放语义未实现，拒绝（fail-closed，M4 三审 2026-07-26）")
            for t in ts[sel][prof.events]:
                if not self._mh.is_open(int(t)):
                    raise ValueError(
                        f"{d}: 源路径成交事件发生在闭市时段（ts={int(t)}，"
                        "维护窗/early-close/假日）——数据或市场日历有误，"
                        "拒绝（M4 四审 2026-07-26）")
            if carry_in > 0 and episodes:
                episodes[-1].append(prof)   # 隔夜持仓：粘进当前 episode
            else:
                episodes.append([prof])     # flat 边界：新 episode
        # 右删失：历史末 episode 若仍持仓（未见平仓），重复抽样会让下一
        # 份剖面首行把 pos 无事件地清零并凭空继承收益——不得进池
        # （M4 四审 2026-07-26）；剔除量入 report
        self._censored_episode_days = 0
        if episodes and int(episodes[-1][-1].pos[-1]) != 0:
            self._censored_episode_days = len(episodes.pop())
        return episodes

    # ---------- 重建 ----------

    _MAX_PLACE_ATTEMPTS = 10_000   # 同一槽位连续重抽上限（超过 = 结构不相容）

    def _episode_fits(self, ep: list[_DayProfile], pos: int) -> bool:
        """episode 自槽 pos 起逐日放置时的结构匹配（mc-1.4.0）：
        (a) 每日剖面跨度在对应槽长内（25h 剖面不落 24h 槽）；
        (b) 每个成交事件重建后仍在开市时段（工作日正午剖面不落周日槽
            ——周日纽约白天闭市，M4 四审的 is_open 契约在放置层前拉）。
        超出槽日历的位置不判定（该日不会被 _build_path 消费；万一消费，
        _build_path 的 fail-closed 兜底）。"""
        for j, prof in enumerate(ep):
            k = pos + j
            if k >= self._slot_len.size:
                return True
            if int(prof.offs_ms[-1]) >= int(self._slot_len[k]):
                return False
            base = int(self._slot_reset[k])
            for off in prof.offs_ms[prof.events]:
                if not self._mh.is_open(base + int(off)):
                    return False
        return True

    def _sample_day_stream(self, rng: np.random.Generator,
                           ) -> tuple[list[_DayProfile], list[int]]:
        """episode 级 stationary block bootstrap（几何块长、均匀起点、
        环回）→ 展开为日剖面流 + episode 实例 id。

        槽长匹配放置（mc-1.4.0）：episode 放不进当前位置（如 25h 布拉格
        日剖面对 24h 槽）→ 结束当前块、重抽新块起点，重抽计数进
        report。同一位置连抽 _MAX_PLACE_ATTEMPTS 次仍无可行 episode →
        报错（与历史 DST 结构不相容，不静默；建议换 sim_start_date）。"""
        p = 1.0 / self.config.block_len_mean_days
        days: list[_DayProfile] = []
        ep_ids: list[int] = []
        inst = 0
        attempts_here = 0
        while len(days) < self._n_days_needed:
            start = int(rng.integers(0, len(self._episodes)))
            length = int(rng.geometric(p))
            placed_in_block = False
            for off in range(length):
                ep = self._episodes[(start + off) % len(self._episodes)]
                if not self._episode_fits(ep, len(days)):
                    if not placed_in_block:
                        attempts_here += 1
                        if attempts_here >= self._MAX_PLACE_ATTEMPTS:
                            raise ValueError(
                                f"槽 {self._slot_dates[min(len(days), len(self._slot_dates) - 1)]} "
                                f"连续 {attempts_here} 次重抽无可放置 episode"
                                "——历史剖面与目标槽结构不相容：剖面日长"
                                "超出槽长（如 25h 剖面对 24h 槽），或成交"
                                "事件重建后落在目标槽的闭市时段（DST 错位/"
                                "假日结构）——拒绝静默截断/重放；请改用与"
                                "历史同一 DST 结构的 sim_start_date")
                    self._slotlen_redraws += 1
                    break                      # 结束本块，重抽新块起点
                for prof in ep:
                    days.append(prof)
                    ep_ids.append(inst)
                inst += 1
                placed_in_block = True
                attempts_here = 0
                if len(days) >= self._n_days_needed:
                    break
        return days, ep_ids

    def _build_path(self, slot_lo: int, day_refs: list[_DayProfile]) -> pl.DataFrame:
        """slots [slot_lo, slot_lo+len(day_refs)) 上逐日拼接剖面；前置
        开局基准行（槽首 reset 前 1ms，fills=0、pos=0）。"""
        base_ts = int(self._slot_reset[slot_lo]) - 1
        parts: dict[str, list[np.ndarray]] = {
            "ts_utc_ms": [np.array([base_ts], dtype=np.int64)],
            "balance_micro_usd": [np.array([self._initial], dtype=np.int64)],
            "equity_micro_usd": [np.array([self._initial], dtype=np.int64)],
            COL_FILLS: [np.zeros(1, dtype=np.int64)],
            COL_POSITIONS: [np.zeros(1, dtype=np.int64)]}
        balance = self._initial
        for j, prof in enumerate(day_refs):
            k = slot_lo + j
            if int(prof.offs_ms[-1]) >= int(self._slot_len[k]):
                # mc-1.4.0 起放置由 _sample_day_stream 槽长匹配保证，
                # 此处仅作 fail-closed 兜底（不可达即为不变式）
                raise ValueError(
                    "日剖面超出槽长（历史日与目标槽日历日长度不同，如 DST "
                    "跳变周日剖面落入 23/24h 槽）——拒绝静默截断")
            row_ts = self._slot_reset[k] + prof.offs_ms
            for t in row_ts[prof.events]:
                # 重建后的成交事件必须仍落在开市时段：布拉格墙上偏移
                # 跨 DST 错位周搬运会落进纽约维护窗/early-close
                # （M4 四审复现：1 月 22:30 布拉格的合法成交搬到错位周
                # 后 = 纽约 17:30 维护窗）
                if not self._mh.is_open(int(t)):
                    raise ValueError(
                        f"重建路径的成交事件落在闭市时段（slot "
                        f"{self._slot_dates[k]}，ts={int(t)}）——历史时段与"
                        "模拟窗口跨 DST 错位/假日结构不相容，拒绝静默重放；"
                        "请改用与历史同一 DST 结构的 sim_start_date"
                        "（M4 四审 2026-07-26）")
            parts["ts_utc_ms"].append(row_ts)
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

    # ---------- 模拟与报告 ----------

    def report(self) -> dict:
        if self._report_cache is not None:
            return self._report_cache
        cfg = self.config
        rng = np.random.Generator(np.random.PCG64(cfg.seed))
        phases = self.ruleset.phases
        self._slotlen_redraws = 0     # 槽长匹配的块重抽计数（mc-1.4.0）

        stats = {p.name: {"n_simulated": 0, "passed": 0, "breached": {},
                          "incomplete": 0, "days_to_pass": []} for p in phases}
        joint = 0
        total_days = []
        for _ in range(cfg.n_paths):
            day_stream, ep_ids = self._sample_day_stream(rng)
            cursor = 0
            all_passed = True
            last_pass_slot = -1
            for ph in phases:
                res = self._sim.run(
                    self._build_path(cursor,
                                     day_stream[cursor:cursor + cfg.horizon_days]),
                    phase=ph.name,
                    # MC 是自己所建合成路径的可信声明方（M4 四审）
                    challenge_start_ts_utc_ms=int(self._slot_reset[cursor]) - 1,
                    initial_balance_micro_usd=self._initial)
                s = stats[ph.name]
                s["n_simulated"] += 1
                if isinstance(res, Passed):
                    pass_slot = self._slot_of(res.ts_utc_ms)
                    s["passed"] += 1
                    s["days_to_pass"].append(
                        (self._slot_dates[pass_slot]
                         - self._slot_dates[cursor]).days + 1)
                    last_pass_slot = pass_slot
                    # 下一阶段从通过槽之后的下一个 episode 边界接续——
                    # 从 episode 中间起步会继承阶段外的持仓（三审阻断项）
                    nxt = pass_slot + 1
                    while (nxt < len(ep_ids)
                           and ep_ids[nxt] == ep_ids[pass_slot]):
                        nxt += 1
                    cursor = nxt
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
                       "bootstrap_unit": "flat_to_flat_episode",
                       "episode_pool": len(self._episodes),
                       "max_episode_days": self._max_ep_days,
                       "phase_chaining": "sequential"},
            "calendar": {
                "slot_policy": "market_open_interval_overlap",
                "slot_length_matching": "profile_span_within_slot",   # mc-1.4.0
                "slotlen_block_redraws": int(self._slotlen_redraws),
                "market_tz": str(self._mh.tz),
                "dropped_null_nontradable_days": int(self._dropped_null_days),
                "right_censored_episode_days": int(self._censored_episode_days)},
            "phases": {p.name: phase_block(i, p.name)
                       for i, p in enumerate(phases)},
            "joint_pass_rate": joint / cfg.n_paths,   # 顺序完成全部阶段的路径概率
            "days_to_pass_total": dist(total_days),
        }
        canonical_json_bytes(report)   # 自检：无 NaN/Inf、可规范化序列化
        self._report_cache = report
        return report
