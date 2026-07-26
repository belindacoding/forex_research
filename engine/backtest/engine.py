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

ENGINE_VERSION = "eng-1.0.0"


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
    # (ts_utc_ms, balance_micro_usd, equity_micro_usd)
    n_bars: int = 0


class BacktestEngine:
    def __init__(self, *, symbol: str, executor: TickExecutor,
                 account: AccountConfig, clock: SymbolClock,
                 timeframe_ms: int = 60_000, hist_len: int = 500) -> None:
        self.symbol = symbol
        self.executor = executor
        self.account = account
        self.clock = clock
        self.tf = timeframe_ms
        self.hist_len = hist_len

    # ---------- 快照 ----------

    def _snapshots(self, bar: Bar) -> tuple[tuple[PositionSnapshot, ...], AccountSnapshot]:
        q = self.executor.q
        tv = self.executor.spec.tick_value
        snaps = []
        floating = 0.0
        used_margin = 0.0
        for pos in self.executor.positions.values():
            quote = bar.close if pos.direction > 0 else bar.ask_close
            quote_ticks = q.price_to_ticks(quote)
            lots = q.steps_to_lots(pos.steps)
            unreal = pos.direction * (quote_ticks - pos.open_ticks) * tv * lots
            floating += unreal
            used_margin += pos.margin_usd
            snaps.append(PositionSnapshot(
                tag=pos.tag, direction=pos.direction, volume_steps=pos.steps,
                open_price_ticks=pos.open_ticks, sl_price_ticks=pos.sl_ticks,
                tp_price_ticks=pos.tp_ticks,
                unrealized_micro_usd=to_micro(unreal)))
        balance = self.account.balance_usd + self.executor.realized_net_usd
        equity = balance + floating
        acct = AccountSnapshot(
            balance_micro_usd=to_micro(balance),
            equity_micro_usd=to_micro(equity),
            free_margin_micro_usd=to_micro(equity - used_margin))
        return tuple(snaps), acct

    # ---------- 主循环 ----------

    def run(self, ticks: Iterable[Tick], strategy: Strategy) -> EngineResult:
        self.executor.reset()
        builder = BarBuilder(self.tf)
        hist = HistoryView(self.hist_len)
        state = dict(strategy.declared_state)
        res = EngineResult(exec_result=ExecResult())

        for tick in ticks:
            closed = builder.update(tick)
            if closed is not None:
                hist._append(closed)
                res.n_bars += 1
                positions, acct = self._snapshots(closed)
                ctx = BarContext(
                    symbol=self.symbol,
                    ts_utc_ms=closed.ts_close_ms,
                    hist=hist,
                    positions=positions,
                    account=acct,
                    session=self.clock.sessions.flags(closed.ts_close_ms),
                    events=self.clock.events.flags(closed.ts_close_ms),
                )
                intents, state = strategy.on_bar(ctx, state)
                # decided_at = 收盘边界-1ms：执行器按"严格大于"激活，
                # 使触发收盘的本 tick（ts ≥ 边界）成为第一个可成交 tick
                self.executor.schedule(list(intents), closed.ts_close_ms - 1)
                res.equity_rows.append((closed.ts_close_ms,
                                        acct.balance_micro_usd,
                                        acct.equity_micro_usd))
            self.executor.on_tick(tick)

        res.exec_result = self.executor.result()
        return res
