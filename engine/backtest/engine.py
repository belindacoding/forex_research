"""事件驱动回测引擎主循环（单品种，PROJECT_SPEC.md §7.2/§7.3）。

每个 tick 的处理顺序（确定性契约）：

1. BarBuilder.update(tick)——若该 tick 越过分钟边界，前一根 bar 收盘
2. 若有 bar 收盘：装配 BarContext（历史、持仓/账户快照、SessionFlags、
   事件分钟数——快照取自已收盘 bar 的最后报价，物理上先于本 tick），
   调用 strategy.on_bar，产生的 Intent 以 decided_at = 收盘边界-1ms 登记
3. TickExecutor.on_tick(tick)——先查已有持仓 SL/TP，再激活到期 Intent。
   触发收盘的这个 tick 正是"bar t 收盘后的第一个 tick"（§7.3.1）：
   decided_at < tick.ts 成立，Intent 恰好从它开始可成交

bar 只从 tick 生成：闭市/无 tick 的分钟不合成空 bar。equity 路径按
bar 收盘逐分钟输出（M1 时间框下满足 §7.5 account_events 的分钟级要求）。
v1 已知近似：equity 未计提未平仓的隔夜 swap（平仓时一次结算）——M4
FTMO 模拟器接入时收紧。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Iterable

from engine.backtest.fills import AccountConfig, ExecResult, Tick, TickExecutor
from engine.backtest.quant import to_micro
from engine.backtest.strategy import (
    AccountSnapshot,
    Bar,
    BarContext,
    HistoryView,
    PositionSnapshot,
    Strategy,
)
from engine.clock.loader import SymbolClock

ENGINE_VERSION = "eng-1.5.1"   # 1.5.1: point-in-time 宏观状态按最新
                                # event_time 选取，旧事件晚到修订不得覆盖
                                # 1.5.0: M5——swap 计提行（纯计提也落行，
                                # 粒度承诺收紧）、account_events 逐 tick
                                # 粒度选项（config 声明）、宏观特征 as-of
                                # 注入 ctx.features（available_at ≤ bar_ts，
                                # §7.4；策略无 raw 数据入口）
                                # 1.4.0: account_events 增分钟内 equity 新低行
                                # （行间下包络）——bar 行 + 事件行会漏掉分钟内
                                # 探底回升，喂 FTMO 模拟器得 Incomplete 而真实
                                # 应 Breached；段内任意下阈值的首次越线时刻都
                                # 落在严格新低行上，判定无损（M4 四审
                                # 2026-07-26）
                                # 1.3.0: 五列事件路径（基准/成交/终态行）


class EngineError(Exception):
    pass


class BarBuilder:
    def __init__(self, timeframe_ms: int) -> None:
        self.tf = timeframe_ms
        self._open_ms: int | None = None
        self._o = self._h = self._l = self._c = 0.0
        self._ask = 0.0
        self._n = 0

    def _finalize(self) -> Bar:
        assert self._open_ms is not None
        return Bar(ts_open_ms=self._open_ms, ts_close_ms=self._open_ms + self.tf,
                   open=self._o, high=self._h, low=self._l, close=self._c,
                   ask_close=self._ask, n_ticks=self._n)

    def update(self, tick: Tick) -> Bar | None:
        """喂入一个 tick；若它越过边界则返回刚收盘的 bar。"""
        boundary = tick.ts_utc_ms // self.tf * self.tf
        closed: Bar | None = None
        if self._open_ms is None:
            self._open_ms = boundary
            self._o = self._h = self._l = tick.bid
            self._n = 0
        elif boundary > self._open_ms:
            closed = self._finalize()
            self._open_ms = boundary
            self._o = self._h = self._l = tick.bid
            self._n = 0
        self._h = max(self._h, tick.bid)
        self._l = min(self._l, tick.bid)
        self._c = tick.bid
        self._ask = tick.ask
        self._n += 1
        return closed


@dataclass
class EngineResult:
    exec_result: ExecResult
    equity_rows: list[tuple[int, int, int]] = field(default_factory=list)
    # (ts_utc_ms, balance_micro_usd, equity_micro_usd) —— bar 收盘分钟网格
    account_rows: list[tuple[int, int, int, int, int]] = field(default_factory=list)
    # account_events 口径（M4 三审/四审裁定，FTMO 模拟器的输入）：
    # (ts, balance, equity, open_fill_count, open_position_count)
    # = 开局基准行(0,0) + bar 收盘行 + 成交时刻 post-event 行 +
    #   分钟内 equity 严格新低行（行间下包络） + 终态行；
    # open_fill_count 只统计该 ts 的 accepted open fill；同 ts 合并为
    # 单行（事件后状态覆盖，fill 数累加），跨午夜成交因此落在真实
    # 成交时刻，不会被汇总进下一条分钟行。新低行使任何下阈值规则的
    # 首次越线时刻无损可判：段内首次跌破 θ 的 tick 必然是段内严格新低
    n_bars: int = 0


class BacktestEngine:
    def __init__(self, *, symbol: str, executor: TickExecutor,
                 account: AccountConfig, clock: SymbolClock,
                 timeframe_ms: int = 60_000, hist_len: int = 500,
                 vol_window: int = 20, feature_series: dict | None = None,
                 account_events_granularity: str = "events") -> None:
        self.symbol = symbol
        self.executor = executor
        self.account = account
        self.clock = clock
        self.tf = timeframe_ms
        self.hist_len = hist_len
        self.vol_window = vol_window   # σ 估计窗口（bar 数）；进 config hash
        # 宏观特征 as-of 序列：name → (available_at 升序 int64 数组, 值数组)。
        # 由 runner 从 raw 统一重建（§7.4）；引擎只做 available_at ≤ bar_ts
        # 的查表——策略侧拿不到未来修订值
        self.feature_series = feature_series or {}
        if account_events_granularity not in ("events", "tick"):
            raise EngineError(
                f"account_events_granularity 必须是 events|tick: "
                f"{account_events_granularity!r}")
        self.acct_tick_granularity = account_events_granularity == "tick"

    def _features_at(self, ts_ms: int) -> dict[str, float]:
        import numpy as np
        out = {}
        for name, (avail, vals) in self.feature_series.items():
            i = int(np.searchsorted(avail, ts_ms, side="right")) - 1
            if i >= 0:
                out[name] = float(vals[i])
        return out

    def _sigma_ticks(self, hist: HistoryView) -> float:
        """滑点模型的波动率输入：最近 vol_window 根已收盘 bar 的
        平均振幅（tick 数）。只用已收盘 bar——无前视。"""
        n = min(len(hist), self.vol_window)
        if n == 0:
            return 0.0
        ts = self.executor.spec.tick_size
        return sum((hist[i].high - hist[i].low) / ts for i in range(n)) / n

    # ---------- 快照 ----------

    def _snapshots(self, bar: Bar) -> tuple[tuple[PositionSnapshot, ...], AccountSnapshot]:
        q = self.executor.q
        tv = self.executor.spec.tick_value
        snaps = []
        floating = 0.0
        used_margin = 0.0
        accrued = 0.0
        for pos in self.executor.positions.values():
            quote = bar.close if pos.direction > 0 else bar.ask_close
            quote_ticks = q.price_to_ticks(quote)
            lots = q.steps_to_lots(pos.steps)
            unreal = pos.direction * (quote_ticks - pos.open_ticks) * tv * lots
            floating += unreal
            used_margin += pos.margin_usd
            accrued += pos.swap_accrued_usd
            snaps.append(PositionSnapshot(
                tag=pos.tag, direction=pos.direction, volume_steps=pos.steps,
                open_price_ticks=pos.open_ticks, sl_price_ticks=pos.sl_ticks,
                tp_price_ticks=pos.tp_ticks,
                unrealized_micro_usd=to_micro(unreal),
                swap_accrued_micro_usd=to_micro(pos.swap_accrued_usd)))
        balance = self.account.balance_usd + self.executor.realized_net_usd
        equity = balance + floating + accrued
        acct = AccountSnapshot(
            balance_micro_usd=to_micro(balance),
            equity_micro_usd=to_micro(equity),
            free_margin_micro_usd=to_micro(equity - used_margin))
        return tuple(snaps), acct

    def _account_state_at_tick(self, tick: Tick) -> tuple[int, int]:
        """tick 报价下的 (balance, equity) micro——事件行与终态行共用。"""
        floating = 0.0
        accrued = 0.0
        q, tv = self.executor.q, self.executor.spec.tick_value
        for pos in self.executor.positions.values():
            quote_ticks = q.price_to_ticks(
                tick.bid if pos.direction > 0 else tick.ask)
            floating += (pos.direction * (quote_ticks - pos.open_ticks)
                         * tv * q.steps_to_lots(pos.steps))
            accrued += pos.swap_accrued_usd
        balance = self.account.balance_usd + self.executor.realized_net_usd
        return to_micro(balance), to_micro(balance + floating + accrued)

    # ---------- 主循环 ----------

    def run(self, ticks: Iterable[Tick], strategy: Strategy) -> EngineResult:
        self.executor.reset()
        builder = BarBuilder(self.tf)
        hist = HistoryView(self.hist_len)
        # 深拷贝：嵌套 state 被策略原地修改后不得跨 run 泄漏
        # （replay/paranoid 的确定性前提，Codex 审查 2026-07-25）
        state = copy.deepcopy(dict(strategy.declared_state))
        res = EngineResult(exec_result=ExecResult())
        prev_ts: int | None = None

        min_eq_since_row = None   # 上一条 account 行以来的 equity 下包络水位

        def account_append(ts: int, bal: int, eq: int, fills: int, pos_n: int) -> None:
            """同 ts 确定性合并：事件后状态覆盖，open fill 数累加。"""
            nonlocal min_eq_since_row
            rows = res.account_rows
            if rows and rows[-1][0] == ts:
                rows[-1] = (ts, bal, eq, rows[-1][3] + fills, pos_n)
            else:
                rows.append((ts, bal, eq, fills, pos_n))
            min_eq_since_row = eq

        # 事件检测基线（executor 已 reset）
        prev_opens = 0
        prev_realized = 0.0
        prev_pos_n = 0
        prev_accrued = 0.0   # swap 计提水位（M5：纯计提也落行）

        last_tick: Tick | None = None
        for tick in ticks:
            if prev_ts is not None and tick.ts_utc_ms < prev_ts:
                raise EngineError(
                    f"tick 时间戳倒退: {tick.ts_utc_ms} < {prev_ts}——"
                    "非单调输入会产生平仓早于开仓的交易，拒绝运行")
            if prev_ts is None:
                # 开局基准行：首事件前 fills=0、pos=0 的挑战开局态
                # （FTMO 模拟器要求路径以此行开始，M4 三审）
                init = to_micro(self.account.balance_usd)
                account_append(tick.ts_utc_ms, init, init, 0, 0)
            prev_ts = tick.ts_utc_ms
            last_tick = tick
            closed = builder.update(tick)
            if closed is not None:
                hist._append(closed)
                res.n_bars += 1
                self.executor.sigma_ticks = self._sigma_ticks(hist)
                positions, acct = self._snapshots(closed)
                ctx = BarContext(
                    symbol=self.symbol,
                    ts_utc_ms=closed.ts_close_ms,
                    hist=hist,
                    positions=positions,
                    account=acct,
                    session=self.clock.sessions.flags(closed.ts_close_ms),
                    events=self.clock.events.flags(closed.ts_close_ms),
                    features=self._features_at(closed.ts_close_ms),
                )
                intents, state = strategy.on_bar(ctx, state)
                # decided_at = 收盘边界-1ms：执行器按"严格大于"激活，
                # 使触发收盘的本 tick（ts ≥ 边界）成为第一个可成交 tick
                self.executor.schedule(list(intents), closed.ts_close_ms - 1)
                res.equity_rows.append((closed.ts_close_ms,
                                        acct.balance_micro_usd,
                                        acct.equity_micro_usd))
                account_append(closed.ts_close_ms, acct.balance_micro_usd,
                               acct.equity_micro_usd, 0,
                               len(self.executor.positions))
            self.executor.on_tick(tick)
            # 成交事件行：本 tick 发生 accepted open / 平仓（含部分平仓）
            # 或 swap 计提（M5：纯计提也是账户经济事件，落行使 FTMO
            # 模拟器看到计提时刻本身，而非等到下一条分钟行）时在
            # **真实事件时刻**落 post-event 行
            opens_now = self.executor.open_fills_total
            realized_now = self.executor.realized_net_usd
            pos_n = len(self.executor.positions)
            accrued_now = sum(p.swap_accrued_usd
                              for p in self.executor.positions.values())
            if (opens_now != prev_opens or realized_now != prev_realized
                    or pos_n != prev_pos_n or accrued_now != prev_accrued):
                bal_m, eq_m = self._account_state_at_tick(tick)
                account_append(tick.ts_utc_ms, bal_m, eq_m,
                               opens_now - prev_opens, pos_n)
                prev_opens, prev_realized, prev_pos_n, prev_accrued = (
                    opens_now, realized_now, pos_n, accrued_now)
            elif self.executor.positions:
                # 分钟内 equity 严格新低行：无成交的 tick 若探出上一行
                # 以来的新低必须落行——bar 行 + 事件行会漏掉分钟内探底
                # 回升，真实 Breached 被判 Incomplete（M4 四审复现）。
                # 段内首次跌破任意阈值的 tick 必然是段内严格新低，故
                # 该压缩对下阈值判定无损；持平/回升的 tick 不落行。
                # M5 逐 tick 粒度：持仓期间每 tick 落行（行数/性能代价
                # 见 tools/bench_engine.py，config 显式选择才启用）
                bal_m, eq_m = self._account_state_at_tick(tick)
                if self.acct_tick_granularity or eq_m < min_eq_since_row:
                    account_append(tick.ts_utc_ms, bal_m, eq_m, 0, pos_n)

        # 终态行：最后一个 tick 上的成交（如恰在末 tick 的平仓）必须反映
        # 在最终账户状态里——bar 收盘快照先于 tick 执行，会漏掉它
        # （Codex 三审 2026-07-25）
        if prev_ts is not None:
            bal_m, eq_m = self._account_state_at_tick(last_tick)
            final_row = (prev_ts, bal_m, eq_m)
            # 同一 timestamp 不允许两个不同状态：末 tick 与 bar 边界重合时
            # 终态（tick 执行后）覆盖 bar 收盘快照（Codex 五审 2026-07-25）
            if res.equity_rows and res.equity_rows[-1][0] == prev_ts:
                res.equity_rows[-1] = final_row
            else:
                res.equity_rows.append(final_row)
            account_append(prev_ts, bal_m, eq_m, 0,
                           len(self.executor.positions))

        res.exec_result = self.executor.result()
        return res
