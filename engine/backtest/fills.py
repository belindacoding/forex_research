"""tick 级成交语义执行器（PROJECT_SPEC.md §7.3，fill_model_version 进 config hash）。

实现的语义（编号对应 §7.3）：

1. 决策时点：Intent 在 decided_at_ms（bar t 收盘时刻）之后的**第一个 tick**
   起生效——严格大于，恰在收盘时刻的 tick 属于 bar t 自身，不可成交。
2. 报价侧：买入按 Ask、卖出按 Bid；市价成交价 = 生效 tick 的对侧报价
   + 滑点（滑点始终朝不利方向）。
3. SL/TP 触发按真实 tick 顺序判定（bar 级悲观规则属 S3 向量化层，另行实现）。
4. 跳空：SL 被 gap 穿越时按 gap 后第一个可用报价成交（再加 stop 滑点），
   不是 SL 价；TP（limit）只以 limit 价成交——触发报价更优时也按 limit 价记，
   取"合同允许的最差价"，保持悲观。
5. 取整：价格规格化到 tick_size；手数向下取整到 lot_step；低于 min_lot 拒单。
6. 拒单：invalid_stops / stops_level / freeze_level / below_min_lot /
   above_max_lot / duplicate_tag / unknown_tag。被拒 Intent 进决策序列。
7. hedging：每个 tag 一个独立持仓，不 netting；不模拟部分成交。
8. swap：经 CostModel 按 registry 配置计提，三倍日不硬编码。
9. 产物走整数量化域（quant.py）。

同一 tick 内的处理顺序（确定性，属 fill model 语义的一部分）：
先按持仓登记顺序检查已有持仓的 SL/TP，再按登记顺序激活新 Intent。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from engine.backtest.intents import Close, Decision, Intent, Modify, Open, TradeRecord
from engine.backtest.quant import Quantizer, to_micro
from engine.cost.model import CostModel
from engine.registry import SymbolSpec

FILL_MODEL_VERSION = "fm-1.0.0"


@dataclass(frozen=True)
class Tick:
    ts_utc_ms: int
    bid: float
    ask: float


@dataclass(frozen=True)
class RiskConfig:
    """1R 对应的 USD 风险额（由 S6 的 FTMO 风险配置反向决定）。"""
    usd_per_r: float


@dataclass(frozen=True)
class ScheduledIntent:
    decided_at_ms: int          # bar t 收盘时刻；严格大于此时刻的 tick 起生效
    intent: Intent


@dataclass
class Position:
    tag: str
    direction: int
    steps: int
    open_ts_ms: int
    open_ticks: int
    sl_ticks: int | None
    tp_ticks: int | None


@dataclass
class ExecResult:
    decisions: list[Decision] = field(default_factory=list)
    trades: list[TradeRecord] = field(default_factory=list)
    open_positions: list[Position] = field(default_factory=list)


class TickExecutor:
    def __init__(self, spec: SymbolSpec, cost: CostModel, risk: RiskConfig,
                 sigma_ticks: float = 0.0) -> None:
        self.spec = spec
        self.cost = cost
        self.risk = risk
        self.sigma_ticks = sigma_ticks   # 滑点模型的波动率输入（引擎循环接管后逐 bar 更新）
        self.q = Quantizer(spec.tick_size, spec.lot_step)

    # ---------- 主循环 ----------

    def run(self, ticks: Iterable[Tick], scheduled: list[ScheduledIntent]) -> ExecResult:
        pending = sorted(enumerate(scheduled), key=lambda x: (x[1].decided_at_ms, x[0]))
        queue = [s for _, s in pending]
        res = ExecResult()
        positions: dict[str, Position] = {}
        seq = 0

        for tick in ticks:
            # 1) 已有持仓的 SL/TP（登记顺序）
            for tag in list(positions):
                pos = positions[tag]
                exit_ = self._check_sl_tp(pos, tick)
                if exit_ is not None:
                    self._close_position(res, positions, pos, pos.steps, tick, exit_)

            # 2) 激活到期 Intent（决策时刻严格早于当前 tick）
            while queue and queue[0].decided_at_ms < tick.ts_utc_ms:
                item = queue.pop(0)
                seq = self._apply_intent(res, positions, item.intent, tick, seq)

        res.open_positions = list(positions.values())
        return res

    # ---------- SL/TP ----------

    def _check_sl_tp(self, pos: Position, tick: Tick) -> tuple[str, int] | None:
        """返回 (原因, close_price_ticks) 或 None。同一 tick 内 SL 先于 TP 检查
        （对同一持仓两者不可能同时满足：sl < entry < tp）。"""
        q = self.q
        if pos.direction > 0:
            bid_ticks = q.price_to_ticks(tick.bid)
            if pos.sl_ticks is not None and bid_ticks <= pos.sl_ticks:
                slip = self.cost.slippage_ticks("stop", self.sigma_ticks)
                return "sl", bid_ticks - slip          # gap 穿越：按 gap 后报价，非 SL 价
            if pos.tp_ticks is not None and bid_ticks >= pos.tp_ticks:
                return "tp", pos.tp_ticks              # limit：只按 limit 价（悲观）
        else:
            ask_ticks = q.price_to_ticks(tick.ask)
            if pos.sl_ticks is not None and ask_ticks >= pos.sl_ticks:
                slip = self.cost.slippage_ticks("stop", self.sigma_ticks)
                return "sl", ask_ticks + slip
            if pos.tp_ticks is not None and ask_ticks <= pos.tp_ticks:
                return "tp", pos.tp_ticks
        return None

    # ---------- Intent 处理 ----------

    def _apply_intent(self, res: ExecResult, positions: dict[str, Position],
                      intent: Intent, tick: Tick, seq: int) -> int:
        if isinstance(intent, Open):
            self._apply_open(res, positions, intent, tick, seq)
        elif isinstance(intent, Close):
            self._apply_close(res, positions, intent, tick, seq)
        else:
            self._apply_modify(res, positions, intent, tick, seq)
        return seq + 1

    def _reject(self, res: ExecResult, tick: Tick, seq: int, tag: str,
                reason: str, direction: int = 0, size_r: float = 0.0,
                sl_ticks: int | None = None, tp_ticks: int | None = None) -> None:
        res.decisions.append(Decision(
            ts_utc_ms=tick.ts_utc_ms, seq=seq, action="reject", tag=tag,
            direction=direction, size_r_micro=to_micro(size_r),
            sl_price_ticks=sl_ticks, tp_price_ticks=tp_ticks,
            reject_reason=reason))

    def _apply_open(self, res: ExecResult, positions: dict[str, Position],
                    it: Open, tick: Tick, seq: int) -> None:
        q, spec = self.q, self.spec
        sl_ticks = q.price_to_ticks(it.sl_price)
        tp_ticks = q.price_to_ticks(it.tp_price) if it.tp_price is not None else None

        if it.tag in positions:
            self._reject(res, tick, seq, it.tag, "duplicate_tag",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return

        # 报价侧（§7.3.2）：买按 Ask、卖按 Bid——滑点前的原始对侧报价用于
        # 校验与手数换算（确定性）
        entry_quote_ticks = q.price_to_ticks(tick.ask if it.direction > 0 else tick.bid)

        # SL/TP 方向校验
        wrong_side = (
            sl_ticks >= entry_quote_ticks if it.direction > 0 else sl_ticks <= entry_quote_ticks
        ) or (tp_ticks is not None and (
            tp_ticks <= entry_quote_ticks if it.direction > 0 else tp_ticks >= entry_quote_ticks))
        if wrong_side:
            self._reject(res, tick, seq, it.tag, "invalid_stops",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return

        # stops_level（§7.3.6；point = tick_size）
        level = spec.stops_level_points or 0
        dist_sl = abs(entry_quote_ticks - sl_ticks)
        dist_tp = abs(tp_ticks - entry_quote_ticks) if tp_ticks is not None else None
        if level and (dist_sl < level or (dist_tp is not None and dist_tp < level)):
            self._reject(res, tick, seq, it.tag, "stops_level",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return

        # R → 手数（§7.2：仓位换算全在引擎侧）
        risk_usd = self.risk.usd_per_r * it.size_r
        lots_raw = risk_usd / (dist_sl * spec.tick_value)
        steps = q.lots_to_steps_floor(lots_raw)
        lots = q.steps_to_lots(steps)
        if lots < spec.min_lot - 1e-9:
            self._reject(res, tick, seq, it.tag, "below_min_lot",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return
        if spec.max_lot is not None and lots > spec.max_lot + 1e-9:
            self._reject(res, tick, seq, it.tag, "above_max_lot",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return

        slip = self.cost.slippage_ticks("market", self.sigma_ticks)
        fill_ticks = entry_quote_ticks + slip * it.direction   # 滑点朝不利方向

        positions[it.tag] = Position(
            tag=it.tag, direction=it.direction, steps=steps,
            open_ts_ms=tick.ts_utc_ms, open_ticks=fill_ticks,
            sl_ticks=sl_ticks, tp_ticks=tp_ticks)
        res.decisions.append(Decision(
            ts_utc_ms=tick.ts_utc_ms, seq=seq, action="open", tag=it.tag,
            direction=it.direction, size_r_micro=to_micro(it.size_r),
            sl_price_ticks=sl_ticks, tp_price_ticks=tp_ticks))

    def _apply_close(self, res: ExecResult, positions: dict[str, Position],
                     it: Close, tick: Tick, seq: int) -> None:
        pos = positions.get(it.tag)
        if pos is None:
            self._reject(res, tick, seq, it.tag, "unknown_tag")
            return
        close_steps = self.q.lots_to_steps_floor(
            self.q.steps_to_lots(pos.steps) * it.fraction)
        if self.q.steps_to_lots(close_steps) < self.spec.min_lot - 1e-9:
            self._reject(res, tick, seq, it.tag, "below_min_lot")
            return
        slip = self.cost.slippage_ticks("market", self.sigma_ticks)
        quote_ticks = self.q.price_to_ticks(tick.bid if pos.direction > 0 else tick.ask)
        fill_ticks = quote_ticks - slip * pos.direction
        self._close_position(res, positions, pos, close_steps, tick, ("close", fill_ticks))
        res.decisions.append(Decision(
            ts_utc_ms=tick.ts_utc_ms, seq=seq, action="close", tag=it.tag,
            direction=pos.direction, size_r_micro=0,
            sl_price_ticks=pos.sl_ticks, tp_price_ticks=pos.tp_ticks))

    def _apply_modify(self, res: ExecResult, positions: dict[str, Position],
                      it: Modify, tick: Tick, seq: int) -> None:
        pos = positions.get(it.tag)
        if pos is None:
            self._reject(res, tick, seq, it.tag, "unknown_tag")
            return
        q, spec = self.q, self.spec
        new_sl = q.price_to_ticks(it.sl_price) if it.sl_price is not None else pos.sl_ticks
        new_tp = q.price_to_ticks(it.tp_price) if it.tp_price is not None else pos.tp_ticks
        trigger_quote = q.price_to_ticks(tick.bid if pos.direction > 0 else tick.ask)

        wrong_side = (new_sl is not None and (
            new_sl >= trigger_quote if pos.direction > 0 else new_sl <= trigger_quote
        )) or (new_tp is not None and (
            new_tp <= trigger_quote if pos.direction > 0 else new_tp >= trigger_quote))
        if wrong_side:
            self._reject(res, tick, seq, it.tag, "invalid_stops",
                         pos.direction, 0.0, new_sl, new_tp)
            return

        level = spec.stops_level_points or 0
        freeze = spec.freeze_level_points or 0
        for lvl_ticks in (new_sl, new_tp):
            if lvl_ticks is None:
                continue
            dist = abs(trigger_quote - lvl_ticks)
            if level and dist < level:
                self._reject(res, tick, seq, it.tag, "stops_level",
                             pos.direction, 0.0, new_sl, new_tp)
                return
            if freeze and dist < freeze:
                self._reject(res, tick, seq, it.tag, "freeze_level",
                             pos.direction, 0.0, new_sl, new_tp)
                return

        pos.sl_ticks, pos.tp_ticks = new_sl, new_tp
        res.decisions.append(Decision(
            ts_utc_ms=tick.ts_utc_ms, seq=seq, action="modify", tag=it.tag,
            direction=pos.direction, size_r_micro=0,
            sl_price_ticks=new_sl, tp_price_ticks=new_tp))

    # ---------- 平仓记账 ----------

    def _close_position(self, res: ExecResult, positions: dict[str, Position],
                        pos: Position, close_steps: int, tick: Tick,
                        exit_: tuple[str, int]) -> None:
        _, close_ticks = exit_
        lots = self.q.steps_to_lots(close_steps)
        pnl = (pos.direction * (close_ticks - pos.open_ticks)
               * self.spec.tick_value * lots)
        commission = self.cost.commission_roundturn_usd(lots)
        swap = self.cost.swap_usd(pos.direction, lots, pos.open_ts_ms, tick.ts_utc_ms)
        res.trades.append(TradeRecord(
            open_ts_utc_ms=pos.open_ts_ms, close_ts_utc_ms=tick.ts_utc_ms,
            tag=pos.tag, direction=pos.direction, volume_steps=close_steps,
            open_price_ticks=pos.open_ticks, close_price_ticks=close_ticks,
            sl_price_ticks=pos.sl_ticks, tp_price_ticks=pos.tp_ticks,
            commission_micro_usd=to_micro(commission),
            swap_micro_usd=to_micro(swap),
            pnl_micro_usd=to_micro(pnl)))
        if close_steps >= pos.steps:
            del positions[pos.tag]
        else:
            pos.steps -= close_steps
