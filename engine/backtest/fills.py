"""tick 级成交语义执行器（PROJECT_SPEC.md §7.3，fill_model_version 进 config hash）。

实现的语义（编号对应 §7.3）：

1. 决策时点：Intent 在 decided_at_ms（bar t 收盘时刻）之后的**第一个 tick**
   起生效——严格大于，恰在收盘时刻的 tick 属于 bar t 自身，不可成交。
2. 报价侧：买入按 Ask、卖出按 Bid；市价成交价 = 生效 tick 的对侧报价
   + 滑点（滑点始终朝不利方向）。SL/TP 的方向校验与 stops_level/freeze_level
   距离校验一律相对**平仓侧报价**（多头 Bid、空头 Ask）——与 MT5 的
   校验口径一致；手数换算的风险距离用开仓侧报价（实际入场风险）。
3. SL/TP 触发按真实 tick 顺序判定（bar 级悲观规则属 S3 向量化层，另行实现）。
4. 跳空：SL 被 gap 穿越时按 gap 后第一个可用报价成交（再加 stop 滑点），
   不是 SL 价；TP（limit）只以 limit 价成交——触发报价更优时也按 limit 价记，
   取"合同允许的最差价"，保持悲观。
5. 取整：价格规格化到 tick_size；手数向下取整到 lot_step；低于 min_lot 拒单。
6. 拒单：invalid_stops / stops_level / freeze_level / below_min_lot /
   above_max_lot / insufficient_margin / duplicate_tag / unknown_tag。
   被拒 Intent 进决策序列。合约规格中 stops_level / freeze_level / max_lot
   为 null（未核实）时**构造即拒绝**——未知 broker 限制不做 fail-open
   （§11 禁令 11）。
7. hedging：每个 tag 一个独立持仓，不 netting；不模拟部分成交。
   保证金模型 v1：required = lots × contract_size × open_price / leverage，
   free = balance + 已实现净盈亏 − Σ持仓占用；不建模 hedged 折扣
   （FTMO hedged margin 更宽松，本模型偏保守，S8 校准时修正）。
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

FILL_MODEL_VERSION = "fm-1.4.0"   # 1.4.0: 定仓/保证金用含滑点 fill 价；
                                   # 执行器层 tick 单调守卫


@dataclass(frozen=True)
class Tick:
    ts_utc_ms: int
    bid: float
    ask: float

    def __post_init__(self) -> None:
        # fail closed：NaN/非正价格/负 spread 会制造虚假价格改善（如
        # Bid>Ask 时买入直接获利）。数据 QA 只报告不拦截，执行器是最后
        # 一道闸（人工裁定 2026-07-25 A′ 第 4 项）。
        if not (self.bid > 0.0 and self.ask > 0.0):     # NaN 比较为假 → 拦截
            raise ValueError(f"tick 价格必须为正: bid={self.bid!r} ask={self.ask!r}")
        if self.ask < self.bid:
            raise ValueError(f"负 spread: bid={self.bid} > ask={self.ask}")
        if self.bid == float("inf") or self.ask == float("inf"):
            raise ValueError("tick 价格不得为 inf")


@dataclass(frozen=True)
class RiskConfig:
    """1R 对应的 USD 风险额（由 S6 的 FTMO 风险配置反向决定）。"""
    usd_per_r: float

    def __post_init__(self) -> None:
        import math
        if not (math.isfinite(self.usd_per_r) and self.usd_per_r > 0):
            raise ValueError(f"usd_per_r 必须为正有限数: {self.usd_per_r!r}")


@dataclass(frozen=True)
class AccountConfig:
    """保证金模型 v1 的账户参数（config 声明，进 config hash）。"""
    balance_usd: float
    leverage: float

    def __post_init__(self) -> None:
        import math
        for name in ("balance_usd", "leverage"):
            v = getattr(self, name)
            if not (math.isfinite(v) and v > 0):   # NaN 会绕过 <=0 比较
                raise ValueError(f"{name} 必须为正有限数: {v!r}")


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
    margin_usd: float = 0.0        # 开仓时锁定的占用保证金
    swap_accrued_usd: float = 0.0  # 持仓期间逐次计提的 swap（随 charge 时点累计）


@dataclass
class ExecResult:
    decisions: list[Decision] = field(default_factory=list)
    trades: list[TradeRecord] = field(default_factory=list)
    open_positions: list[Position] = field(default_factory=list)


class TickExecutor:
    def __init__(self, spec: SymbolSpec, cost: CostModel, risk: RiskConfig,
                 account: AccountConfig, sigma_ticks: float = 0.0) -> None:
        # 未核实的 broker 限制不做 fail-open：null 字段在构造时拒绝
        unverified = [f for f in ("stops_level_points", "freeze_level_points", "max_lot")
                      if getattr(spec, f) is None]
        if unverified:
            raise ValueError(
                f"{spec.symbol}: 合约规格待核实字段 {unverified} 为 null——"
                "核实前不得回测（§11 禁令 11，不得把未知限制当作无限制）")
        self.spec = spec
        self.cost = cost
        self.risk = risk
        self.account = account
        self.sigma_ticks = sigma_ticks   # 滑点模型的波动率输入（引擎循环逐 bar 更新）
        self.q = Quantizer(spec.tick_size, spec.lot_step)
        self.reset()

    # ---------- 增量接口（引擎主循环使用） ----------

    def reset(self) -> None:
        self._res = ExecResult()
        self._positions: dict[str, Position] = {}
        self._queue: list[ScheduledIntent] = []
        self._seq = 0
        self._realized_net_usd = 0.0     # 已实现净盈亏（开仓佣金即时入账）
        self._open_fills_total = 0       # accepted open fill 累计（account_events
                                         # 的 open_fill_count 来源；拒单不计）
        self._next_charge_ms: int | None = None
        self._last_tick_ms: int | None = None

    def schedule(self, intents: list[Intent], decided_at_ms: int) -> None:
        """登记一批 Intent（bar 收盘决策）。要求按时间顺序调用。"""
        for it in intents:
            self._queue.append(ScheduledIntent(decided_at_ms, it))

    def _accrue_swap(self, tick: Tick) -> None:
        """跨过 charge 时点时给全部在持仓位计提 swap（账户路径实时反映
        rollover，而非平仓一次结算——Codex 三审 2026-07-25）。"""
        if self._next_charge_ms is None:
            self._next_charge_ms, self._next_charge_wd = \
                self.cost.next_charge_after(tick.ts_utc_ms)
        while tick.ts_utc_ms >= self._next_charge_ms:
            if self._positions:
                mult = self.cost.night_multiplier(self._next_charge_wd)
                for pos in self._positions.values():
                    pos.swap_accrued_usd += (
                        mult * self.cost.swap_usd_per_lot_night(pos.direction)
                        * self.q.steps_to_lots(pos.steps))
            self._next_charge_ms, self._next_charge_wd = \
                self.cost.next_charge_after(self._next_charge_ms)

    def on_tick(self, tick: Tick) -> None:
        # 时间倒退在执行器层也拒绝——公开接口不得产出 close_ts < open_ts
        # 的交易（Codex 五审 2026-07-25；引擎层另有同样守卫）
        if self._last_tick_ms is not None and tick.ts_utc_ms < self._last_tick_ms:
            raise ValueError(
                f"tick 时间戳倒退: {tick.ts_utc_ms} < {self._last_tick_ms}")
        self._last_tick_ms = tick.ts_utc_ms
        # 0) swap 计提（时点先于本 tick 的一切成交活动）
        self._accrue_swap(tick)
        # 1) 已有持仓的 SL/TP（登记顺序）
        for tag in list(self._positions):
            pos = self._positions[tag]
            exit_ = self._check_sl_tp(pos, tick)
            if exit_ is not None:
                self._close_position(self._res, self._positions, pos,
                                     pos.steps, tick, exit_)
        # 2) 激活到期 Intent（决策时刻严格早于当前 tick）
        while self._queue and self._queue[0].decided_at_ms < tick.ts_utc_ms:
            item = self._queue.pop(0)
            self._seq = self._apply_intent(self._res, self._positions,
                                           item.intent, tick, self._seq)

    def _floating_pnl_usd(self, positions: dict[str, Position], tick: Tick) -> float:
        """当前 tick 平仓侧报价下的浮动盈亏合计（多头 Bid / 空头 Ask）。"""
        total = 0.0
        for pos in positions.values():
            quote_ticks = self.q.price_to_ticks(
                tick.bid if pos.direction > 0 else tick.ask)
            total += (pos.direction * (quote_ticks - pos.open_ticks)
                      * self.spec.tick_value * self.q.steps_to_lots(pos.steps))
        return total

    @property
    def positions(self) -> dict[str, Position]:
        return self._positions

    @property
    def realized_net_usd(self) -> float:
        return self._realized_net_usd

    @property
    def open_fills_total(self) -> int:
        return self._open_fills_total

    def result(self) -> ExecResult:
        self._res.open_positions = list(self._positions.values())
        return self._res

    # ---------- 批量接口（合成测试用，语义与增量一致） ----------

    def run(self, ticks: Iterable[Tick], scheduled: list[ScheduledIntent]) -> ExecResult:
        self.reset()
        pending = sorted(enumerate(scheduled), key=lambda x: (x[1].decided_at_ms, x[0]))
        self._queue = [s for _, s in pending]
        for tick in ticks:
            self.on_tick(tick)
        return self.result()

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

        # 报价侧（§7.3.2）：成交按对侧报价（买 Ask / 卖 Bid）；
        # SL/TP 校验按平仓侧报价（多头 Bid / 空头 Ask）——MT5 口径。
        # spread 之内的 SL（如多头 SL ∈ (Bid, Ask)）必须被拒，否则开仓
        # 后下一个未变 tick 立即止损，且 MT5 会拒绝同样的单，破坏 parity。
        entry_quote_ticks = q.price_to_ticks(tick.ask if it.direction > 0 else tick.bid)
        close_quote_ticks = q.price_to_ticks(tick.bid if it.direction > 0 else tick.ask)

        wrong_side = (
            sl_ticks >= close_quote_ticks if it.direction > 0 else sl_ticks <= close_quote_ticks
        ) or (tp_ticks is not None and (
            tp_ticks <= close_quote_ticks if it.direction > 0 else tp_ticks >= close_quote_ticks))
        if wrong_side:
            self._reject(res, tick, seq, it.tag, "invalid_stops",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return

        # stops_level（§7.3.6；point = tick_size；距离相对平仓侧报价）
        level = spec.stops_level_points
        dist_sl_close = abs(close_quote_ticks - sl_ticks)
        dist_tp_close = abs(tp_ticks - close_quote_ticks) if tp_ticks is not None else None
        if level and (dist_sl_close < level
                      or (dist_tp_close is not None and dist_tp_close < level)):
            self._reject(res, tick, seq, it.tag, "stops_level",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return

        # R → 手数（§7.2：仓位换算全在引擎侧）。风险距离与保证金一律用
        # **含滑点的 fill 价**——滑点前报价定仓会低估真实入场风险
        # （Codex 五审 2026-07-25：k=10 ticks 时按 $99.75 定仓、真实
        # 风险 $109.25）。滑点在成交前已知（确定性模型），无前视。
        slip = self.cost.slippage_ticks("market", self.sigma_ticks)
        fill_ticks = entry_quote_ticks + slip * it.direction   # 滑点朝不利方向
        dist_sl_entry = abs(fill_ticks - sl_ticks)
        risk_usd = self.risk.usd_per_r * it.size_r
        lots_raw = risk_usd / (dist_sl_entry * spec.tick_value)
        steps = q.lots_to_steps_floor(lots_raw)
        lots = q.steps_to_lots(steps)
        if lots < spec.min_lot - 1e-9:
            self._reject(res, tick, seq, it.tag, "below_min_lot",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return
        if lots > spec.max_lot + 1e-9:
            self._reject(res, tick, seq, it.tag, "above_max_lot",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return

        # 保证金 v1（§7.3.6 保证金不足拒单）：free margin 按 equity 口径
        # （含浮动盈亏与已计提 swap，与引擎快照一致）；名义价用 fill 价
        open_price = q.ticks_to_price(fill_ticks)
        margin_req = lots * spec.contract_size * open_price / self.account.leverage
        used = sum(p.margin_usd for p in positions.values())
        floating = self._floating_pnl_usd(positions, tick)
        accrued = sum(p.swap_accrued_usd for p in positions.values())
        free = (self.account.balance_usd + self._realized_net_usd
                + floating + accrued - used)
        # 本次开仓的开仓侧佣金随成交立即扣除——需求中必须预留
        # （Codex 四审：复现过成交后 free_margin 为负）
        commission_open = self.cost.cfg.commission_per_side_usd_per_lot * lots
        if margin_req + commission_open > free + 1e-9:
            self._reject(res, tick, seq, it.tag, "insufficient_margin",
                         it.direction, it.size_r, sl_ticks, tp_ticks)
            return

        # 开仓侧佣金即时入账——持仓期间的账户路径必须反映已发生成本
        # （Codex 三审 2026-07-25）
        self._realized_net_usd -= self.cost.cfg.commission_per_side_usd_per_lot * lots

        positions[it.tag] = Position(
            tag=it.tag, direction=it.direction, steps=steps,
            open_ts_ms=tick.ts_utc_ms, open_ticks=fill_ticks,
            sl_ticks=sl_ticks, tp_ticks=tp_ticks, margin_usd=margin_req)
        self._open_fills_total += 1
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
        close_steps = min(close_steps, pos.steps)   # 防御：任何路径不得超量平仓
        lots = self.q.steps_to_lots(close_steps)
        pnl = (pos.direction * (close_ticks - pos.open_ticks)
               * self.spec.tick_value * lots)
        # swap 取持仓期间逐次计提的份额（部分平仓按比例）；佣金开仓侧已
        # 入账，此处只入平仓侧——记录字段仍为整笔往返口径
        frac = close_steps / pos.steps
        swap = pos.swap_accrued_usd * frac
        pos.swap_accrued_usd -= swap
        commission = self.cost.commission_roundturn_usd(lots)
        self._realized_net_usd += (pnl + swap
                                   - self.cost.cfg.commission_per_side_usd_per_lot * lots)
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
            pos.margin_usd *= (pos.steps - close_steps) / pos.steps
            pos.steps -= close_steps
