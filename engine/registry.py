"""Symbol Registry schema（PROJECT_SPEC.md §7.1）。

市场结构文档的机器可读版本。只有已核实的事实允许进入 YAML：
- 合约规格字段允许为 null（待核实），校验器负责列出清单；
- structural_events 必须带 source_url；last_verified 为 null 的事件
  视为「未核实」，在核实前不得被策略/引擎使用。
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
# "HH:MM[:SS] <IANA tz>"，如 "15:00 Europe/London"
_SCHEDULE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?\s+(?P<tz>\S+)$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _check_tz(tz: str) -> str:
    try:
        ZoneInfo(tz)
    except ZoneInfoNotFoundError as e:
        raise ValueError(f"未知 IANA 时区: {tz}") from e
    return tz


class Swap(_Strict):
    mode: Literal["points", "interest"]
    long: float | None          # [需核实] null 由校验器列入清单
    short: float | None
    triple_day: Literal["monday", "tuesday", "wednesday", "thursday", "friday"] | None
    charge_time: str

    @field_validator("long", "short")
    @classmethod
    def _v_finite(cls, v):
        import math
        if v is not None and not math.isfinite(v):
            raise ValueError(f"swap 值必须为有限数: {v!r}")
        return v

    @field_validator("charge_time")
    @classmethod
    def _v_charge_time(cls, v: str) -> str:
        m = _SCHEDULE.match(v)
        if not m:
            raise ValueError(f"charge_time 格式须为 'HH:MM <IANA tz>': {v!r}")
        _check_tz(m.group("tz"))
        return v


class FuturesAnchor(_Strict):
    exchange: str
    root: str
    settlement_window: str
    maintenance_break: str


class Session(_Strict):
    id: str
    tz: str
    open: str
    close: str

    @field_validator("tz")
    @classmethod
    def _v_tz(cls, v: str) -> str:
        return _check_tz(v)

    @field_validator("open", "close")
    @classmethod
    def _v_hhmm(cls, v: str) -> str:
        if not _HHMM.match(v):
            raise ValueError(f"时间格式须为 HH:MM: {v!r}")
        return v


class StructuralEvent(_Strict):
    id: str
    schedule: str
    kind: str
    source_url: str             # 必填：无来源的事件不得进入 registry
    last_verified: date | None  # null = 未核实，核实前不得被使用

    @field_validator("schedule")
    @classmethod
    def _v_schedule(cls, v: str) -> str:
        m = _SCHEDULE.match(v)
        if not m:
            raise ValueError(f"schedule 格式须为 'HH:MM <IANA tz>': {v!r}")
        _check_tz(m.group("tz"))
        return v


class RegimeBreak(_Strict):
    id: str
    start: date
    end: date | None            # null = 开放区间（时点断点或仍在持续的 regime）
    reason: str


class TickSource(_Strict):
    provider: str
    symbol: str
    start: date


class MacroSource(_Strict):
    provider: str
    series: str | None = None
    symbol: str | None = None


class DataSources(_Strict):
    tick: TickSource
    macro: list[MacroSource] = []


class SymbolSpec(_Strict):
    symbol: str
    asset_class: str
    base_ccy: str
    quote_ccy: str
    profit_ccy: str
    margin_ccy: str

    # —— 合约规格（以 FTMO 账户 MT5 symbol specification 为准）——
    # 数值域校验：负 contract_size 会翻转保证金符号让 $1 账户无限开仓，
    # NaN 绕过比较——全部要求正有限数（Codex 四审 2026-07-25）
    tick_size: float
    tick_value: float
    contract_size: float
    min_lot: float
    lot_step: float
    max_lot: float | None               # [需核实]
    stops_level_points: int | None      # [需核实]
    freeze_level_points: int | None     # [需核实]

    @field_validator("tick_size", "tick_value", "contract_size",
                     "min_lot", "lot_step", "max_lot")
    @classmethod
    def _v_positive_finite(cls, v):
        import math
        if v is not None and not (math.isfinite(v) and v > 0):
            raise ValueError(f"必须为正有限数: {v!r}")
        return v

    @field_validator("stops_level_points", "freeze_level_points")
    @classmethod
    def _v_nonneg(cls, v):
        if v is not None and v < 0:
            raise ValueError(f"必须为非负整数: {v!r}")
        return v
    filling_modes: list[Literal["IOC", "FOK", "RETURN"]]
    account_margin_mode: Literal["hedging", "netting"]

    swap: Swap
    spec_valid_from: date
    broker_aliases: dict[str, str]

    futures_anchor: FuturesAnchor | None = None
    sessions: list[Session]
    structural_events: list[StructuralEvent]
    regime_breaks: list[RegimeBreak]
    data_sources: DataSources
    market_structure_doc: str

    # ---- 核实状态报告 ----

    #: 合约规格中允许暂为 null、但使用前必须核实的字段
    _VERIFY_REQUIRED = (
        "max_lot",
        "stops_level_points",
        "freeze_level_points",
        "swap.long",
        "swap.short",
        "swap.triple_day",
    )

    def unverified_fields(self) -> list[str]:
        """返回仍为 null 的待核实字段路径。"""
        out = []
        for path in self._VERIFY_REQUIRED:
            obj = self
            for part in path.split("."):
                obj = getattr(obj, part)
                if obj is None:
                    out.append(path)
                    break
        return out

    def unverified_events(self) -> list[str]:
        """返回 last_verified 为 null 的事件 id（核实前不得被使用）。"""
        return [e.id for e in self.structural_events if e.last_verified is None]


def load_symbol(path: str | Path) -> SymbolSpec:
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    return SymbolSpec.model_validate(raw)
