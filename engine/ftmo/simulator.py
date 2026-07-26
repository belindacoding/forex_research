"""ChallengeSimulator——账户路径上的 FTMO 规则判定（PROJECT_SPEC.md §7.8）。

输入是账户路径，**不是 closed trades**：仅凭已平仓交易无法判定持仓过程
中的浮亏是否触及日内限制，也无法正确处理跨午夜持仓、swap 与佣金——
这是本模块存在的理由（M4 核心验收用例）。

路径列（M4 二审 2026-07-26 裁定：balance/equity 之外前拉最小事件信息）：

- ts_utc_ms / balance_micro_usd / equity_micro_usd —— 三列核心路径
- open_position_count —— 该行时点未平仓位数。**判定 Passed 的必要条件**：
  官方 Profit Target 要求所有仓位关闭，equity == balance 证明不了
  （单仓盈亏恰为零、hedging 对冲仓都满足等式）。缺列即拒绝。
- open_fill_count —— 归属该行的 **accepted open fill** 个数（自上一行以来）。
  交易日 = 该 CE(S)T 日至少开过一个仓位（FTMO 官方定义）；被拒开仓、
  平仓、swap/佣金计提都不产生 open fill，跨日持仓次日仅平仓不计交易日，
  balance 变化不是交易日证据。min_trading_days > 0 而缺此列即拒绝
  （fail-closed；min_trading_days == 0 时可缺省）。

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
2. 无违规时，首个满足「balance ≥ 初始 + 目标金额 且 open_position_count
   == 0 且 已计交易日 ≥ min_trading_days」的行 → Passed(ts)。
   违规与达标同行时判违规（悲观）。
3. 路径走完两者皆无 → Incomplete(reasons)。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta, tzinfo

import numpy as np
import polars as pl

from engine.clock.timebase import dt_to_utc_ms, parse_wall_tz, utc_ms_to_dt, wall_to_utc
from engine.ftmo.ruleset import PhaseRules, Ruleset, pct_amount_micro

FTMO_SIM_VERSION = "ftmo-sim-1.3.0"   # 1.3.0: 判定必须携带来自 run/meta 的
                                       # 可信 challenge_start_ts + initial（与
                                       # 首行核对）——首行 fills=0/pos=0 只能
                                       # 证明"像开局"，任何平仓后的 flat 行都
                                       # 满足，行值自身无法证明"这是第一行"
                                       # （M4 四审 2026-07-26）
                                       # 1.2.0: 路径必须以 challenge 开局基准行
                                       # 开始，废除 initial_balance 覆盖参数——
                                       # 截断路径缺少真实日内锚/既往交易日/
                                       # 既往违规状态，凭 initial 无法补全，
                                       # 续跑需完整 carry-in state（未实现，
                                       # fail-closed；M4 三审 2026-07-26）
                                       # 1.1.0: 交易日 = accepted open fill、
                                       # 无持仓 = open_position_count == 0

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


_CORE_COLS = {"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
              "equity_micro_usd": pl.Int64}
COL_FILLS = "open_fill_count"
COL_POSITIONS = "open_position_count"


@dataclass(frozen=True)
class AccountPath:
    """校验完成的路径数组视图。fills 仅在缺列且调用方允许时为 None。"""
    ts: np.ndarray
    bal: np.ndarray
    eq: np.ndarray
    fills: np.ndarray | None
    pos: np.ndarray


def _int_col(df: pl.DataFrame, col: str, *, non_negative: bool = False) -> np.ndarray:
    if col not in df.columns:
        raise AccountPathError(f"缺列 {col}")
    if df.schema[col] != pl.Int64:
        raise AccountPathError(
            f"{col} dtype 必须为 Int64（整数域），实为 {df.schema[col]}")
    if df[col].null_count():
        raise AccountPathError(f"{col} 含 null")
    arr = df[col].to_numpy()
    if non_negative and arr.size and int(arr.min()) < 0:
        raise AccountPathError(f"{col} 含负值")
    return arr


def validate_account_path(df: pl.DataFrame, *, require_fills: bool) -> AccountPath:
    """schema/dtype/null/时序/事件列一致性全部 fail-closed。

    open_position_count 恒必需（Passed 语义依赖）；open_fill_count 在
    require_fills=False 且缺列时允许为 None。pos == 0 的行必须
    equity == balance——数据自相矛盾即拒绝，不猜。
    """
    if not isinstance(df, pl.DataFrame):
        raise AccountPathError(f"account_path 必须是 polars DataFrame: {type(df)}")
    if df.height == 0:
        raise AccountPathError("account_path 为空")
    ts = _int_col(df, "ts_utc_ms")
    bal = _int_col(df, "balance_micro_usd")
    eq = _int_col(df, "equity_micro_usd")
    if ts.size > 1 and not np.all(np.diff(ts) > 0):
        raise AccountPathError("ts_utc_ms 必须严格递增（无乱序、无重复）")

    if COL_POSITIONS not in df.columns:
        raise AccountPathError(
            f"缺列 {COL_POSITIONS}——三列路径无法证明所有仓位已平"
            "（盈亏恰为零的单仓 / hedging 仓位都满足 equity == balance），"
            "判定 Passed 必须携带仓位数（M4 二审 2026-07-26）")
    pos = _int_col(df, COL_POSITIONS, non_negative=True)
    flat = pos == 0
    if not np.array_equal(eq[flat], bal[flat]):
        raise AccountPathError(
            f"{COL_POSITIONS} == 0 的行 equity != balance——路径自相矛盾")

    fills = None
    if COL_FILLS in df.columns:
        fills = _int_col(df, COL_FILLS, non_negative=True)
    elif require_fills:
        raise AccountPathError(
            f"缺列 {COL_FILLS}——min_trading_days > 0 时交易日必须由 accepted "
            "open fill 判定；balance 变化不是交易日证据（跨日持仓次日仅平仓"
            "也会变 balance，M4 二审 2026-07-26 否决该代理口径）")
    return AccountPath(ts=ts, bal=bal, eq=eq, fills=fills, pos=pos)


def require_challenge_start(p: AccountPath) -> None:
    """路径必须以 challenge 开局基准行开始（首行 fills=0、pos=0）。

    截断路径缺少真实的当日 reset 锚、既往交易日数与既往违规状态——
    仅凭 initial balance 无法补全，会把完整路径中的 Breached 判成
    Passed（M4 三审 2026-07-26）。续跑支持需要完整 carry-in state，
    未实现即拒绝。
    """
    if int(p.pos[0]) != 0 or (p.fills is not None and int(p.fills[0]) != 0):
        raise AccountPathError(
            "路径必须以 challenge 开局基准行开始（首行 fills=0、pos=0）——"
            "疑似截断路径：缺少真实日内锚/既往交易日/既往违规状态，"
            "不支持续跑（M4 三审 2026-07-26）")


def reset_grid(ts_first_ms: int, ts_last_ms: int, wall, tz: tzinfo,
               ) -> tuple[list[date], np.ndarray]:
    """覆盖 [ts_first, ts_last] 的市场时区日历日及各日 reset 瞬间（UTC ms）。

    reset 瞬间经 engine.clock.wall_to_utc 换算，DST 两侧及跳变日由
    zoneinfo 处理。
    """
    d0 = utc_ms_to_dt(int(ts_first_ms)).astimezone(tz).date()
    d1 = utc_ms_to_dt(int(ts_last_ms)).astimezone(tz).date()
    days = [d0 + timedelta(days=i) for i in range((d1 - d0).days + 1)]
    reset = np.array([dt_to_utc_ms(wall_to_utc(d, wall, tz)) for d in days],
                     dtype=np.int64)
    return days, reset


def _cum_trading_days(fills: np.ndarray | None, day_idx: np.ndarray) -> np.ndarray:
    """每行时点的累计交易日数（发生过 accepted open fill 的不同日历日个数）。"""
    if fills is None:
        return np.zeros(day_idx.size, dtype=np.int64)
    marks = np.zeros(day_idx.size, dtype=np.int64)
    ch = np.flatnonzero(fills > 0)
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
            challenge_start_ts_utc_ms: int,
            initial_balance_micro_usd: int) -> Passed | Breached | Incomplete:
        """对单一阶段判定一条账户路径。

        challenge_start_ts_utc_ms / initial_balance_micro_usd 是**来自
        run/meta 的可信声明**（metrics.json 的同名键；MC 是自己所建路径
        的声明方），不是从路径推断的：首行 fills=0/pos=0 只能证明"像
        开局"——任何平仓后的 flat 行都满足，行值自身无法证明"这是第
        一行"（M4 四审复现：违规后回正、从 flat 行截断的路径曾判
        Passed）。首行与声明不符即拒绝；截断路径因此必然在时刻或初始
        资金上暴露。续跑需要完整 carry-in state，未实现，fail-closed。
        """
        ph = self._resolve_phase(phase)
        for name, v in (("challenge_start_ts_utc_ms", challenge_start_ts_utc_ms),
                        ("initial_balance_micro_usd", initial_balance_micro_usd)):
            if isinstance(v, bool) or not isinstance(v, int):
                raise AccountPathError(
                    f"{name} 必须为 int（来自 run/meta 的可信声明）: {v!r}")
        initial = initial_balance_micro_usd
        if initial <= 0:
            raise AccountPathError(f"初始资金必须为正: {initial}")
        p = validate_account_path(account_path,
                                  require_fills=ph.min_trading_days > 0)
        require_challenge_start(p)
        ts, bal, eq = p.ts, p.bal, p.eq
        if int(ts[0]) != challenge_start_ts_utc_ms:
            raise AccountPathError(
                f"首行时刻 {int(ts[0])} != 声明的 challenge_start_ts "
                f"{challenge_start_ts_utc_ms}——疑似截断路径（平仓后的 flat "
                "行冒充开局），拒绝判定")
        if int(bal[0]) != initial or int(eq[0]) != initial:
            raise AccountPathError(
                f"首行 balance/equity ({int(bal[0])}/{int(eq[0])}) != 声明的"
                f"初始资金 {initial}——疑似截断或篡改路径，拒绝判定")

        wall, tz = parse_wall_tz(ph.max_daily_loss.reset)
        _days, reset = reset_grid(int(ts[0]), int(ts[-1]), wall, tz)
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

        cum_days = _cum_trading_days(p.fills, day_idx)
        pass_mask = ((bal >= target) & (p.pos == 0)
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
        if int(p.pos[-1]) != 0:
            reasons.append("open_position_at_end")
        assert reasons, "无未满足条件却未 Passed——不可能"
        return Incomplete(phase=ph.name, reasons=tuple(reasons))
