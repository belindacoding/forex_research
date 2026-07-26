"""S1–S8 状态机（PROJECT_SPEC.md §4）：状态词汇、合法迁移、run 阶段准入。

叶子模块（仅标准库）：ledger 与 run 协议都要引用它，不得反向依赖。

状态语义：`s1`…`s7` 表示「该阶段已通过」；评估阶段 Sx 的动作发生在
status == s(x-1) 时。run 协议的 stage 白名单因此不再是字符串集合，而是
`run_stage_allowed(status, stage)` 的状态机查询——不可跳级由此机制化
（m5-backlog 第 1 项）。

状态的**权威来源是 ledger 的 transition 行**（哈希链保护），hypothesis
文件 frontmatter 只是人类可读镜像——手改文件不影响引擎判定。
"""

from __future__ import annotations

PIPELINE_VERSION = "pipe-1.4.0"  # 1.4.0: S2-S6 迁移必须有 typed verdict

# 全部合法状态
STATUSES = frozenset({
    "backlog", "deferred",
    "s1", "s2", "s3", "s4", "s5", "s6", "s7",
    "promoted",
    "rejected_s2", "rejected_s3", "rejected_s4", "rejected_s5",
    "rejected_s6", "rejected_s8",
    "blocked_s7",
    "inconclusive",
})

# 终局状态：被证伪的假设保留文件与证据，永不复活（§4）
TERMINAL = frozenset({
    "promoted",
    "rejected_s2", "rejected_s3", "rejected_s4", "rejected_s5",
    "rejected_s6", "rejected_s8",
})

# 合法迁移表。唯一入口是 S1；inconclusive 回 backlog（不算证伪）。
LEGAL_TRANSITIONS: dict[str, frozenset[str]] = {
    "backlog": frozenset({"s1", "deferred"}),
    "deferred": frozenset({"backlog"}),
    "s1": frozenset({"s2", "rejected_s2", "inconclusive"}),
    "s2": frozenset({"s3", "rejected_s3", "inconclusive"}),
    "s3": frozenset({"s4", "rejected_s4", "inconclusive"}),
    "s4": frozenset({"s5", "rejected_s5", "inconclusive"}),
    # S6 评估发生在 s5：通过 → s6；否则 rejected_s6，或带新风险配置
    # 回 S4 重跑（§4：状态回 s3，S4 阶段重新开放，不存在跳级）
    "s5": frozenset({"s6", "rejected_s6", "s3", "inconclusive"}),
    "s6": frozenset({"s7", "blocked_s7"}),
    "blocked_s7": frozenset({"s7", "blocked_s7"}),   # 工程问题可重试
    "s7": frozenset({"promoted", "rejected_s8", "inconclusive"}),
    "inconclusive": frozenset({"backlog"}),
    "promoted": frozenset(),
    "rejected_s2": frozenset(), "rejected_s3": frozenset(),
    "rejected_s4": frozenset(), "rejected_s5": frozenset(),
    "rejected_s6": frozenset(), "rejected_s8": frozenset(),
}

# run 协议可产生产物的阶段 → 准入所需的当前状态。
# S2 = screen 产物（kind: screen），S3/S4/S5 = 回测产物。
# S6 由 challenge runner 经同一 start_run 原子协议产生产物；S7 parity
# 随 M6 交付。
RUN_STAGE_REQUIRED_STATUS: dict[str, str] = {
    "S2": "s1",
    "S3": "s2",
    "S4": "s3",
    "S5": "s4",
    "S6": "s5",
}

# 迁移到「阶段通过/拒绝」状态时，必须有该阶段的 completed run 佐证
# （引擎侧机制可核验的部分；s6/s7/promoted 的证据设施随 M6/M7 交付）
STATUS_NEEDS_COMPLETED_RUN: dict[str, str] = {
    "s2": "S2", "rejected_s2": "S2",
    "s3": "S3", "rejected_s3": "S3",
    "s4": "S4", "rejected_s4": "S4",
    "s5": "S5", "rejected_s5": "S5",
    "s6": "S6", "rejected_s6": "S6",
}

# 当前已通过状态 → 下一评估阶段。该映射用于把自然语言“晋级/拒绝/
# inconclusive”收敛为同一份机器 verdict；s5→s3 的风险配置回退也属于
# S6 评估结论，不是无条件控制跳转。
VERDICT_STAGE_BY_CURRENT: dict[str, str] = {
    "s1": "S2",
    "s2": "S3",
    "s3": "S4",
    "s4": "S5",
    "s5": "S6",
}


def verdict_stage_for_transition(current: str, target: str) -> str | None:
    """若迁移属于 M5 的 S2–S6 评估面，返回必须引用的 verdict stage。"""
    stage = VERDICT_STAGE_BY_CURRENT.get(current)
    if stage is None:
        return None
    if target in LEGAL_TRANSITIONS[current]:
        return stage
    return None


class IllegalTransition(Exception):
    pass


def is_legal_transition(current: str, target: str) -> bool:
    if current not in STATUSES:
        raise IllegalTransition(f"未知当前状态: {current!r}")
    if target not in STATUSES:
        raise IllegalTransition(f"未知目标状态: {target!r}")
    return target in LEGAL_TRANSITIONS[current]


def check_transition(current: str, target: str) -> None:
    if not is_legal_transition(current, target):
        if current in TERMINAL:
            raise IllegalTransition(
                f"{current!r} 是终局状态——被证伪/晋升的假设不得改判（§4）")
        raise IllegalTransition(
            f"非法迁移 {current!r} → {target!r}（不可跳级，"
            f"合法目标: {sorted(LEGAL_TRANSITIONS[current])}）")


def required_status_for_stage(stage: str) -> str:
    """run 阶段 → 准入所需状态；非产物阶段抛 IllegalTransition。"""
    try:
        return RUN_STAGE_REQUIRED_STATUS[stage]
    except KeyError:
        raise IllegalTransition(
            f"stage {stage!r} 不产生 run 产物（可产物阶段: "
            f"{sorted(RUN_STAGE_REQUIRED_STATUS)}）") from None


def run_stage_allowed(status: str | None, stage: str) -> bool:
    """状态机查询：hypothesis 处于 status 时是否允许执行 stage 的 run。"""
    return status is not None and required_status_for_stage(stage) == status
