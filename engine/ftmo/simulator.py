"""ChallengeSimulator——账户路径上的 FTMO 规则判定（PROJECT_SPEC.md §7.8）。

输入是账户路径 (ts_utc_ms, balance_micro_usd, equity_micro_usd)，即
account_events.parquet，**不是 closed trades**：仅凭已平仓交易无法判定
持仓过程中的浮亏是否触及日内限制，也无法正确处理跨午夜持仓、swap
与佣金——这是本模块存在的理由（M4 核心验收用例）。

口径（全部由 ruleset 声明，本模块只实现 Literal 允许的取值）：

- 日内亏损：阈值 = reset 时刻的 balance − 初始资金 × limit_pct。
  reset 时刻的 balance = 最后一条 ts ≤ reset 瞬间的行的 balance
  （balance 是事件驱动的阶梯函数；恰在 reset 时刻的行属于新的一天，
  其 balance 就是锚——midnight 计提的 swap/佣金因此计入锚）。
  阈值锚定 balance 而非 equity ⇒ 跨午夜浮亏整体计入新一天。
- counter=equity：任一行 equity < 阈值即违规（"不得低于"，严格 <；
  恰好等于阈值不违规）。
- 总亏损 static：任一行 equity < 初始资金 − 初始资金 × limit_pct 即违规。
- reset 边界经 engine.clock（wall_to_utc + zoneinfo），不手写时区偏移；
  DST 由 tz database 处理（布拉格午夜 = 23:00 UTC(CET) / 22:00 UTC(CEST)）。
- 全部阈值比较在整数 micro USD 域；百分比经 Fraction 精确换算
  （ruleset.pct_amount_micro，悲观取整）。

判定次序（逐行时序扫描的向量化等价形式）：

1. 首个违规行 → Breached(rule, ts)。同一行同时越过两条线时报
   阈值更高（先被跌破）的一条，同高报 max_daily_loss。
2. 无违规时，首个满足「balance ≥ 初始 + 目标金额 且 equity == balance
  （无持仓）且 已计交易日 ≥ min_trading_days」的行 → Passed(ts)。
   违规与达标同行时判违规（悲观）。
3. 路径走完两者皆无 → Incomplete(reasons)。

交易日（min_trading_days 口径）：balance 在某布拉格日内发生过变化即计
为交易日。佣金开仓即入账（fm-1.4.0），任何开仓当行 balance 必变，故
该口径与「当日有成交」一致；纯持仓日的 swap 若入 balance 会被高估为
交易日——接入 M5 account_events 分化时复核（docs/m5-backlog.md 第 4 项）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta, tzinfo

import numpy as np
import polars as pl

from engine.clock.timebase import dt_to_utc_ms, parse_wall_tz, utc_ms_to_dt, wall_to_utc
from engine.ftmo.ruleset import PhaseRules, Ruleset, pct_amount_micro

FTMO_SIM_VERSION = "ftmo-sim-1.0.0"

RULE_MAX_DAILY_LOSS = "max_daily_loss"
RULE_MAX_TOTAL_LOSS = "max_total_loss"


class AccountPathError(Exception):
    pass


@dataclass(frozen=True)
class Passed:
    phase: str
    ts_utc_ms: int          # 首次满足全部通过条件的行
    trading_days: int


@dataclass(frozen=True)
class Breached:
    phase: str
    rule: str               # RULE_MAX_DAILY_LOSS | RULE_MAX_TOTAL_LOSS
    ts_utc_ms: int          # 首个违规行（精确到路径分辨率）


@dataclass(frozen=True)
class Incomplete:
    phase: str
    reasons: tuple[str, ...]   # profit_target_not_reached /
                               # min_trading_days_not_met / open_position_at_end


_REQUIRED_COLS = {"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
                  "equity_micro_usd": pl.Int64}


def validate_account_path(df: pl.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """schema/dtype/null/时序全部 fail-closed；返回 (ts, balance, equity)。"""
    if not isinstance(df, pl.DataFrame):
        raise AccountPathError(f"account_path 必须是 polars DataFrame: {type(df)}")
    if df.height == 0:
        raise AccountPathError("account_path 为空")
    for col, dtype in _REQUIRED_COLS.items():
        if col not in df.columns:
            raise AccountPathError(f"缺列 {col}（需 {sorted(_REQUIRED_COLS)}）")
        if df.schema[col] != dtype:
            raise AccountPathError(
                f"{col} dtype 必须为 {dtype}（整数 micro 域），实为 {df.schema[col]}")
        if df[col].null_count():
            raise AccountPathError(f"{col} 含 null")
    ts = df["ts_utc_ms"].to_numpy()
    if ts.size > 1 and not np.all(np.diff(ts) > 0):
        raise AccountPathError("ts_utc_ms 必须严格递增（无乱序、无重复）")
    return ts, df["balance_micro_usd"].to_numpy(), df["equity_micro_usd"].to_numpy()


def reset_grid(ts_first_ms: int, ts_last_ms: int, wall, tz: tzinfo,
               extra_days: int = 0) -> tuple[list[date], np.ndarray]:
    """覆盖 [ts_first, ts_last] 的市场时区日历日及各日 reset 瞬间（UTC ms）。

    reset 瞬间经 engine.clock.wall_to_utc 换算，DST 两侧及跳变日由
    zoneinfo 处理。extra_days 供 Monte Carlo 取右边界。
    """
    d0 = utc_ms_to_dt(int(ts_first_ms)).astimezone(tz).date()
    d1 = utc_ms_to_dt(int(ts_last_ms)).astimezone(tz).date()
    days = [d0 + timedelta(days=i)
            for i in range((d1 - d0).days + 1 + extra_days)]
    reset = np.array([dt_to_utc_ms(wall_to_utc(d, wall, tz)) for d in days],
                     dtype=np.int64)
    return days, reset


def _cum_trading_days(bal: np.ndarray, day_idx: np.ndarray,
                      initial_micro: int) -> np.ndarray:
    """每行时点的累计交易日数（balance 变化过的不同日历日个数）。"""
    changed = np.empty(bal.size, dtype=bool)
    changed[0] = bal[0] != initial_micro
    changed[1:] = bal[1:] != bal[:-1]
    marks = np.zeros(bal.size, dtype=np.int64)
    ch = np.flatnonzero(changed)
    if ch.size:
        dch = day_idx[ch]
        first_in_day = np.ones(ch.size, dtype=bool)
        first_in_day[1:] = dch[1:] != dch[:-1]   # day_idx 单调不减
        marks[ch[first_in_day]] = 1
    return np.cumsum(marks)


class ChallengeSimulator:
    def __init__(self, ruleset: Ruleset):
        self.ruleset = ruleset

    def _resolve_phase(self, phase: str | None) -> PhaseRules:
        if phase is None:
            return self.ruleset.phases[0]   # 挑战从第一阶段开始
        return self.ruleset.phase(phase)

    def run(self, account_path: pl.DataFrame, *, phase: str | None = None,
            initial_balance_micro_usd: int | None = None,
            ) -> Passed | Breached | Incomplete:
        """对单一阶段判定一条账户路径。

        initial_balance_micro_usd 缺省取首行 balance（挑战开局态）；
        路径不从开局态开始时必须显式给出。
        """
        ph = self._resolve_phase(phase)
        ts, bal, eq = validate_account_path(account_path)
        if initial_balance_micro_usd is None:
            initial = int(bal[0])
        else:
            if (isinstance(initial_balance_micro_usd, bool)
                    or not isinstance(initial_balance_micro_usd, int)):
                raise AccountPathError(
                    f"initial_balance_micro_usd 必须为 int: {initial_balance_micro_usd!r}")
            initial = initial_balance_micro_usd
        if initial <= 0:
            raise AccountPathError(f"初始资金必须为正: {initial}")

        wall, tz = parse_wall_tz(ph.max_daily_loss.reset)
        days, reset = reset_grid(int(ts[0]), int(ts[-1]), wall, tz)
        # 行归属：reset_k ≤ ts < reset_{k+1} 属第 k 日；恰在 reset 的行属新一天
        day_idx = np.searchsorted(reset, ts, side="right") - 1
        # 锚：最后一条 ts ≤ reset 的行的 balance；路径起点之前 → 初始资金
        anchor_row = np.searchsorted(ts, reset, side="right") - 1
        anchors = np.where(anchor_row >= 0,
                           bal[np.maximum(anchor_row, 0)], np.int64(initial))

        daily_amt = pct_amount_micro(initial, ph.max_daily_loss.limit_pct,
                                     rounding="floor")
        total_amt = pct_amount_micro(initial, ph.max_total_loss.limit_pct,
                                     rounding="floor")
        target = initial + pct_amount_micro(initial, ph.profit_target_pct,
                                            rounding="ceil")
        daily_thr = anchors[day_idx] - daily_amt
        total_thr = initial - total_amt

        breach_daily = eq < daily_thr
        breach_total = eq < total_thr
        breach_any = breach_daily | breach_total
        b_i = int(np.argmax(breach_any)) if breach_any.any() else None

        cum_days = _cum_trading_days(bal, day_idx, initial)
        pass_mask = ((bal >= target) & (eq == bal)
                     & (cum_days >= ph.min_trading_days))
        p_i = int(np.argmax(pass_mask)) if pass_mask.any() else None

        if b_i is not None and (p_i is None or b_i <= p_i):
            if breach_daily[b_i] and breach_total[b_i]:
                rule = (RULE_MAX_DAILY_LOSS if daily_thr[b_i] >= total_thr
                        else RULE_MAX_TOTAL_LOSS)
            elif breach_daily[b_i]:
                rule = RULE_MAX_DAILY_LOSS
            else:
                rule = RULE_MAX_TOTAL_LOSS
            return Breached(phase=ph.name, rule=rule, ts_utc_ms=int(ts[b_i]))
        if p_i is not None:
            return Passed(phase=ph.name, ts_utc_ms=int(ts[p_i]),
                          trading_days=int(cum_days[p_i]))

        reasons = []
        if int(bal[-1]) < target:
            reasons.append("profit_target_not_reached")
        if int(cum_days[-1]) < ph.min_trading_days:
            reasons.append("min_trading_days_not_met")
        if not reasons:
            reasons.append("open_position_at_end")   # 达标但收尾仍有持仓
        return Incomplete(phase=ph.name, reasons=tuple(reasons))
