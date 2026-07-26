"""run 协议的阶段准入闸门（m5-backlog 第 1 项，start_run 内强制）。

三层，全部 fail-closed：

1. **状态机查询**：stage 必须是产物阶段，且该 hypothesis 的 ledger 权威
   状态恰好允许此阶段（不可跳级——例如 S4 要求 status == s3）。
2. **阶段前置证据**：
   - S3：同 trial 的向量化筛选证据（vector_screen，ledger 绑定内容哈希）
   - S4：该策略的 paranoid 通过报告（绑定当前 git_sha 与 run config_hash
     ——代码或配置一变即失效，须重跑 paranoid）
3. **S5 holdout**：必须已有该 hypothesis 的 holdout 解锁 ledger 行
   （解锁本身每 hypothesis 仅一次，在 ledger 层拒绝重复）。

holdout 数据锁（§8.3 的另一半）：非 S5 阶段触碰 manifest 声明的锁定
分区 → 拒绝（engine/stats/holdout.py 提供判定）。
"""

from __future__ import annotations

from pathlib import Path

from engine.ledger import TrialLedger
from engine.pipeline import state as pstate
from engine.pipeline.evidence import EvidenceError, load_verified_evidence


class GateRejected(Exception):
    pass


def check_stage_entry(*, stage: str, hypothesis_id: str, trial_id: str,
                      ledger: TrialLedger, runs_dir: Path,
                      git_sha: str, config_hash: str) -> dict:
    """全部闸门；通过返回 meta 附加信息（holdout 解锁引用等）。"""
    extra: dict = {}

    # 1) 状态机查询（替代旧的字符串集合白名单）
    try:
        required = pstate.required_status_for_stage(stage)
    except pstate.IllegalTransition as e:
        raise GateRejected(str(e)) from e
    status = ledger.pipeline_status(hypothesis_id)
    if status is None:
        raise GateRejected(
            f"{hypothesis_id} 无状态迁移记录（未进入 S1）——唯一入口是 S1，"
            "先 `crucible stage` 建档（§4）")
    if status != required:
        raise GateRejected(
            f"{hypothesis_id} 当前状态 {status!r} 不允许 {stage} run"
            f"（需要 {required!r}）——不可跳级（§4 / m5-backlog 1）")

    # 2) 阶段前置证据
    if stage == "S3":
        try:
            ev = load_verified_evidence(runs_dir=runs_dir, ledger=ledger,
                                        trial_id=trial_id, stage="S3",
                                        kind="vector_screen")
        except EvidenceError as e:
            raise GateRejected(
                f"S3 run 需要同 trial 的向量化筛选证据: {e}"
                "（先 `crucible vector-screen`）") from e
        extra["vector_screen_evidence"] = ev.get("content_hash_self")
    elif stage == "S4":
        try:
            ev = load_verified_evidence(runs_dir=runs_dir, ledger=ledger,
                                        trial_id=trial_id, stage="S4",
                                        kind="paranoid")
        except EvidenceError as e:
            raise GateRejected(
                f"S4 run 需要该策略的 paranoid 通过报告: {e}"
                "（经 `crucible run --stage S4` 自动前置，或先 "
                "`crucible paranoid`）") from e
        if not ev.get("passed"):
            raise GateRejected("paranoid 报告为不通过——S4 拒绝运行（铁律 2）")
        if ev.get("git_sha") != git_sha:
            raise GateRejected(
                f"paranoid 报告绑定的 git_sha {str(ev.get('git_sha'))[:10]} "
                f"≠ 当前 HEAD {git_sha[:10]}——代码已变，重跑 paranoid")
        if ev.get("run_config_hash") != config_hash:
            raise GateRejected(
                "paranoid 报告绑定的 config_hash 与本次 run 不符——"
                "配置已变，重跑 paranoid")
    elif stage == "S5":
        row = ledger.holdout_unlock_entry(hypothesis_id)
        if row is None:
            raise GateRejected(
                f"S5 run 必须引用 {hypothesis_id} 的 holdout 解锁 ledger 记录"
                "——先 `crucible unlock-holdout`（§8.3；每 hypothesis 仅一次）")
        extra["holdout_unlock_ts"] = row.get("ts")

    return extra


def check_holdout_partitions(*, stage: str, partitions: list[str],
                             manifest: dict, hypothesis_id: str,
                             ledger: TrialLedger) -> None:
    """holdout 数据锁：锁定分区只有 S5（且已解锁）可读。"""
    from engine.stats.holdout import locked_overlap
    hit = locked_overlap(manifest, partitions)
    if not hit:
        return
    if stage != "S5":
        raise GateRejected(
            f"分区 {sorted(hit)} 在 holdout 锁定集内——非 S5 阶段不得读取"
            "（§8.3：holdout 单次解锁，防参数选择后重复使用样本外数据）")
    if not ledger.has_holdout_unlock(hypothesis_id):
        raise GateRejected(
            f"S5 读取 holdout 分区 {sorted(hit)} 前必须先解锁（§8.3）")
