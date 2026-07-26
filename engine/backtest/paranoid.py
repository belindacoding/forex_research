"""--paranoid 未来函数检测（铁律 2 第 3 层：从 raw 截断 → 重建特征 → 重跑）。

原理：如果策略（或其特征管道）没有未来函数，那么把输入数据在任意时点 T
截断、从截断后的 raw 重建一切再重跑，T 之前的决策序列必须与全量运行
完全一致。任何依赖 T 之后信息的路径（如全样本标准化、全局分位数、
"用整段数据拟合再回放"）都会在截断重跑时改变 T 之前的决策——被捕获。

用法契约：run_fn(ticks) 必须**从零重建**策略与特征（工厂内不得携带
跨调用状态或预计算量）；决策比较在整数量化域逐字段进行。

明示的能力边界（这是纵深防御的一层，不是全部）：paranoid 能捕获
**数据依赖型**泄漏（特征/阈值随截断数据变化，如全样本标准化、全局
分位数）；它无法捕获把未来信息预先算好、以字面常量走私进代码的策略
（常量不随截断变化）。走私常量由其余防线负责：BarContext 物理有界
（第 1 层）、S5 adversary 审查与代码评审（制度层）、M5 流水线 runner
从 raw 统一重建特征（策略拿不到 raw 全量数据的入口）。

本模块另做确定性预检：同一输入跑两次必须得到相同决策序列——
跨 run 状态污染或隐藏随机源会先在这里暴露。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

from engine.backtest.fills import Tick
from engine.backtest.intents import Decision

PARANOID_VERSION = "par-1.1.0"   # 1.1.0: 确定性预检 + 能力边界文档化


@dataclass(frozen=True)
class ParanoidViolation:
    probe_ts_ms: int
    index: int                    # 首个分歧的决策序号
    full_decision: Decision | None
    truncated_decision: Decision | None


@dataclass(frozen=True)
class ParanoidReport:
    passed: bool
    n_probes: int
    violations: tuple[ParanoidViolation, ...]
    deterministic: bool = True    # False = 同输入两次运行结果不同


def paranoid_check(run_fn: Callable[[list[Tick]], Sequence[Decision]],
                   ticks: list[Tick],
                   probe_ts_ms: Sequence[int]) -> ParanoidReport:
    """确定性预检 + 每个探针时点截断数据、重建重跑、比对决策前缀。
    空探针列表判不通过——零次检查不等于通过（Codex 四审 2026-07-25）。"""
    if not probe_ts_ms:
        return ParanoidReport(passed=False, n_probes=0, violations=())
    full = list(run_fn(list(ticks)))
    again = list(run_fn(list(ticks)))
    if full != again:
        return ParanoidReport(passed=False, n_probes=0, violations=(),
                              deterministic=False)
    violations: list[ParanoidViolation] = []
    for T in probe_ts_ms:
        truncated = [t for t in ticks if t.ts_utc_ms <= T]
        partial = list(run_fn(truncated))
        expected = [d for d in full if d.ts_utc_ms <= T]
        n = max(len(expected), len(partial))
        for i in range(n):
            f = expected[i] if i < len(expected) else None
            p = partial[i] if i < len(partial) else None
            if f != p:
                violations.append(ParanoidViolation(
                    probe_ts_ms=T, index=i,
                    full_decision=f, truncated_decision=p))
                break
    return ParanoidReport(passed=not violations, n_probes=len(probe_ts_ms),
                          violations=tuple(violations))


def paranoid_check_strategy(build_engine: Callable[[], object],
                            strategy_factory: Callable[[], object],
                            ticks: list[Tick],
                            probe_ts_ms: Sequence[int]) -> ParanoidReport:
    """结构性约束版（M5 流水线 runner 的口径）：strategy_factory **零参数**
    ——被检策略在构造时没有任何数据通道，全样本统计只能来自 ctx.hist
    （物理有界、只含已收盘 bar），"构造时捕获全样本预计算值"在此接口下
    无法通过合规代码表达。engine 亦每次重建。"""
    def run_fn(ts: list[Tick]):
        eng = build_engine()
        return eng.run(ts, strategy_factory()).exec_result.decisions
    return paranoid_check(run_fn, ticks, probe_ts_ms)


def default_probes(ticks: Sequence[Tick], n: int = 4,
                   timeframe_ms: int = 60_000) -> list[int]:
    """等分样本区间取 n 个探针，对齐到 bar 边界（探针落在 bar 内部会把
    "决策尚未发生"误判为分歧）。"""
    if not ticks:
        return []
    t0, t1 = ticks[0].ts_utc_ms, ticks[-1].ts_utc_ms
    span = t1 - t0
    return sorted({(t0 + span * (i + 1) // (n + 1)) // timeframe_ms * timeframe_ms
                   for i in range(n)})
