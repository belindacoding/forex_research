"""成本模型 v1（PROJECT_SPEC.md §10 M3）。

- 点差：不建模——回测直接用真实 tick 的 bid/ask 成交（禁止固定点差，
  见 §11 禁令 6）
- 佣金：per-side USD/lot，来自 config 声明
- 滑点：确定性模型 slip_ticks = ceil(k[order_type] × sigma_ticks)，
  sigma 由调用方提供（近期波动率的 tick 数度量）；k 系数进 config hash
- swap：按 symbols/*.yaml 的 swap 配置计提（points 模式），三倍日来自
  registry 配置，不得硬编码（§7.3.8）；计提时点 = charge_time 的每个
  工作日 crossing

版本号进 config hash；语义变更必须升版本。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal

from engine.clock.timebase import parse_wall_tz, utc_ms_to_dt, wall_to_utc
from engine.registry import Swap

COST_MODEL_VERSION = "cm-1.0.0"

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday",
             "saturday", "sunday")

OrderType = Literal["market", "stop"]


@dataclass(frozen=True)
class CostConfig:
    commission_per_side_usd_per_lot: float
    slippage_k: dict[OrderType, float] = field(
        default_factory=lambda: {"market": 0.0, "stop": 0.0})

    def __post_init__(self) -> None:
        # 负佣金/负滑点系数 = 价格改善与返佣，属于把成本模型改成收益来源
        # 的作弊路径；NaN 会绕过比较；缺失订单类型会让该类滑点静默为 0；
        # 外部持有的 dict 运行中被改会绕过全部校验——一律构造时定死
        # （Codex 四审 2026-07-25）
        if not (math.isfinite(self.commission_per_side_usd_per_lot)
                and self.commission_per_side_usd_per_lot >= 0):
            raise ValueError("佣金必须为非负有限数")
        if set(self.slippage_k) != {"market", "stop"}:
            raise ValueError(f"slippage_k 必须恰含 market 与 stop: "
                             f"{sorted(self.slippage_k)}")
        if any(not (math.isfinite(k) and k >= 0)
               for k in self.slippage_k.values()):
            raise ValueError("slippage_k 必须为非负有限数")
        from types import MappingProxyType
        # 只读代理：构造后内部/外部都改不动（Codex 五审：快照 dict 仍可
        # 被持有引用者改成负值）
        object.__setattr__(self, "slippage_k",
                           MappingProxyType(dict(self.slippage_k)))


class CostModel:
    def __init__(self, cfg: CostConfig, swap: Swap, tick_value: float,
                 tick_size: float) -> None:
        self.cfg = cfg
        self.swap = swap
        self.tick_value = tick_value
        self.tick_size = tick_size

    # ---------- 佣金 ----------

    def commission_roundturn_usd(self, lots: float) -> float:
        return 2.0 * self.cfg.commission_per_side_usd_per_lot * lots

    # ---------- 滑点 ----------

    def slippage_ticks(self, order_type: OrderType, sigma_ticks: float) -> int:
        """确定性滑点（tick 数，≥0，始终朝不利方向由执行器施加）。"""
        k = self.cfg.slippage_k.get(order_type, 0.0)
        return math.ceil(k * max(sigma_ticks, 0.0))

    # ---------- swap ----------

    def _charge_weekdays(self, open_ts_ms: int, close_ts_ms: int) -> list[int]:
        """被跨过的计提时点的星期序号列表。crossing 定义：open < charge ≤ close，
        charge 时点只落在 charge_time 时区的工作日（周一至周五）。"""
        wall, tz = parse_wall_tz(self.swap.charge_time)
        t_open, t_close = utc_ms_to_dt(open_ts_ms), utc_ms_to_dt(close_ts_ms)
        d = t_open.astimezone(tz).date()
        out: list[int] = []
        while True:
            charge = wall_to_utc(d, wall, tz)
            if charge > t_close:
                break
            if charge > t_open and d.weekday() < 5:
                out.append(d.weekday())
            d += timedelta(days=1)
        return out

    def swap_nights(self, open_ts_ms: int, close_ts_ms: int) -> tuple[int, int]:
        """(单倍夜数, 三倍夜数)。无 crossing 时恒为 (0, 0)，不要求 swap 已核实；
        有 crossing 而 triple_day 未核实（null）→ 拒绝猜测（§11 禁令 11）。"""
        crossings = self._charge_weekdays(open_ts_ms, close_ts_ms)
        if not crossings:
            return 0, 0
        if self.swap.triple_day is None:
            raise ValueError(
                "swap.triple_day 未核实（null），不得回测跨计提时点的持仓")
        triple = sum(1 for wd in crossings if _WEEKDAYS[wd] == self.swap.triple_day)
        return len(crossings) - triple, triple

    def swap_usd(self, direction: int, lots: float,
                 open_ts_ms: int, close_ts_ms: int) -> float:
        """swap 金额（USD，带符号；points 模式：1 point = 1 tick_size，
        USD/lot/night = points × tick_value）。日内（无 crossing）恒为 0。"""
        single, triple = self.swap_nights(open_ts_ms, close_ts_ms)
        if single + triple == 0:
            return 0.0
        return self.swap_usd_per_lot_night(direction) * lots * (single + 3 * triple)

    # ---------- 持仓期间逐次计提（账户路径用） ----------

    def swap_usd_per_lot_night(self, direction: int) -> float:
        if self.swap.mode != "points":
            raise NotImplementedError("swap interest 模式在需要的品种出现时实现")
        points = self.swap.long if direction > 0 else self.swap.short
        if points is None:
            raise ValueError("swap.long/short 未核实（null），不得回测隔夜持仓")
        return points * self.tick_value

    def night_multiplier(self, charge_weekday: int) -> int:
        """该计提日的倍数（三倍日 ×3）。triple_day 未核实 → 拒绝猜测。"""
        if self.swap.triple_day is None:
            raise ValueError("swap.triple_day 未核实（null），不得跨计提时点持仓")
        return 3 if _WEEKDAYS[charge_weekday] == self.swap.triple_day else 1

    def next_charge_after(self, ts_ms: int) -> tuple[int, int]:
        """严格晚于 ts 的下一个计提时点：(charge_ts_ms, 当地星期序号)。
        只落在 charge_time 时区的工作日。"""
        from engine.clock.timebase import dt_to_utc_ms
        wall, tz = parse_wall_tz(self.swap.charge_time)
        d = utc_ms_to_dt(ts_ms).astimezone(tz).date()
        for _ in range(9):
            cand = dt_to_utc_ms(wall_to_utc(d, wall, tz))
            if cand > ts_ms and d.weekday() < 5:
                return cand, d.weekday()
            d += timedelta(days=1)
        raise RuntimeError("9 天内未找到计提时点（不可能）")
