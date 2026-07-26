"""Walk-forward 协议（PROJECT_SPEC.md §8.2）。

- anchored / rolling 在预注册中声明，折边界为 UTC ms 半开区间 [start, end)。
- 相邻折之间 **purge = 该策略最长持仓时长**（IS 末尾剔除 purge 窗内开仓
  的样本，消除跨界持仓泄漏）；**embargo ≥ 1 个交易日**（IS 末与 OOS 起
  之间必须隔开 ≥ 1 个完整交易日，交易日由 MarketHours 判定，不是日历日）。
- walk-forward efficiency = OOS 期望 / IS 期望；IS 期望 ≤ 0 时 WFE 无
  定义（fail-closed 返回 None + 标注，不得除负数假装有效率）。

本模块只做折边界与效率计算；样本按折归属由调用方（S4 runner/分析）执行，
`assign` 提供带 purge/embargo 剔除的归属判定。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Sequence

from engine.clock.market_hours import MarketHours

STATS_WF_VERSION = "wf-1.0.0"

_DAY_MS = 86_400_000


class WalkForwardError(Exception):
    pass


@dataclass(frozen=True)
class Fold:
    idx: int
    is_start_ms: int      # in-sample [is_start, is_end)
    is_end_ms: int
    oos_start_ms: int     # out-of-sample [oos_start, oos_end)
    oos_end_ms: int
    purge_ms: int         # IS 内开仓时刻 ≥ is_end − purge 的样本剔除


def _embargo_end(market_hours: MarketHours, is_end_ms: int,
                 embargo_trading_days: int) -> int:
    """IS 末之后跳过 ≥ embargo_trading_days 个完整交易日的最早时刻。
    交易日 = 含开市时段的日历日（市场时区）。"""
    from datetime import timedelta

    from engine.clock.timebase import utc_ms_to_dt, wall_to_utc, dt_to_utc_ms
    from datetime import time as _time

    tz = market_hours.tz
    d = utc_ms_to_dt(is_end_ms).astimezone(tz).date()
    skipped = 0
    guard = 0
    while skipped < embargo_trading_days:
        d = d + timedelta(days=1)
        guard += 1
        if guard > 60:
            raise WalkForwardError("60 天内找不到足够交易日——市场日历异常")
        day_lo = dt_to_utc_ms(wall_to_utc(d, _time(0, 0), tz))
        day_hi = dt_to_utc_ms(wall_to_utc(d + timedelta(days=1), _time(0, 0), tz))
        if market_hours.open_ms_between(day_lo, day_hi) > 0:
            skipped += 1
    return dt_to_utc_ms(wall_to_utc(d + timedelta(days=1), _time(0, 0), tz))


def make_folds(*, start_ms: int, end_ms: int, n_folds: int,
               scheme: Literal["anchored", "rolling"],
               max_holding_ms: int, embargo_trading_days: int,
               market_hours: MarketHours,
               min_is_ms: int | None = None) -> list[Fold]:
    """把 [start_ms, end_ms) 均分为 n_folds 个 OOS 段，IS 按 scheme 取
    其前的窗口。purge = max_holding_ms（§8.2：最长持仓时长，> 0）；
    embargo ≥ 1 交易日。任一折 IS 有效长度 ≤ 0 → 拒绝。"""
    if end_ms <= start_ms:
        raise WalkForwardError("end_ms 必须大于 start_ms")
    if n_folds < 2:
        raise WalkForwardError(f"n_folds 必须 ≥ 2: {n_folds}")
    if max_holding_ms <= 0:
        raise WalkForwardError(
            f"purge = 最长持仓时长必须 > 0: {max_holding_ms}"
            "（§8.2；无持仓时长的策略不存在）")
    if embargo_trading_days < 1:
        raise WalkForwardError(
            f"embargo 必须 ≥ 1 个交易日: {embargo_trading_days}（§8.2）")

    span = end_ms - start_ms
    seg = span // (n_folds + 1)           # 第一段永远是纯 IS
    if seg <= 0:
        raise WalkForwardError("时间窗过短，无法切折")
    folds: list[Fold] = []
    for k in range(n_folds):
        oos_start = start_ms + (k + 1) * seg
        oos_end = start_ms + (k + 2) * seg if k < n_folds - 1 else end_ms
        is_end = oos_start
        # embargo：IS 实际截止再往前推，使 IS 末与 OOS 起隔 ≥ N 个交易日。
        # 实现为：从候选 is_end 逐步回退，直到 embargo 后不越过 oos_start
        lo, hi = start_ms, is_end
        while hi - lo > 60_000:
            mid = (lo + hi) // 2
            if _embargo_end(market_hours, mid, embargo_trading_days) <= oos_start:
                lo = mid
            else:
                hi = mid
        is_end_eff = lo
        # anchored：IS 从全窗起点铺开；rolling：IS 固定为一段长度 seg
        is_start = start_ms if scheme == "anchored" else max(
            start_ms, is_end_eff - seg)
        usable = is_end_eff - max_holding_ms - is_start
        if usable <= 0 or (min_is_ms is not None and usable < min_is_ms):
            raise WalkForwardError(
                f"折 {k}: IS 有效长度 {usable} ms 不足"
                "（purge/embargo 吃掉了整个 IS——加长数据或减少折数）")
        folds.append(Fold(idx=k, is_start_ms=is_start, is_end_ms=is_end_eff,
                          oos_start_ms=oos_start, oos_end_ms=oos_end,
                          purge_ms=max_holding_ms))
    return folds


def assign(fold: Fold, open_ts_ms: int) -> Literal["is", "oos", "excluded"]:
    """样本（按开仓时刻）归属：purge 窗与 embargo 间隙一律 excluded。"""
    if fold.is_start_ms <= open_ts_ms < fold.is_end_ms - fold.purge_ms:
        return "is"
    if fold.oos_start_ms <= open_ts_ms < fold.oos_end_ms:
        return "oos"
    return "excluded"


def walk_forward_efficiency(is_values: Sequence[float],
                            oos_values: Sequence[float]) -> dict:
    """WFE = mean(OOS) / mean(IS)。IS 期望 ≤ 0 → wfe=None（无定义）。"""
    if not is_values or not oos_values:
        raise WalkForwardError("IS/OOS 样本不得为空")
    vals = [float(x) for x in list(is_values) + list(oos_values)]
    if any(not math.isfinite(v) for v in vals):
        raise WalkForwardError("IS/OOS 样本含非有限数")
    mean_is = sum(is_values) / len(is_values)
    mean_oos = sum(oos_values) / len(oos_values)
    out = {"version": STATS_WF_VERSION, "mean_is": mean_is,
           "mean_oos": mean_oos, "n_is": len(is_values),
           "n_oos": len(oos_values)}
    out["wfe"] = mean_oos / mean_is if mean_is > 0 else None
    if mean_is <= 0:
        out["note"] = "IS 期望 ≤ 0，WFE 无定义（策略在 IS 内已无期望）"
    return out
