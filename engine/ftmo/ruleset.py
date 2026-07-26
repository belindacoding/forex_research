"""FTMO ruleset YAML schema 与校验器（PROJECT_SPEC.md §7.8）。

条款随时间和账户类型变化，且日内亏损的口径本身是条款的一部分，
所以规则进 YAML、语义进 schema：

- 所有口径字段（limit_basis / anchor / counter / drawdown_type）是
  Literal——**只允许模拟器已实现的取值**。出现未实现的口径（如
  trailing drawdown）时校验直接失败，而不是静默按已实现口径模拟。
- restrictions 必须为空 dict。funded 阶段的 news window / 周末持仓等
  限制模拟器尚未实现，非空即拒绝（fail-closed）。
- 百分比经 Fraction 精确换算成 micro USD 整数金额，阈值比较全部在
  整数域进行（见 pct_amount_micro）。
- verified_on 超过 90 天由 tools/check_rulesets.py 在 CI 告警
  （age_warnings 是其判定内核，接入 make check）。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from fractions import Fraction
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Mapping

import yaml
from blake3 import blake3
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from engine.backtest.run import canonical_json_bytes
from engine.clock.timebase import parse_wall_tz

FTMO_RULESET_SCHEMA_VERSION = "frs-1.3.0"   # 1.3.0: YAML loader 拒绝重复
                                             # mapping key——limit_pct 写两次曾被
                                             # last-wins 静默覆盖为后值，pydantic
                                             # 看不到被覆盖的风险规则
                                             # （M4 四审 2026-07-26）
                                             # 1.2.0: verified_on 只收 date/ISO 串
                                             # （Unix 整数曾被 lax 解析）、
                                             # source_url 只收 HTTP(S) 列表、
                                             # restrictions 真不可变
                                             # （M4 三审 2026-07-26）
                                             # 1.1.0: strict 类型、tuple 容器

VERIFIED_ON_MAX_AGE_DAYS = 90


def pct_amount_micro(base_micro: int, pct: float, *, rounding: str) -> int:
    """百分比 → micro USD 整数金额，经 Fraction 精确换算（无浮点误差）。

    rounding 按对交易者悲观的方向选：亏损限额用 "floor"（金额更小 →
    阈值更高 → 更早违规），盈利目标用 "ceil"（目标更高 → 更难达成）。
    """
    frac = Fraction(str(pct)) / 100
    num = base_micro * frac.numerator
    q, r = divmod(num, frac.denominator)
    if rounding == "floor":
        return q
    if rounding == "ceil":
        return q + (1 if r else 0)
    raise ValueError(f"未知 rounding: {rounding!r}")


class _StrictModel(BaseModel):
    """extra=forbid 只挡未知键，挡不住类型宽松转换：lax 模式下
    `profit_target_pct: true` 会被接受为 1.0，YAML 手误直接放宽规则
    （M4 二审 2026-07-26）。strict=True 拒绝 bool→数值、str→数值等
    全部隐式转换；YAML 无引号的 `00:00`（六十进制 int）也会被 str
    字段拒绝。仅 date / list→tuple 两处显式放行 lax。"""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


def _finite_pct(v: float) -> float:
    if not isfinite(v):
        raise ValueError(f"百分比必须为有限数: {v!r}")
    if not (0 < v <= 100):
        raise ValueError(f"百分比必须在 (0, 100]: {v!r}")
    return v


class MaxDailyLoss(_StrictModel):
    limit_pct: float
    limit_basis: Literal["initial_balance"]
    anchor: Literal["balance_at_reset"]
    counter: Literal["equity"]
    reset: str                      # "00:00 Europe/Prague"

    _v_pct = field_validator("limit_pct")(_finite_pct)

    @field_validator("reset")
    @classmethod
    def _v_reset(cls, v: str) -> str:
        try:
            wall, _tz = parse_wall_tz(v)   # tz database 名缺失/未知 → 抛错
        except Exception as e:
            raise ValueError(f"reset 无法解析（需 'HH:MM tz名'）: {v!r} — {e}")
        # 模拟器用 wall_to_utc 换算 reset 时刻；非午夜 reset 可能落进
        # DST 跳变缺口（当地 01:00–03:00），语义未定义 → 未实现即拒绝
        if wall.hour != 0 or wall.minute != 0 or wall.second != 0:
            raise ValueError(f"仅实现午夜 reset（'00:00 <tz>'）: {v!r}")
        return v


class MaxTotalLoss(_StrictModel):
    limit_pct: float
    basis: Literal["initial_balance"]
    drawdown_type: Literal["static"]   # trailing（1-Step）未实现，出现即拒绝

    _v_pct = field_validator("limit_pct")(_finite_pct)


class PhaseRules(_StrictModel):
    name: str = Field(min_length=1)
    profit_target_pct: float
    min_trading_days: int = Field(ge=0)
    max_daily_loss: MaxDailyLoss
    max_total_loss: MaxTotalLoss

    _v_pct = field_validator("profit_target_pct")(_finite_pct)


class Ruleset(_StrictModel):
    ruleset_id: str = Field(min_length=1)
    verified_on: date
    source_url: tuple[str, ...] = Field(min_length=1)
    phases: tuple[PhaseRules, ...] = Field(min_length=1, strict=False)
    restrictions: Mapping[str, object] = Field(
        default_factory=lambda: MappingProxyType({}), strict=False)

    @field_validator("verified_on", mode="before")
    @classmethod
    def _v_verified_on(cls, v):
        """只收 date 实例或 ISO 'YYYY-MM-DD' 串。lax date 会把 Unix 整数
        （如 1784937600 → 2026-07-25）静默解析——时效检查的输入不允许
        这种歧义（M4 三审 2026-07-26）。"""
        if isinstance(v, datetime):
            raise ValueError(f"verified_on 必须是日期，不是时刻: {v!r}")
        if isinstance(v, date):
            return v
        if isinstance(v, str):
            return date.fromisoformat(v)
        raise ValueError(
            f"verified_on 必须是 ISO 日期串或 date（拒绝 Unix 整数等）: {v!r}")

    @field_validator("source_url", mode="before")
    @classmethod
    def _v_source_url(cls, v):
        """只收有序列表且每项为非空 HTTP(S) URL——set 等无序容器会让
        规范化哈希不确定，非 URL 说明字段被误用。"""
        if not isinstance(v, (list, tuple)):
            raise ValueError(
                f"source_url 必须是列表（拒绝 {type(v).__name__} 等无序/标量）")
        for u in v:
            if not isinstance(u, str) or not re.fullmatch(r"https?://\S+", u):
                raise ValueError(f"source_url 项必须是 http(s) URL: {u!r}")
        return tuple(v)

    @field_validator("phases")
    @classmethod
    def _v_unique_names(cls, v: tuple[PhaseRules, ...]) -> tuple[PhaseRules, ...]:
        names = [p.name for p in v]
        if len(names) != len(set(names)):
            raise ValueError(f"phase 名称重复: {names}")
        return v

    @field_validator("restrictions", mode="after")
    @classmethod
    def _v_restrictions(cls, v: Mapping) -> Mapping:
        if v:
            raise ValueError(
                f"restrictions 含未实现的限制 {sorted(v)}——模拟器不支持的"
                "条款不得静默忽略（fail-closed）。funded 阶段另建实现。")
        # after 阶段返回 MappingProxyType：加载后注入键
        # （rs.restrictions['news_window']=...）绕过校验的路径在容器层封死；
        # before 阶段返回会被 Mapping 字段的类型校验又转回可变 dict
        # （M4 三审 2026-07-26）
        return MappingProxyType({})

    @field_serializer("restrictions")
    def _ser_restrictions(self, v: Mapping) -> dict:
        return dict(v)

    def phase(self, name: str) -> PhaseRules:
        for p in self.phases:
            if p.name == name:
                return p
        raise KeyError(f"ruleset {self.ruleset_id!r} 无 phase {name!r}"
                       f"（有: {[p.name for p in self.phases]}）")


class _StrictYamlLoader(yaml.SafeLoader):
    """拒绝重复 mapping key 的 SafeLoader。yaml.safe_load 对重复键
    last-wins：`limit_pct: 5` 之后再写 `limit_pct: 50` 会静默加载为
    50，pydantic 看不到被覆盖的值——金融规则 YAML 不允许（M4 四审
    2026-07-26）。所有 mapping node（嵌套与 flow 形式）都经
    construct_mapping，故全覆盖。"""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, (dict, list, set)):
                continue           # unhashable 键交给 SafeLoader 自己报错
            if key in seen:
                raise ValueError(
                    f"YAML 重复键 {key!r}（第 {key_node.start_mark.line + 1} 行）"
                    "——风险规则不允许 last-wins 覆盖")
            seen.add(key)
        return super().construct_mapping(node, deep)


def load_ruleset(path: Path | str) -> Ruleset:
    raw = yaml.load(Path(path).read_text(encoding="utf-8"),
                    Loader=_StrictYamlLoader)
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: ruleset YAML 顶层必须是 mapping")
    return Ruleset.model_validate(raw)


def ruleset_hash(rs: Ruleset) -> str:
    """规范化内容哈希（meta.json 的 ruleset_hash 字段，§7.5）。
    schema 版本参与哈希——同字节 YAML 在语义变更后是不同的 ruleset。"""
    payload = {"schema_version": FTMO_RULESET_SCHEMA_VERSION,
               "ruleset": rs.model_dump(mode="json")}
    return blake3(canonical_json_bytes(payload)).hexdigest()


def age_warnings(rs: Ruleset, today: date,
                 max_age_days: int = VERIFIED_ON_MAX_AGE_DAYS) -> list[str]:
    """verified_on 时效判定（CI 告警内核；today 由调用方注入以便测试）。"""
    age = (today - rs.verified_on).days
    if age < 0:
        return [f"{rs.ruleset_id}: verified_on={rs.verified_on} 在未来"
                f"（today={today}）——时钟或数据有误"]
    if age > max_age_days:
        return [f"{rs.ruleset_id}: verified_on={rs.verified_on} 已过 {age} 天"
                f"（上限 {max_age_days}）——FTMO 条款可能已变更，"
                "请对照账户后台重新核实并更新 verified_on"]
    return []
